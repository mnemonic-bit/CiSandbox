import io
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from launch import INTERNAL_URL, ROOT, LaunchError, Project, engine_is_rootless, main, parse_args


class LauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = Project(parse_args([
            "--state-dir", str(self.root), "--project-name", "ci-test", "--port", "3020",
        ]))

    def test_engine_selection(self):
        self.assertTrue(engine_is_rootless("podman", {"host": {"security": {"rootless": True}}}))
        self.assertFalse(engine_is_rootless("podman", {"host": {"security": {"rootless": False}}}))
        self.assertTrue(engine_is_rootless("docker", {"SecurityOptions": ["name=rootless", "name=seccomp,profile=builtin"]}))
        self.assertFalse(engine_is_rootless("docker", {"SecurityOptions": ["name=seccomp,profile=builtin"]}))
        docker = Project(parse_args(["--engine", "docker", "--engine-socket", str(self.root / "custom.sock")]))
        self.assertEqual(docker.env["DOCKER_HOST"], f"unix://{self.root}/custom.sock")
        self.assertEqual(docker.compose_command[:2], ("docker", "compose"))

    def test_preflight_rejects_non_socket(self):
        self.project.socket = self.root / "engine.sock"
        self.project.socket.touch()
        with patch("launch.os.getuid", return_value=1000):
            with self.assertRaisesRegex(LaunchError, "Expected a Unix socket"):
                self.project.preflight()

    def test_daemon_info_failures_exit_without_dispatch(self):
        cases = (
            (1, "", "connection refused", "Cannot reach podman"),
            (0, "not JSON", "", "Expecting value"),
            (0, '{"host": {"security": {"rootless": false}}}', "", "does not serve the selected rootless"),
        )
        for returncode, stdout, stderr, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                with (
                    patch("launch.Project", return_value=self.project),
                    patch("launch.os.getuid", return_value=1000),
                    patch.object(type(self.project.socket), "stat", return_value=SimpleNamespace(
                        st_mode=stat.S_IFSOCK, st_uid=1000,
                    )),
                    patch.object(self.project, "check_compose"),
                    patch.object(self.project, "locked_storage") as lock,
                    patch("launch.subprocess.run", return_value=subprocess.CompletedProcess(
                        ("podman", "info"), returncode, stdout, stderr,
                    )) as run,
                    patch("sys.stderr", new_callable=io.StringIO) as error,
                ):
                    self.assertEqual(main(["up"]), 1)
                    self.assertIn(diagnostic, error.getvalue())
                    if stderr:
                        self.assertIn(stderr, error.getvalue())
                    run.assert_called_once_with(
                        ("podman", "info", "--format", "json"), env=self.project.env, cwd=ROOT,
                        text=True, capture_output=True, timeout=30,
                    )
                    lock.assert_not_called()

    def test_old_podman_compose_has_upgrade_diagnostic(self):
        with patch("launch.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "usage: podman-compose [-h] [-f file]"
            run.return_value.stderr = ""
            with self.assertRaisesRegex(LaunchError, "needs podman-compose 1.0.6 or newer"):
                self.project.check_compose()
            self.assertEqual(run.call_args.args[0], ("podman-compose", "--help"))

    def test_runner_storage_and_network(self):
        with self.project.locked_storage():
            self.project.prepare_runner()
            with self.assertRaisesRegex(LaunchError, "Another launcher"):
                with self.project.locked_storage():
                    self.fail("storage should be locked")
        self.assertEqual(stat.S_IMODE(self.project.runner_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.project.storage.stat().st_mode), 0o700)
        self.assertEqual(self.project.env["CISANDBOX_NETWORK"], "ci-test-actions")
        config = (self.project.runner_dir / "config.yaml").read_text()
        self.assertIn('network: "ci-test-actions"', config)
        self.assertIn('docker_host: "-"', config)
        self.assertIn("valid_volumes: []", config)
        self.assertIn("privileged: false", config)
        self.assertIn("no-new-privileges:true", config)

    def test_wide_storage_permissions_are_rejected(self):
        os.makedirs(self.project.storage)
        self.project.storage.chmod(0o755)
        with self.assertRaisesRegex(LaunchError, "private directory"):
            with self.project.locked_storage():
                self.fail("storage should not be accessible to other accounts")

    def test_registration_requires_completed_forgejo_setup(self):
        with patch("launch.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"status": "pass"}')
            with self.assertRaisesRegex(LaunchError, "Finish the initial Forgejo setup"):
                self.project.wait_for_forgejo(installed=True)

    def test_registration_uses_anonymous_forgejo_health_endpoint(self):
        with patch("launch.build_opener") as opener:
            get = opener.return_value.open
            get.return_value = io.BytesIO(b'{"status": "pass", "checks": {"database:ping": [{"status": "pass"}]}}')
            self.project.wait_for_forgejo(installed=True)
            get.assert_called_once_with(self.project.url + "api/healthz", timeout=2)

    def test_readiness_retries_until_healthy(self):
        with (
            patch("launch.build_opener") as opener,
            patch("launch.time.monotonic", side_effect=[0, 0, 1, 2, 3]),
            patch("launch.time.sleep") as sleep,
        ):
            get = opener.return_value.open
            get.side_effect = [
                OSError("connection refused"), io.BytesIO(b"invalid JSON"),
                io.BytesIO(b'{"status": "fail"}'), io.BytesIO(b'{"status": "pass"}'),
            ]
            self.project.wait_for_forgejo()
            self.assertEqual(get.call_args_list, [call(self.project.url + "api/healthz", timeout=2)] * 4)
            self.assertEqual(sleep.call_args_list, [call(1)] * 3)

    def test_readiness_timeout_exits_without_starting_runner(self):
        with self.project.locked_storage():
            self.project.prepare_runner()
            self.project.registration.touch()
        with (
            patch("launch.Project", return_value=self.project),
            patch.object(self.project, "check_compose"),
            patch.object(self.project, "preflight"),
            patch.object(self.project, "compose") as compose,
            patch("launch.build_opener") as opener,
            patch("launch.time.monotonic", side_effect=[0, 44, 45]),
            patch("launch.time.sleep") as sleep,
            patch("sys.stderr", new_callable=io.StringIO) as error,
        ):
            get = opener.return_value.open
            get.return_value = io.BytesIO(b'{"status": "fail"}')
            self.assertEqual(main(["up"]), 1)
            self.assertIn(f"Forgejo is not ready at {self.project.url}", error.getvalue())
            get.assert_called_once_with(self.project.url + "api/healthz", timeout=2)
            sleep.assert_called_once_with(1)
            compose.assert_called_once_with("up", "-d", "forgejo")

    def test_up_only_starts_runner_after_registration(self):
        with (
            patch.object(self.project, "compose") as compose,
            patch.object(self.project, "wait_for_forgejo") as wait,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self.project.up()
            compose.assert_called_once_with("up", "-d", "forgejo")
            wait.assert_called_once_with()
            self.assertIn("Runner not registered", stdout.getvalue())

            self.project.registration.touch()
            compose.reset_mock()
            self.project.up()
            self.assertEqual(compose.call_args_list, [call("up", "-d", "forgejo"), call("up", "-d", "runner")])

    def test_register_sends_token_via_stdin_and_preserves_existing_registration(self):
        def create_registration(*args, **kwargs):
            if args[0] == "run":
                self.project.registration.touch()

        with (
            patch.object(self.project, "compose", side_effect=create_registration) as compose,
            patch.object(self.project, "wait_for_forgejo") as wait,
            patch("sys.stdin", io.StringIO("example-token\n")),
        ):
            self.project.register(token_stdin=True)
            wait.assert_called_once_with(installed=True)
            self.assertEqual(compose.call_args_list, [
                call(
                    "run", "--rm", "--no-deps", "-T", "runner",
                    "/bin/forgejo-runner", "register", "--config", "/data/config.yaml",
                    input_text=f"{INTERNAL_URL}\nexample-token\nci-test\n",
                ),
                call("up", "-d", "runner"),
            ])
            self.assertEqual(stat.S_IMODE(self.project.registration.stat().st_mode), 0o600)
            compose.reset_mock()
            with self.assertRaisesRegex(LaunchError, "already registered"):
                self.project.register(token_stdin=True)
            compose.assert_not_called()

    def test_missing_registration_output_exits_without_starting_runner(self):
        with (
            patch("launch.Project", return_value=self.project),
            patch.object(self.project, "check_compose"),
            patch.object(self.project, "preflight"),
            patch.object(self.project, "wait_for_forgejo"),
            patch.object(self.project, "compose") as compose,
            patch("sys.stdin", io.StringIO("example-token\n")),
            patch("sys.stderr", new_callable=io.StringIO) as error,
        ):
            self.assertEqual(main(["register", "--token-stdin"]), 1)
            self.assertIn("The runner did not save its registration credentials.", error.getvalue())
            compose.assert_called_once_with(
                "run", "--rm", "--no-deps", "-T", "runner",
                "/bin/forgejo-runner", "register", "--config", "/data/config.yaml",
                input_text=f"{INTERNAL_URL}\nexample-token\nci-test\n",
            )

    def test_main_dispatches_commands(self):
        cases = (
            ([], call.up()),
            (["register"], call.register(False)),
            (["register", "--token-stdin"], call.register(True)),
            (["status"], call.compose("ps")),
            (["logs"], call.compose("logs")),
            (["down"], call.compose("down")),
            (["config"], call.compose("config")),
        )
        for argv, command in cases:
            with self.subTest(argv=argv), patch("launch.Project") as factory:
                project = factory.return_value
                self.assertEqual(main(argv), 0)
                expected = [call.check_compose()]
                if argv != ["config"]:
                    expected.extend([call.preflight(), call.locked_storage(), call.locked_storage().__enter__()])
                expected.append(command)
                if argv != ["config"]:
                    expected.append(call.locked_storage().__exit__(None, None, None))
                self.assertEqual(project.mock_calls, expected)

    def test_main_handles_compose_error_and_interruption(self):
        for failure, exit_code in ((subprocess.CalledProcessError(7, "compose"), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(exit_code=exit_code):
                with patch("launch.Project") as factory, patch("sys.stderr", new_callable=io.StringIO) as error:
                    factory.return_value.compose.side_effect = failure
                    self.assertEqual(main(["config"]), exit_code)
                    self.assertEqual(error.getvalue(), f"{failure}\n" if exit_code == 1 else "")

    def test_script_returns_usage_error_for_invalid_arguments(self):
        result = subprocess.run(
            (sys.executable, str(ROOT / "launch.py"), "config", "--port", "80"),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--port must be between 1024 and 65535", result.stderr)
