#!/usr/bin/env bash
set -euo pipefail

# Installs the Docker CLI from Docker's official APT repository.
# This installs the client only; it does not install or start a Docker daemon.

if [[ "${EUID}" -eq 0 ]]; then
  SUDO=()
elif command -v sudo >/dev/null 2>&1; then
  SUDO=(sudo)
else
  echo "Run this script as root or install sudo and run it with sudo." >&2
  exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "This script requires an apt-based container (such as Debian or Ubuntu)." >&2
  exit 1
fi

if [[ ! -r /etc/os-release ]]; then
  echo "Cannot identify the operating system: /etc/os-release is missing." >&2
  exit 1
fi

. /etc/os-release
case "${ID:-}" in
  debian|ubuntu) ;;
  *)
    echo "Unsupported distribution '${ID:-unknown}'. This script supports Debian and Ubuntu." >&2
    exit 1
    ;;
esac

CODENAME="${VERSION_CODENAME:-}"
if [[ -z "$CODENAME" ]]; then
  echo "Could not determine the distribution codename from /etc/os-release." >&2
  exit 1
fi

ARCH="$(dpkg --print-architecture)"
KEYRING_DIR=/etc/apt/keyrings
KEYRING_FILE="$KEYRING_DIR/docker.asc"

"${SUDO[@]}" apt-get update
"${SUDO[@]}" apt-get install -y ca-certificates curl
"${SUDO[@]}" install -m 0755 -d "$KEYRING_DIR"
curl -fsSL "https://download.docker.com/linux/${ID}/gpg" | "${SUDO[@]}" tee "$KEYRING_FILE" >/dev/null
"${SUDO[@]}" chmod a+r "$KEYRING_FILE"

printf 'deb [arch=%s signed-by=%s] https://download.docker.com/linux/%s %s stable\n' \
  "$ARCH" "$KEYRING_FILE" "$ID" "$CODENAME" \
  | "${SUDO[@]}" tee /etc/apt/sources.list.d/docker.list >/dev/null

"${SUDO[@]}" apt-get update
"${SUDO[@]}" apt-get install -y docker-ce-cli

echo "Docker CLI installed. Check it with: docker --version"
echo "A Docker daemon is not included; connect this container to an available Docker daemon to run Docker commands."
