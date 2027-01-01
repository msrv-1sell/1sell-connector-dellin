#!/usr/bin/env bash
set -euo pipefail
umask 077

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
wheel_dir="${1:?Supply an output directory}"
mkdir -p -- "$wheel_dir"
wheel_dir=$(cd -- "$wheel_dir" && pwd)
python=$(command -v "${ONESELL_DELLIN_TEST_PYTHON:-python3}")
workspace=$(mktemp -d)
trap 'rm -r -- "$workspace"' EXIT
source_dir="$workspace/source"
target="$workspace/installed"
mkdir "$source_dir" "$target"

git -C "$repo" archive HEAD | tar -xf - -C "$source_dir"
find "$source_dir/pyproject.toml" "$source_dir/LICENSE" "$source_dir/src" -type f -exec chmod 600 {} +
export SOURCE_DATE_EPOCH=1798675200 PYTHONHASHSEED=0 PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1
"$python" -m pip wheel --no-build-isolation --no-index --no-deps -w "$wheel_dir" "$source_dir"
wheel="$wheel_dir/onesell_checkout_dellin-0.1.1-py3-none-any.whl"
expected=8f558d1a0245180d4520c0917918f13626ce60057d1b3ab77f704a9494d50090
printf '%s  %s\n' "$expected" "$wheel" | sha256sum --strict -c -
"$python" -m pip install --no-index --no-deps --no-compile --target "$target" "$wheel"
if unshare -Urn true 2>/dev/null; then
    PYTHONPATH="$target" unshare -Urn bash -c 'ip link set lo up && exec "$@"' -- \
        "$python" -m unittest discover -s "$source_dir/tests" -v
else
    sudo -n unshare --net bash -ce '
        ip link set lo up
        exec setpriv --reuid "$1" --regid "$2" --clear-groups env "PYTHONPATH=$3" \
            "$4" -m unittest discover -s "$5/tests" -v
    ' -- "$(id -u)" "$(id -g)" "$target" "$python" "$source_dir"
fi
