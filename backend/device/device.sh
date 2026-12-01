#!/bin/sh
set -eu
root=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd)
export UV_PROJECT_ENVIRONMENT="$root/.venv"
# Some ZIP extractors discard executable mode bits.
if [ ! -x "$root/bin/uv" ]; then chmod u+x "$root/bin/uv"; fi
exec "$root/bin/uv" run --project "$root" --locked python -I "$root/device.pyz" "$@"
