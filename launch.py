"""Run Forgejo and its Actions runner on a local rootless container engine."""

import argparse
from contextlib import contextmanager
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parent
INTERNAL_URL = "http://forgejo:3000/"
PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


class LaunchError(Exception):
    pass


def engine_is_rootless(engine, info):
    if engine == "podman":
        return info.get("host", {}).get("security", {}).get("rootless") is True
    return any("name=rootless" in option.split(",") for option in info.get("SecurityOptions") or [])


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise LaunchError(f"Project storage must be a private directory owned by this account: {path}")


class Project:
    def __init__(self, args):
        self.engine = args.engine
        self.name = args.project_name
        self.network = f"{self.name}-actions"
        self.url = f"http://127.0.0.1:{args.port}/"
        runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        default_socket = "podman/podman.sock" if self.engine == "podman" else "docker.sock"
        self.socket = (args.engine_socket or runtime_dir / default_socket).expanduser().resolve()
        self.storage = args.state_dir.expanduser().resolve() / self.engine / self.name
        self.runner_dir = self.storage / "runner"
        self.registration = self.runner_dir / ".runner"

        self.env = os.environ.copy()
        for key in ("DOCKER_CONTEXT", "DOCKER_API_VERSION", "CONTAINER_CONNECTION", "PODMAN_USERNS"):
            self.env.pop(key, None)
        endpoint = f"unix://{self.socket}"
        self.env.update(
            CONTAINER_HOST=endpoint,
            DOCKER_HOST=endpoint,
            CISANDBOX_ENGINE_SOCKET=str(self.socket),
            CISANDBOX_RUNNER_DIR=str(self.runner_dir),
            CISANDBOX_NETWORK=self.network,
            CISANDBOX_PORT=str(args.port),
        )
        provider = ("podman-compose", "--in-pod=false") if self.engine == "podman" else ("docker", "compose")
        self.compose_command = (*provider, "-f", str(ROOT / "docker-compose.yml"), "-p", self.name)

    def check_compose(self):
        if self.engine == "podman":
            result = subprocess.run(
                (self.compose_command[0], "--help"), cwd=ROOT, env=self.env,
                text=True, capture_output=True, timeout=10,
            )
            if result.returncode or "--in-pod" not in result.stdout:
                raise LaunchError(
                    "CiSandbox needs podman-compose 1.0.6 or newer with --in-pod=false support.\n"
                    f"{result.stderr.strip()}"
                )

    def preflight(self):
        if os.getuid() == 0:
            raise LaunchError("Run as the unprivileged account that owns the rootless engine, not as root.")
        setup = (
            "systemctl --user enable --now podman.socket" if self.engine == "podman"
            else "systemctl --user start docker after installing rootless Docker"
        )
        try:
            metadata = self.socket.stat()
        except OSError as error:
            raise LaunchError(f"Cannot access {self.engine} socket {self.socket}: {error.strerror}. Run {setup}.") from error
        if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise LaunchError(f"Expected a Unix socket owned by this account at {self.socket}. Run {setup}.")
        info_format = "json" if self.engine == "podman" else "{{json .}}"
        info = subprocess.run(
            (self.engine, "info", "--format", info_format), env=self.env, cwd=ROOT,
            text=True, capture_output=True, timeout=30,
        )
        if info.returncode:
            raise LaunchError(f"Cannot reach {self.engine} at {self.socket}. Run {setup}.\n{info.stderr.strip()}")
        if not engine_is_rootless(self.engine, json.loads(info.stdout)):
            raise LaunchError(f"{self.socket} does not serve the selected rootless {self.engine} engine.")

    @contextmanager
    def locked_storage(self):
        private_dir(self.storage)
        fd = os.open(self.storage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise LaunchError(f"Another launcher is using project storage: {self.storage}") from error
            yield
        finally:
            os.close(fd)

    def compose(self, *args, input_text=None):
        subprocess.run(
            (*self.compose_command, *args), cwd=ROOT, env=self.env, check=True,
            input=input_text, text=True, timeout=600,
        )

    def prepare_runner(self):
        private_dir(self.runner_dir)
        config = (ROOT / "runner-config.yaml").read_text().replace("@ACTIONS_NETWORK@", self.network)
        (self.runner_dir / "config.yaml").write_text(config)

    def wait_for_forgejo(self, *, installed=False):
        opener = build_opener(ProxyHandler({}))
        route = "api/v1/version" if installed else ""
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                with opener.open(self.url + route, timeout=2) as response:
                    if not installed or response.headers.get_content_type() == "application/json":
                        return
                    break
            except HTTPError as error:
                if installed and error.code == 404:
                    break
                time.sleep(1)
            except (URLError, OSError):
                time.sleep(1)
        else:
            raise LaunchError(f"Forgejo is not ready at {self.url}; run 'python3 launch.py logs' for details.")
        raise LaunchError(f"Finish the initial Forgejo setup at {self.url} before registering the runner.")

    def up(self):
        self.prepare_runner()
        self.compose("up", "-d", "forgejo")
        self.wait_for_forgejo()
        print(f"Forgejo is ready at {self.url}", flush=True)
        if self.registration.is_file():
            self.compose("up", "-d", "runner")
        else:
            print("Runner not registered yet. Finish Forgejo setup, then run 'python3 launch.py register'.")

    def register(self, token_stdin):
        self.prepare_runner()
        if self.registration.exists():
            raise LaunchError(f"Runner already registered. Keep its credentials at {self.registration} private.")
        self.wait_for_forgejo(installed=True)
        if token_stdin:
            token = sys.stdin.readline().strip()
        else:
            if not sys.stdin.isatty():
                raise LaunchError("Use a terminal for the hidden token prompt, or pass --token-stdin.")
            token = getpass.getpass("Forgejo runner registration token: ").strip()
        if not token or any(char.isspace() for char in token):
            raise LaunchError("Expected a nonempty registration token without whitespace.")
        self.compose(
            "run", "--rm", "--no-deps", "-T", "runner",
            "/bin/forgejo-runner", "register", "--config", "/data/config.yaml",
            input_text=f"{INTERNAL_URL}\n{token}\n{self.name}\n",
        )
        if not self.registration.is_file():
            raise LaunchError("The runner did not save its registration credentials.")
        self.registration.chmod(0o600)
        self.compose("up", "-d", "runner")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="up", choices=("up", "register", "down", "status", "logs", "config"))
    parser.add_argument("--engine", choices=("podman", "docker"), default="podman")
    parser.add_argument("--engine-socket", type=Path)
    parser.add_argument("--project-name", default="cisandbox")
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    parser.add_argument("--state-dir", type=Path, default=state_home / "cisandbox")
    parser.add_argument("--port", type=int, default=3000, help="Forgejo's IPv4 loopback port (default: 3000)")
    parser.add_argument("--token-stdin", action="store_true", help="read the registration token from stdin")
    args = parser.parse_args(argv)
    if not PROJECT_NAME.fullmatch(args.project_name):
        parser.error("--project-name must start with a lowercase letter or digit and use only lowercase letters, digits, hyphens and underscores")
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535 for rootless use")
    if args.token_stdin and args.action != "register":
        parser.error("--token-stdin requires the register action")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        project = Project(args)
        project.check_compose()
        if args.action == "config":
            project.compose("config")
            return 0
        project.preflight()
        with project.locked_storage():
            if args.action == "up":
                project.up()
            elif args.action == "register":
                project.register(args.token_stdin)
            else:
                project.compose({"status": "ps"}.get(args.action, args.action))
    except KeyboardInterrupt:
        return 130
    except (LaunchError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
