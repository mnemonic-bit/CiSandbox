# Repository guidance

CiSandbox runs Forgejo and its Actions runner on a rootless container engine. Podman is the default; use the launcher so the same socket is used for preflight, Compose, and the runner.

- Start with [docker-compose.yml](docker-compose.yml) for service wiring, mounts, and networking. Keep the engine socket out of Forgejo and workflow containers.
- Check [runner-config.yaml](runner-config.yaml) for job execution changes. Keep the Docker-backed label and test the no-socket/no-host-volume defaults; do not describe the default image as an allowlist.
- Keep registration credentials in private project storage and out of the repository, command arguments and logs.
- Run `python3 -m unittest discover -s tests -v`, `python3 launch.py config`, and `docker compose config --quiet` when changing the stack. On a host with rootless Podman, use the [README quickstart](README.md#quickstart) to run the example workflow in a disposable project.
