#!/bin/sh
# Creates (or with "reset", re-creates) the mock files in MockMedia on the Unraid host.
# Runs from claude-web or the Unraid terminal. Uses a throwaway Alpine container, removed afterwards.
set -e
docker run --rm -v /path/to:/w -v /path/to/potato/dev:/scripts:ro \
  alpine:3 sh /scripts/make-mock-media.sh "$@"
docker rmi alpine:3 >/dev/null 2>&1 || true
