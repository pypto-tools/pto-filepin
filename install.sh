#!/usr/bin/env bash
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd -P)
prefix=${PTO_FILEPIN_PREFIX:-/home/pypto-tools/pto-filepin}
bindir=${PTO_FILEPIN_BINDIR:-/usr/local/bin}
if [[ "$(realpath -m "$prefix")" == "$src" ]]; then
    echo "Choose a deployment directory separate from the checkout." >&2
    exit 1
fi
install -d -m 755 "$prefix" "$prefix/app" "$prefix/config" "$prefix/logs" "$prefix/tmp"
install -d -m 755 "$prefix/state"
mkdir -p "$bindir"
stage=$(mktemp "$prefix/app/.pto-filepin.XXXXXXXX")
trap 'rm -f "$stage"' EXIT
install -m 755 "$src/app/pto-filepin" "$stage"
mv -fT "$stage" "$prefix/app/pto-filepin"
if [[ ! -e "$prefix/config/filepin.json" ]]; then
    install -m 644 "$src/config/filepin.json" "$prefix/config/filepin.json"
fi
ln -sfnT "$(realpath "$prefix/app/pto-filepin")" "$bindir/pto-filepin"
