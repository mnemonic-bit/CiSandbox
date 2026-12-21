#!/usr/bin/env bash
set -euo pipefail
umask 077

cd "$(dirname "$0")/.."
project=${CISANDBOX_SMOKE_PROJECT:?Set a unique disposable Compose project name}
state="${RUNNER_TEMP:?Set a temporary directory}/$project"
port=${CISANDBOX_SMOKE_PORT:-3300}
url="http://127.0.0.1:$port"
admin=smoke-admin
repo=smoke
repo_api="/repos/$admin/$repo"
launcher=(python3 launch.py --project-name "$project" --state-dir "$state" --port "$port")

if [[ ${1:-} == cleanup ]]; then
    [[ -d "$state" ]] || exit 0
    if [[ ${DUMP_LOGS:-false} == true ]]; then
        "${launcher[@]}" status || true
        "${launcher[@]}" logs || true
    fi
    "${launcher[@]}" down
    if podman volume exists "${project}_forgejo-data"; then
        podman volume rm "${project}_forgejo-data"
    fi
    rm -r -- "$state"
    exit
fi

[[ ${1:-} == run ]] || exit 2
mkdir -- "$state"

api() {
    local path=$1
    shift
    curl --disable --fail --silent --show-error --max-time 10 \
        --netrc-file "$state/netrc" "$@" "$url/api/v1$path"
}

"${launcher[@]}" up
curl --disable -fsS --max-time 10 "$url/api/healthz" | jq -e '.status == "pass"'

password="Aa1-$(openssl rand -hex 24)"
printf 'machine 127.0.0.1 login %s password %s\n' "$admin" "$password" > "$state/netrc"
printf 'protocol=http\nhost=127.0.0.1:%s\nusername=%s\npassword=%s\n' \
    "$port" "$admin" "$password" > "$state/git-credentials"

echo "Completing Forgejo installation"
# Use the first-run form endpoint with the rootless image's SQLite and path defaults.
printf 'admin_passwd=%s&admin_confirm_passwd=%s' "$password" "$password" |
    curl --disable -fsS --max-time 60 --output /dev/null \
        --data-binary @- \
        --data-urlencode 'db_type=sqlite3' \
        --data-urlencode 'db_path=/var/lib/gitea/data/gitea.db' \
        --data-urlencode 'app_name=CiSandbox smoke' \
        --data-urlencode 'repo_root_path=/var/lib/gitea/git/repositories' \
        --data-urlencode 'run_user=git' \
        --data-urlencode 'domain=localhost' \
        --data-urlencode 'http_port=3000' \
        --data-urlencode "app_url=$url/" \
        --data-urlencode 'log_root_path=/var/lib/gitea/data/log' \
        --data-urlencode 'disable_registration=on' \
        --data-urlencode "admin_name=$admin" \
        --data-urlencode "admin_email=$admin@example.invalid" \
        "$url/"
unset password

deadline=$((SECONDS + 60))
until curl --disable -fsS --max-time 5 "$url/api/healthz" 2>/dev/null |
    jq -e '.status == "pass" and (.checks | length > 0)' >/dev/null; do
    if (( SECONDS >= deadline )); then
        echo "Forgejo installation did not become healthy" >&2
        exit 1
    fi
    sleep 2
done
api /user | jq -e --arg admin "$admin" '.login == $admin and .is_admin'

echo "Creating a private, Actions-enabled repository"
api /user/repos -H 'Content-Type: application/json' \
    --data '{"name":"smoke","private":true,"default_branch":"main"}' |
    jq -e '.private'
api "$repo_api" -X PATCH -H 'Content-Type: application/json' \
    --data '{"has_actions":true}' | jq -e '.private and .has_actions'

echo "Registering the repository-scoped runner"
api "$repo_api/actions/runners/registration-token" | jq -er '.token | select(length > 0)' |
    "${launcher[@]}" register --token-stdin
api "$repo_api/actions/runners" | jq -e --arg project "$project" '
    any(.[]; .name == $project)
'

echo "Pushing the example workflow to Forgejo"
git init --quiet --initial-branch=main "$state/repo"
mkdir -p "$state/repo/.forgejo/workflows"
cp examples/smoke.yaml "$state/repo/.forgejo/workflows/smoke.yaml"
git -C "$state/repo" add .forgejo/workflows/smoke.yaml
git -C "$state/repo" -c user.name=CiSandbox -c user.email=ci@example.invalid \
    commit --quiet -m "Run the CiSandbox smoke workflow"
commit=$(git -C "$state/repo" rev-parse HEAD)
GIT_TERMINAL_PROMPT=0 SMOKE_GIT_CREDENTIALS="$state/git-credentials" \
    git -C "$state/repo" -c credential.helper= \
    -c 'credential.helper=!f() { if test "$1" = get; then cat "$SMOKE_GIT_CREDENTIALS"; fi; }; f' \
    push "$url/$admin/$repo.git" main

deadline=$((SECONDS + 360))
previous=
while (( SECONDS < deadline )); do
    status=$(api "$repo_api/actions/runs" | jq -r --arg commit "$commit" '
        [.workflow_runs[]? | select(.commit_sha == $commit and .workflow_id == "smoke.yaml")][0].status // "not created"
    ')
    if [[ $status != "$previous" ]]; then
        echo "Forgejo smoke run: $status"
        previous=$status
    fi
    case "$status" in
        success) exit 0 ;;
        failure|cancelled|skipped) exit 1 ;;
    esac
    sleep 3
done
echo "Timed out waiting for the Forgejo smoke run" >&2
exit 1
