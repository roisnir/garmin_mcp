#!/usr/bin/env bash
# Build the image, start it with the compose settings and check that it is
# locked down. Uses a throwaway project, volume and container, removed at the end.
#   GARMIN_MCP_CHECK_NAME  project and container name (default garmin_mcp-check)
#   GARMIN_MCP_CHECK_PORT  local port to publish on (default 18027)
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
name=${GARMIN_MCP_CHECK_NAME:-garmin_mcp-check}
port=${GARMIN_MCP_CHECK_PORT:-18027}

# Cleanup deletes the project's volume, so never reuse one that exists.
if docker container inspect "$name" >/dev/null 2>&1 ||
    [ -n "$(docker volume ls -q --filter "label=com.docker.compose.project=$name")" ]; then
    echo "A container or volume for '$name' already exists; not touching it." >&2
    exit 1
fi

config=$(mktemp -d)
chmod 755 "$config"
export GARMIN_MCP_CONTAINER_NAME=$name
export GARMIN_MCP_CONFIG_DIR=$config
export GARMIN_MCP_ENV_FILE=$config/no-env-file
export GARMIN_MCP_PUBLISH_ADDRESS=127.0.0.1
export GARMIN_MCP_PUBLISHED_PORT=$port

compose() { docker compose --env-file /dev/null -p "$name" "$@"; }
cleanup() {
    compose down --volumes --rmi local >/dev/null 2>&1 || true
    rm -rf "$config"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $1" >&2
    compose logs >&2 || true
    exit 1
}
check() { # description, actual, expected
    [ "$2" = "$3" ] || fail "$1: got '$2', expected '$3'"
    echo "ok: $1"
}
inside() { compose exec -T garmin-mcp "$@"; }

compose up --detach --build

for _ in $(seq 60); do
    curl --silent --fail "http://127.0.0.1:$port/healthz" >/dev/null && break
    sleep 1
done
curl --silent --fail "http://127.0.0.1:$port/healthz" >/dev/null || fail "server did not start"
echo "ok: server answers on the published port"

check "runs as the fixed non-root user" "$(inside id -u)" 10001
check "root filesystem is read-only" \
    "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$name")" true
check "all capabilities are dropped" \
    "$(inside grep CapEff /proc/1/status | awk '{print $2}')" 0000000000000000
check "no new privileges" \
    "$(inside grep NoNewPrivs /proc/1/status | awk '{print $2}')" 1
check "published on 127.0.0.1 only" "$(docker port "$name" 8000)" "127.0.0.1:$port"
check "/data is the only writable mount" \
    "$(docker inspect -f '{{range .Mounts}}{{if .RW}}{{.Destination}};{{end}}{{end}}' "$name")" "/data;"

# Try to create a file in every directory. /dev, /proc and /sys are the kernel's.
writable=$(inside python - <<'PY'
import os

found = []
for folder, subfolders, _ in os.walk("/"):
    subfolders[:] = [
        s for s in subfolders if os.path.join(folder, s) not in ("/dev", "/proc", "/sys")
    ]
    probe = os.path.join(folder, ".write-probe")
    try:
        os.close(os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except OSError:
        continue
    os.unlink(probe)
    if not folder.startswith(("/data", "/tmp")):
        found.append(folder)
for folder in ("/data", "/tmp"):
    if not os.access(folder, os.W_OK):
        found.append(f"not writable: {folder}")
print(" ".join(found))
PY
)
check "can write to /data and /tmp and nowhere else" "$writable" ""

saved=$(inside python -c \
    'from garmin_mcp import user_files; print(user_files.save("course", 1, "gpx", b"x"))')
check "the server can keep a user's file" \
    "$saved $(inside stat -c '%a %u' /data/files/local/course-1.gpx)" "course-1.gpx 600 10001"
inside test ! -e /app/tests || fail "tests are in the image"
echo "ok: no tests in the image"
