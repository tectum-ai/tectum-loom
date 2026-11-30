#!/usr/bin/env bash
# Fresh-container install: build the image, run `loom init --defaults && loom` with no
# network, and wait for Docker's own health check to report healthy. Then
# `loom config check` must pass inside. The container and image are always removed.
#
#   scripts/container-smoke.sh        (needs docker; run by scripts/ci.sh when available)
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

tag="tectum-loom-smoke:$$"
name="tectum-loom-smoke-$$"
cleanup() {
    docker rm -f "$name" >/dev/null 2>&1
    docker rmi -f "$tag" >/dev/null 2>&1
}
trap cleanup EXIT

echo "building $tag"
docker build -q -t "$tag" -f deploy/Dockerfile . >/dev/null || { echo "image build failed"; exit 1; }

docker run -d --name "$name" --network none "$tag" \
    sh -c 'loom init --defaults && exec loom' >/dev/null || { echo "container did not start"; exit 1; }

status=""
for _ in $(seq 1 45); do                       # up to ~90s: start period + a few intervals
    status="$(docker inspect -f '{{.State.Health.Status}}' "$name" 2>/dev/null)"
    running="$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)"
    [ "$status" = "healthy" ] && break
    [ "$running" != "true" ] && break
    sleep 2
done
echo "health: ${status:-none}"
if [ "$status" != "healthy" ]; then
    echo "--- container log (last 30 lines)"
    docker logs --tail 30 "$name" 2>&1
    exit 1
fi

docker exec "$name" loom config check >/dev/null || { echo "loom config check failed inside the container"; exit 1; }
docker exec "$name" sh -c 'test "$(stat -c %a /app/.env)" = 600' \
    || { echo ".env in the container is not mode 600"; exit 1; }
echo "fresh container: loom init --defaults → healthy, config check ok, .env 600"
