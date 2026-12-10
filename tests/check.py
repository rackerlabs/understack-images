#!/usr/bin/env python3
"""Static checks for one built image, plus its release manifest.

    tests/check.py IMAGE [--dir out]

Checks every artifact the image lists in images.toml:

* the file exists, is not empty and is under its max_mib size ceiling
* kernels are bzImages, .efi files are PE executables, esp.img has a FAT
  boot sector
* every ``require`` path exists in the ``require_in`` artifact: an IPA
  initramfs (unpacked with cpio) or the ESP's FAT filesystem (read with
  mtools)

Then writes DIR/IMAGE.manifest.json: the size, sha256 and sha512 (Glance's
os_hash_value) of each artifact, and for IPA images the IPA version and the git sources and packages that
diskimage-builder recorded in /etc/dib-manifests. Releases publish the
manifests so two releases can be compared.

Exits non-zero, listing every failure, if any check fails.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import images

MIB = 1024 * 1024
DECOMPRESSORS = {b"\x1f\x8b": "gzip", b"\xfd7zXZ": "xz", b"\x28\xb5\x2f\xfd": "zstd"}
MTOOLS_ENV = {"MTOOLS_SKIP_CHECK": "1", "PATH": os.environ.get("PATH", "")}


class CheckFailed(Exception):
    pass


# --- initramfs ----------------------------------------------------------


def extract_initramfs(initramfs: Path, root: Path) -> None:
    """Unpack a (compressed) cpio initramfs into root with cpio(1)."""
    with initramfs.open("rb") as f:
        magic = f.read(4)
    tool = next((t for m, t in DECOMPRESSORS.items() if magic.startswith(m)), None)
    cpio = ["cpio", "-idm", "--quiet", "-f", "dev/*"]  # device nodes need root
    if (
        "GNU"
        in subprocess.run(
            ["cpio", "--version"], capture_output=True, text=True, check=False
        ).stdout
    ):
        cpio.append("--no-absolute-filenames")
    if tool:
        unpack = subprocess.Popen([tool, "-dc", str(initramfs)], stdout=subprocess.PIPE)
        result = subprocess.run(cpio, stdin=unpack.stdout, cwd=root, check=False)
        unpack.stdout.close()  # type: ignore[union-attr]
        unpacked = unpack.wait() == 0
    else:
        with initramfs.open("rb") as f:
            result = subprocess.run(cpio, stdin=f, cwd=root, check=False)
        unpacked = True
    if not unpacked or result.returncode != 0:
        raise CheckFailed(f"{initramfs.name}: could not be unpacked with cpio")


def resolve(root: Path, path: str) -> Path | None:
    """Resolve path inside root, following symlinks (absolute ones relative
    to root, as they would be at boot); None if it does not exist."""
    parts = list(PurePosixPath(path).parts)
    current, hops = root, 0
    while parts:
        part = parts.pop(0)
        if part in ("/", "."):
            continue
        if part == "..":
            current = current.parent if current != root else root
            continue
        candidate = current / part
        if candidate.is_symlink():
            hops += 1
            if hops > 40:
                return None
            target = os.readlink(candidate)
            if target.startswith("/"):
                current = root
            parts = list(PurePosixPath(target).parts) + parts
        elif candidate.exists():
            current = candidate
        else:
            return None
    return current


def rootfs_has(root: Path, pattern: str) -> bool:
    if not any(c in pattern for c in "*?["):
        return resolve(root, pattern) is not None
    # Globs match real directories only; symlinks are followed in the final
    # path but not while globbing.
    return any(resolve(root, str(m.relative_to(root))) for m in root.glob(pattern))


def ipa_manifest(root: Path) -> dict:
    out: dict = {}
    for metadata in root.glob(
        "opt/ironic-python-agent/lib/python3*/site-packages/"
        "ironic_python_agent-*.dist-info/METADATA"
    ):
        ipa = out["ironic_python_agent"] = {}
        if m := re.search(r"^Version: (.+)$", metadata.read_text(), re.MULTILINE):
            ipa["version"] = m[1]
        pbr = metadata.with_name("pbr.json")
        if pbr.is_file():
            ipa["git_version"] = json.loads(pbr.read_text()).get("git_version")
    for path in root.glob("etc/dib-manifests/dib-manifest-git-*"):
        out["sources"] = [
            {"name": f[0], "url": f[3], "ref": f[4]}
            for f in (line.split() for line in path.read_text().splitlines())
            if len(f) >= 5
        ]
    for path in root.glob("etc/dib-manifests/dib-manifest-dpkg-*"):
        packages = json.loads(path.read_text())["packages"]
        out["packages"] = {p["package"]: p["version"] for p in packages}
    kernels = [
        p for p in out.get("packages", {}) if re.fullmatch(r"linux-image-\d.*", p)
    ]
    if kernels:
        out["kernel"] = max(kernels).removeprefix("linux-image-")
    return out


# --- FAT images (via mtools) ----------------------------------------------


def fat_has(image: Path, path: str) -> bool:
    if not shutil.which("mdir"):
        raise CheckFailed("mtools is not installed (needed to read FAT images)")
    result = subprocess.run(
        ["mdir", "-b", "-i", str(image), f"::/{path.strip('/')}"],
        check=False,
        capture_output=True,
        env=MTOOLS_ENV,
    )
    return result.returncode == 0


# --- per-file checks --------------------------------------------------------


def check_file_format(path: Path) -> str | None:
    with path.open("rb") as f:
        head = f.read(0x210)
    name = path.name
    if name.endswith(".kernel") and head[0x202:0x206] != b"HdrS":
        return f"{name}: not a Linux bzImage (no HdrS header)"
    if name.endswith(".efi") and head[:2] != b"MZ":
        return f"{name}: not a PE/EFI executable"
    if name.endswith(".img") and head[510:512] != b"\x55\xaa":
        return f"{name}: no FAT boot sector signature"
    return None


def digests(path: Path) -> dict[str, str]:
    """sha256 and sha512 in one pass. sha512 is what Glance records as
    os_hash_value (its default os_hash_algo), so uploads can be verified
    against the manifest."""
    hashes = {"sha256": hashlib.sha256(), "sha512": hashlib.sha512()}
    with path.open("rb") as f:
        while chunk := f.read(MIB):
            for h in hashes.values():
                h.update(chunk)
    return {name: h.hexdigest() for name, h in hashes.items()}


def check_required(image: dict, has) -> list[str]:
    failures = []
    for required in image.get("require", []):
        if has(required):
            print(f"ok   {image['require_in']}: {required}")
        else:
            failures.append(
                f"{image['require_in']}: required path {required} not found"
            )
    return failures


def run(name: str, out_dir: Path) -> list[str]:
    image = images.get(name)
    failures: list[str] = []
    manifest: dict = {"image": name, "kind": image["kind"], "artifacts": {}}

    for artifact, limits in image["artifacts"].items():
        path = out_dir / artifact
        if not path.is_file():
            failures.append(f"{artifact}: missing from {out_dir}")
            continue
        size = path.stat().st_size
        if size == 0:
            failures.append(f"{artifact}: empty")
            continue
        if size > limits["max_mib"] * MIB:
            failures.append(
                f"{artifact}: {size / MIB:.1f} MiB is over its "
                f"{limits['max_mib']} MiB ceiling in images.toml"
            )
        if problem := check_file_format(path):
            failures.append(problem)
        manifest["artifacts"][artifact] = {"size": size, **digests(path)}
        print(f"ok   {artifact} ({size / MIB:.1f} MiB)")

    require_in = image.get("require_in")
    target = out_dir / require_in if require_in else None
    if target and target.is_file():
        if image["kind"] == "ipa":
            with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
                root = Path(tmp)
                extract_initramfs(target, root)
                failures += check_required(image, lambda p: rootfs_has(root, p))
                manifest.update(ipa_manifest(root))
            if "ironic_python_agent" not in manifest:
                failures.append(f"{require_in}: no ironic-python-agent dist-info")
        else:
            failures += check_required(image, lambda p: fat_has(target, p))

    packages = out_dir / f"{name}.packages.txt"
    if packages.is_file():
        manifest["packages"] = dict(
            line.split(None, 1) for line in packages.read_text().splitlines() if line
        )

    if not failures:
        manifest_path = out_dir / f"{name}.manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        print(f"wrote {manifest_path}")
        if ipa := manifest.get("ironic_python_agent"):
            print(
                f"     ironic-python-agent {ipa.get('version')} ({ipa.get('git_version')})"
            )
        if kernel := manifest.get("kernel"):
            print(f"     kernel {kernel}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Static checks for one built image.")
    parser.add_argument("image")
    parser.add_argument("--dir", type=Path, default=Path("out"))
    args = parser.parse_args()
    try:
        failures = run(args.image, args.dir)
    except CheckFailed as e:
        failures = [str(e)]
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    if failures:
        print(f"{args.image}: {len(failures)} check(s) failed", file=sys.stderr)
        return 1
    print(f"{args.image}: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
