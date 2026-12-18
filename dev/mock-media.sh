#!/bin/sh
# Creates (or with "reset", re-creates) the tiny test files in the folder POTATO_DEV_MOCK names in
# dev/dev.env. Uses a throwaway Alpine container, removed afterwards.
set -e
cd "$(dirname "$0")/.."
. ./dev/load-env.sh
trap 'docker rmi alpine:3 >/dev/null 2>&1 || true' EXIT
docker run --rm -i -v "$(dirname "$POTATO_DEV_MOCK"):/w" -e MOCK="$(basename "$POTATO_DEV_MOCK")" \
  alpine:3 sh -s -- "$@" < dev/make-mock-media.sh
