#!/usr/bin/env bash
# Builds the CloudMR Open WebUI frontend into <repo>/build, inside Docker.
# No Node.js is needed on the host. Nothing outside <repo>/build is written:
# the source is copied into the build container, which installs its own
# node_modules (npm ci) and runs the Vite build there.
#
#   cloudmr/scripts/build-frontend.sh
#
# Environment overrides:
#   BUILD_MEMORY   container memory limit       (default 7g; Docker needs >= 8 GB)
#   NODE_HEAP_MB   Node.js heap limit in MB     (default 6144)
#   NODE_IMAGE     build image                  (default node:22-bookworm-slim)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BUILD_MEMORY="${BUILD_MEMORY:-7g}"
NODE_HEAP_MB="${NODE_HEAP_MB:-6144}"
NODE_IMAGE="${NODE_IMAGE:-node:22-bookworm-slim}"
NPM_CACHE_VOLUME="cloudmr-frontend-npm-cache"

if [ ! -f "$REPO/package-lock.json" ] || [ ! -f "$REPO/cloudmr/Dockerfile.frontend-overlay" ]; then
  echo "error: $REPO is not the CloudMR Open WebUI repository" >&2
  exit 1
fi

echo "Building the frontend of $REPO"
echo "  image $NODE_IMAGE, memory $BUILD_MEMORY, heap ${NODE_HEAP_MB} MB (takes 15-30 min)"

docker run --rm --name cloudmr-frontend-build \
  --memory "$BUILD_MEMORY" \
  -v "$REPO":/repo \
  -v "$NPM_CACHE_VOLUME":/root/.npm \
  -e NODE_OPTIONS="--max-old-space-size=$NODE_HEAP_MB" \
  -e ONNXRUNTIME_NODE_INSTALL_CUDA=skip \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  "$NODE_IMAGE" sh -euc '
    mkdir /work
    tar -C /repo --exclude=./node_modules --exclude=./build --exclude=./.svelte-kit \
        --exclude=./.git --exclude=./backend -cf - . | tar -C /work -xf -
    cd /work
    echo "--- npm ci"
    npm ci --force --no-audit --no-fund
    echo "--- pyodide:fetch"
    npm run pyodide:fetch
    echo "--- vite build"
    node node_modules/vite/bin/vite.js build
    test -f build/index.html
    rm -rf /repo/build
    cp -R build /repo/build
    chown -R "$HOST_UID:$HOST_GID" /repo/build
  '

echo "Done: $REPO/build ($(du -sh "$REPO/build" | cut -f1))"
