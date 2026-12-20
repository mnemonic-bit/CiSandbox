# CiSandbox

Run a local Git forge and GitHub Actions-compatible CI with **Forgejo** and **Forgejo Runner**. Like [OpenHandsSandbox](https://github.com/mnemonic-bit/OpenHandsSandbox), CiSandbox uses a rootless container engine and launches workload containers as siblings, not with Docker-in-Docker. It is a separate stack and does not require OpenHandsSandbox.

Forgejo is a community-governed fork of Gitea. Both provide Git hosting and GitHub Actions-style workflows with separate runners, but they have different release and runner ecosystems. CiSandbox uses Forgejo and keeps CI workloads, runner credentials, and forge upgrades separate from the OpenHandsSandbox app stack.

## Quickstart

Use a Linux account with Python 3.9+, rootless Podman with a DNS-enabled bridge (Netavark with Aardvark DNS), and `podman-compose` 1.0.6 or newer (`--in-pod=false` support; tested on 1.6.0). On macOS or Windows, use a Linux VM or WSL. Do not run the launcher with `sudo`.

```sh
systemctl --user enable --now podman.socket
python3 launch.py up
```

1. Open <http://127.0.0.1:3000/> and complete Forgejo's initial setup. Keep **SQLite3** selected and create an administrator account in the setup form. The default instance only listens on host loopback; use HTTP for local Git operations.
2. Create a **private** repository in Forgejo. Under the repository's **Settings → Actions → Runners**, open **Show registration token** and copy the token. Prefer a repository-scoped runner; do not use an instance-wide token unless all repositories on the instance are trusted.
3. Register from the same checkout and paste the token at the hidden prompt. The launcher uses `http://forgejo:3000/` inside the Compose network and starts the runner after it registers. The runner should then appear online in Forgejo. The pinned runner prints a deprecation notice for token-based registration; registration still works with these versions.

   ```sh
   python3 launch.py register
   python3 launch.py status
   ```

4. Copy [the example workflow](examples/smoke.yaml) to `.forgejo/workflows/smoke.yaml` in the new repository, commit and push it to Forgejo, and open the **Actions** tab. The workflow checks out the pushed commit and runs Git and Node.js in a sibling container. If the tab is missing, enable Actions in the repository settings.

Use `python3 launch.py logs` to troubleshoot and `python3 launch.py down` to stop the services. `up` starts the registered runner again on restart. Forgejo repositories, SQLite data and configuration are in the Compose project's `forgejo-data` volume; do not delete it unless you intend to reset Forgejo. Runner credentials and generated configuration are in `${XDG_STATE_HOME:-$HOME/.local/state}/cisandbox/<engine>/<project>/runner/`. Back up both locations if the stack matters to you. If you delete a runner in Forgejo and want to replace it, stop the stack, remove only its local `.runner` file, bring Forgejo back up, and register with a fresh token.

### Options

- `--port 3001` selects another HTTP port. `--project-name` and `--state-dir` select the Compose project and runner state location. Use a unique project name and port per stack, and repeat custom options for each command.
- `--engine docker` selects **rootless Docker Engine** and the Docker Compose plugin instead of Podman. Start its user service first (`systemctl --user start docker`). The launcher rejects a rootful daemon. Rootless Docker support is not covered by the Podman smoke check.
- `--engine-socket /path/to/engine.sock` overrides the socket under `$XDG_RUNTIME_DIR` (default `/run/user/<uid>`). Use the owning unprivileged account.
- `register --token-stdin` accepts the token on stdin for automation. Never pass it as a command-line argument or commit the registration file.

## Trust boundary

- Only the runner service mounts the raw engine socket. It runs as container UID 0, mapped to the unprivileged owner by the rootless engine. Its socket is still fully capable of controlling that user's engine; a read-only bind does **not** make the API read-only. Run the stack under a dedicated unprivileged account if that engine or account otherwise has access to important data.
- Jobs use a Docker-backed label, not a host executor. `runner-config.yaml` does not pass the socket into jobs or allow workflow-requested volumes, leaves privileged mode off, and sets `no-new-privileges` on job containers. Jobs and Forgejo share a project bridge so jobs can clone and report results. That bridge is not an isolation boundary between workflows.
- This stack does **not** use the OpenHandsSandbox policy proxy or enforce an image-prefix allowlist. The runner's label selects a default image, not an allowlist for workflows that specify other images. Run only trusted workflows and dependencies; do not expose this runner to arbitrary repositories or untrusted pull requests. The runner service disables SELinux container labeling for access to the Podman socket; it does not relabel the host socket.

## Shell checks

```sh
python3 -m unittest discover -s tests -v
python3 launch.py config
docker compose config --quiet
```

For a live check, follow the quickstart and check that the runner is online and the example workflow succeeds in Forgejo. This requires a rootless engine, the matching Compose provider and access to the image registries and GitHub.
