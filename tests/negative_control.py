#!/usr/bin/env python3
"""Prove the static checks can fail.

    tests/negative_control.py IMAGE [--dir out]

Repacks IMAGE's initramfs without ironic-python-agent and requires
tests/check.py to reject it.
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import check

REMOVE = ["opt/ironic-python-agent", "usr/local/bin/ironic-python-agent"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Negative control for check.py")
    parser.add_argument("image")
    parser.add_argument("--dir", type=Path, default=Path("out"))
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(dir=args.dir) as tmp:
        broken, root = Path(tmp), Path(tmp) / "rootfs"
        root.mkdir()
        check.extract_initramfs(args.dir / f"{args.image}.initramfs", root)
        for path in REMOVE:
            target = root / path
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)
        with (broken / f"{args.image}.initramfs").open("wb") as out:
            subprocess.run(
                "find . | cpio -o -H newc --quiet | gzip -1",
                shell=True, cwd=root, stdout=out, check=True,
            )  # fmt: skip
        shutil.rmtree(root)
        shutil.copy(args.dir / f"{args.image}.kernel", broken)
        failures = check.run(args.image, broken)

    if not failures:
        print("negative control failed: check.py passed an initramfs without IPA")
        return 1
    print(f"negative control passed: check.py found {len(failures)} problems")
    return 0


if __name__ == "__main__":
    sys.exit(main())
