#!/bin/sh
# Builds potato from this repo as potato:dev and (re)creates the potato-dev container:
# port 8384, no password, Movies and TV read-only, MockMedia writable.
# Its database lives in /path/to/potato-dev, outside appdata, and its potato work folder in
# /path/to/potato-dev/work. Paths after -v are host paths. /dev/dri: the Intel graphics, for hardware encoding.
set -e
cd "$(dirname "$0")/.."
docker build -q --label potato.dev=1 -t potato:dev .
docker rm -f potato-dev >/dev/null 2>&1 || true
docker run -d --name potato-dev --restart unless-stopped \
  --label "net.unraid.docker.webui=http://[IP]:[PORT:5000]/" \
  -e POTATO_DEV=1 -e TZ=Europe/London -e PUID=99 -e PGID=100 -e UMASK=000 \
  -p 8384:5000 --device /dev/dri \
  -v /path/to/Movies:/data/Movies:ro \
  -v /path/to/TV:/data/TV:ro \
  -v /path/to/MockMedia:/data/MockMedia \
  -v /path/to/potato-dev:/config \
  -v /path/to/potato-dev/work:/work \
  potato:dev
docker image prune -f --filter label=potato.dev=1 >/dev/null
