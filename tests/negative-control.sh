#!/usr/bin/env bash
# Prove the static checks can fail: repack IMAGE's initramfs without
# ironic-python-agent and require tests/check.py to reject it.
#
#   tests/negative-control.sh IMAGE [OUTDIR]
set -euo pipefail

image=$1
out=$(cd "${2:-out}" && pwd)
root=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'chmod -R u+w "$work"; rm -rf "$work"' EXIT

mkdir "$work/rootfs"
cp "$out/$image.kernel" "$work/"
(cd "$work/rootfs" && gzip -dc "$out/$image.initramfs" | cpio -idm --quiet -f 'dev/*')
chmod -R u+w "$work/rootfs"
rm -rf "$work/rootfs/opt/ironic-python-agent" "$work/rootfs/usr/local/bin/ironic-python-agent"
(cd "$work/rootfs" && find . | cpio -o -H newc --quiet | gzip -1) > "$work/$image.initramfs"
rm -rf "$work/rootfs"

if python3 "$root/tests/check.py" "$image" --dir "$work"; then
    echo "negative control FAILED: check.py passed an initramfs without ironic-python-agent" >&2
    exit 1
fi
echo "negative control passed: check.py rejected the broken initramfs"
