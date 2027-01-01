#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
IMAGE="tracke-alk-l1-ns:local"
CONTAINER_NAME="tracke-alk-l1-ns-$$-${RANDOM}"

docker build -q -f "$SCRIPT_DIR/Dockerfile" -t "$IMAGE" "$REPO_ROOT" >/dev/null

# Minimal flags proved necessary on Ubuntu 24.04 (default seccomp stays active, no --privileged):
# - --cap-drop=ALL plus SYS_ADMIN, SETUID, SETGID: unshare/mount and newuidmap/newgidmap
# - --security-opt apparmor=unconfined: docker-default AppArmor blocks mount inside userns
exec docker run --rm \
    --name "$CONTAINER_NAME" \
    --cap-drop=ALL \
    --cap-add=SYS_ADMIN \
    --cap-add=SETUID \
    --cap-add=SETGID \
    --security-opt apparmor=unconfined \
    -v "$REPO_ROOT:/opt/alk:ro" \
    -e ALK_NAMESPACE_IN_CONTAINER=1 \
    -e ALK_HANDLER_ISOLATION=namespace \
    -e PYTHONPATH=/opt/alk/src \
    -e PYTHONDONTWRITEBYTECODE=1 \
    "$IMAGE" \
    /opt/alk-venv/bin/pytest -q -o cache_dir=/tmp/pytest-cache \
    /opt/alk/tests/envkit/test_namespace_child_linux.py "$@"
