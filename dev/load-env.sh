# Sourced by the dev scripts: reads dev/dev.env (see dev.env.example).
if [ ! -f dev/dev.env ]; then
  echo "dev/dev.env is missing: copy dev/dev.env.example to dev/dev.env and set your paths." >&2
  exit 1
fi
. ./dev/dev.env
: "${POTATO_DEV_MOCK:?is not set in dev/dev.env}" "${POTATO_DEV_CONFIG:?is not set in dev/dev.env}"
