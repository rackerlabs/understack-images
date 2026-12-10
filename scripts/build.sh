#!/usr/bin/env bash
# Build one image from images.toml into OUTDIR (default: out/).
#
#   scripts/build.sh IMAGE [OUTDIR]
#
# ipa images need the Python packages in requirements.txt installed in the
# active environment. The esp image copies signed binaries from Ubuntu
# packages, so it needs an Ubuntu host with:
#   apt install grub-efi-amd64-signed shim-signed mtools dosfstools
set -euo pipefail

if [ $# -lt 1 ]; then
    echo "usage: $0 IMAGE [OUTDIR]" >&2
    exit 2
fi

image=$1
root=$(cd "$(dirname "$0")/.." && pwd)
out=$(mkdir -p "${2:-out}" && cd "${2:-out}" && pwd)
kind=$(python3 "$root/scripts/images.py" get "$image" kind)

# Record the Debian package versions a build copied binaries from, so check.py
# can put them in the image manifest.
record_packages() {
    dpkg-query -W -f '${Package} ${Version}\n' "$@" > "$out/$image.packages.txt"
}

build_ipa() {
    local definition ipab_elements
    definition=$(python3 "$root/scripts/images.py" get "$image" definition)
    # ironic-python-agent-builder installs its DIB elements as package data.
    ipab_elements="$(python3 -c 'import sysconfig; print(sysconfig.get_path("data"))')/share/ironic-python-agent-builder/dib"
    if [ ! -d "$ipab_elements" ]; then
        echo "ironic-python-agent-builder elements not found at $ipab_elements" >&2
        echo "install them with: pip install -r requirements.txt" >&2
        exit 1
    fi
    export ELEMENTS_PATH="$ipab_elements:$root/ipa/elements"
    # diskimage-builder writes IMAGE.kernel and IMAGE.initramfs to the cwd.
    (cd "$out" && diskimage-builder "$root/$definition")
}

build_esp() {
    local tmp
    tmp=$(mktemp -d)
    # Ironic embeds this FAT image as the El Torito boot image of the ISOs it
    # builds for virtual media boot. shim is loaded as the removable-media
    # default loader and chains to GRUBX64.efi next to it; grub then reads the
    # grub.cfg Ironic writes to the ISO.
    cp /usr/lib/shim/shimx64.efi.signed "$tmp/bootx64.efi"
    cp /usr/lib/grub/x86_64-efi-signed/grubnetx64.efi.signed "$tmp/grubx64.efi"
    rm -f "$out/esp.img"
    dd if=/dev/zero of="$out/esp.img" bs=4096 count=1024 status=none
    mkfs.msdos -F 12 -n ESP_IMAGE "$out/esp.img" > /dev/null
    mmd -i "$out/esp.img" ::EFI ::EFI/BOOT
    mcopy -i "$out/esp.img" "$tmp/bootx64.efi" ::EFI/BOOT/BOOTX64.efi
    mcopy -i "$out/esp.img" "$tmp/grubx64.efi" ::EFI/BOOT/GRUBX64.efi
    mdir -i "$out/esp.img" ::EFI/BOOT
    rm -rf "$tmp"
    record_packages shim-signed grub-efi-amd64-signed
}

"build_$kind"
echo "built $image into $out:"
while read -r artifact; do
    ls -l "$out/$artifact"
done < <(python3 "$root/scripts/images.py" artifacts "$image")
