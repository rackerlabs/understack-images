#!/usr/bin/env python3
"""Boot the ESP image in QEMU/OVMF the way Ironic uses it.

    tests/boot_esp.py [IMAGE] [--dir out] [--timeout SECONDS]

For UEFI virtual media boot Ironic builds an ISO with esp.img as the El
Torito EFI boot image at boot/grub/efiboot.img, and writes its grub config to
[DEFAULT]grub_config_path on the ISO. The ESP's GRUB (Ubuntu's grubnetx64)
reads /grub/grub.cfg, so Ironic must set grub_config_path = grub/grub.cfg;
Ironic's own default (EFI/BOOT/grub.cfg) leaves GRUB at a bare prompt. This
test builds
the same ISO with a grub.cfg that prints a marker and powers off, then boots
it with OVMF. It passes when the marker reaches the serial console, which
shows that firmware loaded shim, shim chained to GRUB, and GRUB found and ran
the config Ironic writes.

The serial console is written to DIR/IMAGE.serial.log.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MARKER = "UNDERSTACK-ESP-BOOT-OK"
# The [DEFAULT]grub_config_path Ironic needs for this ESP.
GRUB_CONFIG_PATH = "grub/grub.cfg"
GRUB_CFG = f"""\
set timeout=0
echo {MARKER}
sleep 1
halt
"""
# (code, vars) firmware pairs, in order of preference. Non-secure-boot
# builds, so the test does not depend on shim being signed by a key OVMF
# enrolls.
OVMF_CANDIDATES = [
    ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_VARS_4M.fd"),
    ("/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/OVMF/OVMF_VARS.fd"),
    ("/usr/share/edk2/ovmf/OVMF_CODE.fd", "/usr/share/edk2/ovmf/OVMF_VARS.fd"),
    (
        "/opt/homebrew/share/qemu/edk2-x86_64-code.fd",
        "/opt/homebrew/share/qemu/edk2-i386-vars.fd",
    ),
]


def find_ovmf() -> tuple[str, str] | None:
    for code, vars_ in OVMF_CANDIDATES:
        if os.path.isfile(code) and os.path.isfile(vars_):
            return code, vars_
    return None


def make_iso(esp: Path, iso: Path, workdir: Path) -> None:
    root = workdir / "iso"
    (root / "boot/grub").mkdir(parents=True)
    (root / "grub").mkdir(parents=True)
    shutil.copy(esp, root / "boot/grub/efiboot.img")
    (root / GRUB_CONFIG_PATH).write_text(GRUB_CFG)
    if xorriso := shutil.which("xorriso"):
        cmd = [xorriso, "-as", "mkisofs"]
    elif mkisofs := shutil.which("mkisofs") or shutil.which("genisoimage"):
        cmd = [mkisofs]
    else:
        raise SystemExit("xorriso, mkisofs or genisoimage is required")
    # The same options Ironic passes in ironic.common.images.
    cmd += ["-r", "-V", "VMEDIA_BOOT_ISO", "-l", "-e", "boot/grub/efiboot.img",
            "-no-emul-boot", "-o", str(iso), str(root)]  # fmt: skip
    subprocess.run(cmd, check=True, capture_output=True)


def run(args) -> int:
    qemu = shutil.which("qemu-system-x86_64")
    if not qemu:
        print("qemu-system-x86_64 is not installed", file=sys.stderr)
        return 2
    ovmf = find_ovmf()
    if not ovmf:
        print("OVMF firmware not found (apt install ovmf)", file=sys.stderr)
        return 2
    esp = args.dir / "esp.img"
    if not esp.is_file():
        print(f"{esp} not found; build the image first", file=sys.stderr)
        return 2
    serial_log = args.dir / f"{args.image}.serial.log"
    serial_log.unlink(missing_ok=True)

    kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
    accel = ["-accel", "kvm"] if kvm else ["-accel", "tcg"]
    timeout = args.timeout * (1 if kvm else 4)

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        iso = workdir / "boot.iso"
        make_iso(esp, iso, workdir)
        vars_copy = workdir / "OVMF_VARS.fd"
        shutil.copy(ovmf[1], vars_copy)
        cmd = [
            qemu,
            "-machine", "q35",
            *accel,
            "-m", "512",
            "-display", "none",
            "-monitor", "none",
            "-serial", f"file:{serial_log}",
            "-no-reboot",
            "-nic", "none",
            "-drive", f"if=pflash,format=raw,readonly=on,file={ovmf[0]}",
            "-drive", f"if=pflash,format=raw,file={vars_copy}",
            "-drive", f"file={iso},media=cdrom,readonly=on",
        ]  # fmt: skip
        print("running:", " ".join(cmd), flush=True)
        started = time.monotonic()
        vm = subprocess.Popen(cmd)
        passed = False
        try:
            while time.monotonic() - started < timeout:
                if serial_log.is_file() and MARKER in serial_log.read_text(
                    errors="replace"
                ):
                    passed = True
                    break
                if vm.poll() is not None:
                    break
                time.sleep(1)
        finally:
            if vm.poll() is None:
                vm.terminate()
            try:
                vm.wait(timeout=10)
            except subprocess.TimeoutExpired:
                vm.kill()
        # The marker can land just before QEMU exits on halt.
        if not passed and serial_log.is_file():
            passed = MARKER in serial_log.read_text(errors="replace")
        elapsed = time.monotonic() - started

    if not passed:
        print(f"FAIL {MARKER} not seen on the serial console", file=sys.stderr)
        if serial_log.is_file():
            print(f"--- last 60 lines of {serial_log} ---", file=sys.stderr)
            lines = serial_log.read_text(errors="replace").splitlines()
            print("\n".join(lines[-60:]), file=sys.stderr)
        print(
            f"{args.image}: ESP boot test failed after {elapsed:.0f}s", file=sys.stderr
        )
        return 1
    print(f"{args.image}: ESP boot test passed in {elapsed:.0f}s")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ESP QEMU/OVMF boot test")
    parser.add_argument("image", nargs="?", default="esp")
    parser.add_argument("--dir", type=Path, default=Path("out"))
    parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="seconds to wait with KVM (multiplied when falling back to TCG)",
    )
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
