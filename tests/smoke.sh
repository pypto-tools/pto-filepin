#!/usr/bin/env bash
# From the repository root. 'userns' needs subordinate UID/GID mappings and util-linux 2.39+.
# 'strict' needs host CAP_SYS_ADMIN and kernel tmpfs noswap support, e.g. sudo tests/smoke.sh strict.
set -euo pipefail
cd "$(dirname "$0")/.."
case ${1:-userns} in
    userns) flags=(--map-root-user --map-auto); options=size=32M,mode=755 ;;
    strict) flags=(); options=size=32M,mode=755,noswap ;;
    *) exit 2 ;;
esac
exec unshare "${flags[@]}" --mount --propagation private bash -seu -- "$options" <<'CHILD'
options=$1
# /mnt is shadowed only inside the new mount namespace; no persistent deployment.
mount -t tmpfs -o "$options" tmpfs /mnt
export FILEPIN_TEST_TMP=/mnt FILEPIN_TEST_MULTIUSER=1
python3 -m unittest discover -s tests -v
if [[ $options == *,noswap ]]; then
    PTO_FILEPIN_PREFIX=/mnt/test-install PTO_FILEPIN_BINDIR=/mnt/bin ./install.sh
    mkdir /mnt/store
    echo '{"cache_root":"/mnt/store"}' > /mnt/test-install/config/filepin.json
    dd if=/dev/urandom of=/mnt/source bs=1M count=4 status=none
    target=$(/mnt/bin/pto-filepin pin demo /mnt/source)
    /mnt/bin/pto-filepin list
    cmp /mnt/source "$target/source"
    /mnt/bin/pto-filepin release demo
    test ! -e "$target"
fi
CHILD
