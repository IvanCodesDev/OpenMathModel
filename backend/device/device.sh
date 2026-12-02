#!/bin/sh
set -eu
root=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd)
# Some ZIP extractors discard executable mode bits.
if [ ! -x "$root/bin/uv" ]; then chmod u+x "$root/bin/uv"; fi
case ${OMM_DEVICE_SCIENCE:-0} in
    0) export UV_PROJECT_ENVIRONMENT="$root/.venv" ;;
    1) export UV_PROJECT_ENVIRONMENT="$root/.venv-science"
       exec "$root/bin/uv" run --project "$root" --locked --extra science python -I "$root/device.pyz" "$@" ;;
    cuda) export UV_PROJECT_ENVIRONMENT="$root/.venv-cuda"
          exec "$root/bin/uv" run --project "$root" --locked --extra science --extra cuda python -I "$root/device.pyz" "$@" ;;
    *) echo 'OMM_DEVICE_SCIENCE must be 0, 1, or cuda' >&2; exit 2 ;;
esac
exec "$root/bin/uv" run --project "$root" --locked python -I "$root/device.pyz" "$@"
