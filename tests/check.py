#!/usr/bin/env python3
"""Static checks for one built image, and its release manifest.

    tests/check.py IMAGE [--dir out]

Checks that every artifact images.toml lists for IMAGE is under its max_mib
size ceiling and, for an IPA, that every ``require`` path exists in the
initramfs (unpacked with cpio).

Then writes DIR/IMAGE.manifest.json: the size, sha256 and sha512 (Glance's
os_hash_value) of each artifact, plus what went into the build. For an IPA
that is the ironic-python-agent version and commit, the git sources and
Debian packages diskimage-builder recorded in /etc/dib-manifests, the
kernel, and the Python packages in IPA's environment; for the ESP, the
versions of the Ubuntu packages its loaders come from. The check fails if
any of those records is missing.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import images

MIB = 1024 * 1024
DECOMPRESSORS = {b"\x1f\x8b": "gzip", b"\xfd7zXZ": "xz", b"\x28\xb5\x2f\xfd": "zstd"}
SITE_PACKAGES = "opt/ironic-python-agent/lib/python3*/site-packages"
IPA_SOURCES = ("ironic-python-agent", "requirements")
ESP_PACKAGES = ("shim-signed", "grub-efi-amd64-signed")


class CheckFailed(Exception):
    pass


def extract_initramfs(initramfs: Path, root: Path) -> None:
    """Unpack a (compressed) cpio initramfs into root."""
    with initramfs.open("rb") as f:
        magic = f.read(6)
    tool = next((t for m, t in DECOMPRESSORS.items() if magic.startswith(m)), None)
    cat = [tool, "-dc", str(initramfs)] if tool else ["cat", str(initramfs)]
    cpio = ["cpio", "-idm", "--quiet", "-f", "dev/*"]  # device nodes need root
    version = subprocess.run(
        ["cpio", "--version"], capture_output=True, text=True, check=False
    )
    if "GNU" in version.stdout:
        cpio.append("--no-absolute-filenames")
    try:
        unpack = subprocess.Popen(cat, stdout=subprocess.PIPE)
    except FileNotFoundError:
        raise CheckFailed(f"{initramfs.name}: {cat[0]} is not installed") from None
    result = subprocess.run(cpio, stdin=unpack.stdout, cwd=root, check=False)
    unpack.stdout.close()  # type: ignore[union-attr]
    if unpack.wait() != 0 or result.returncode != 0:
        raise CheckFailed(f"{initramfs.name}: could not be unpacked")


def resolve(root: Path, path: str) -> Path | None:
    """Resolve path inside root, following symlinks (absolute ones relative
    to root, as at boot); None if it does not exist."""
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
    # Globs follow symlinks only in the final match, not while globbing.
    return any(resolve(root, str(m.relative_to(root))) for m in root.glob(pattern))


def ipa_manifest(root: Path) -> dict:
    out: dict = {"python_packages": {}}
    for metadata in root.glob(f"{SITE_PACKAGES}/*.dist-info/METADATA"):
        text = metadata.read_text()
        fields = dict(re.findall(r"^(Name|Version): (.+)$", text, re.MULTILINE))
        if "Name" in fields and "Version" in fields:
            out["python_packages"][fields["Name"]] = fields["Version"]
    if version := out["python_packages"].get("ironic-python-agent"):
        ipa = out["ironic_python_agent"] = {"version": version}
        for pbr in root.glob(f"{SITE_PACKAGES}/ironic_python_agent-*/pbr.json"):
            ipa["git_version"] = json.loads(pbr.read_text()).get("git_version")
    for path in root.glob("etc/dib-manifests/dib-manifest-git-*"):
        out["sources"] = [
            {"name": f[0], "url": f[3], "ref": f[4]}
            for f in (line.split() for line in path.read_text().splitlines())
            if len(f) >= 5
        ]
    for path in root.glob("etc/dib-manifests/dib-manifest-dpkg-*"):
        packages = json.loads(path.read_text())["packages"]
        out.setdefault("packages", {}).update(
            {p["package"]: p["version"] for p in packages}
        )
    kernels = [p for p in out.get("packages", {}) if re.match(r"linux-image-\d", p)]
    if kernels:
        # Natural order, so 6.12.10 sorts after 6.12.9.
        newest = max(kernels, key=lambda p: [int(n) for n in re.findall(r"\d+", p)])
        out["kernel"] = newest.removeprefix("linux-image-")
    return out


def missing_provenance(kind: str, manifest: dict) -> list[str]:
    """The manifest ties a release to its inputs; every record must be there."""
    if kind == "esp":
        packages = manifest.get("packages", {})
        return [f"{p} version" for p in ESP_PACKAGES if not packages.get(p)]
    missing = []
    ipa = manifest.get("ironic_python_agent", {})
    if not ipa.get("version") or not ipa.get("git_version"):
        missing.append("ironic-python-agent version and git_version")
    refs = {s["name"]: s["ref"] for s in manifest.get("sources", [])}
    for source in IPA_SOURCES:
        if not re.fullmatch(r"[0-9a-f]{40}", refs.get(source, "")):
            missing.append(f"{source} source commit")
    for field, label in [
        ("packages", "Debian package list"),
        ("python_packages", "Python package list"),
        ("kernel", "kernel version"),
    ]:
        if not manifest.get(field):
            missing.append(label)
    return missing


def digests(path: Path) -> dict[str, str]:
    """sha256, and sha512: what Glance records as os_hash_value."""
    hashes = {"sha256": hashlib.sha256(), "sha512": hashlib.sha512()}
    with path.open("rb") as f:
        while chunk := f.read(MIB):
            for h in hashes.values():
                h.update(chunk)
    return {name: h.hexdigest() for name, h in hashes.items()}


def run(name: str, out_dir: Path) -> list[str]:
    image = images.get(name)
    failures: list[str] = []
    manifest: dict = {"image": name, "kind": image["kind"], "artifacts": {}}

    for artifact, limits in image["artifacts"].items():
        path = out_dir / artifact
        if not path.is_file():
            failures.append(f"{artifact} is missing from {out_dir}")
            continue
        size = path.stat().st_size
        if size > limits["max_mib"] * MIB:
            failures.append(
                f"{artifact} is {size / MIB:.1f} MiB, over its "
                f"{limits['max_mib']} MiB ceiling in images.toml"
            )
        manifest["artifacts"][artifact] = {"size": size, **digests(path)}
        print(f"ok   {artifact} ({size / MIB:.1f} MiB)")

    initramfs = out_dir / f"{name}.initramfs"
    if image["kind"] == "ipa" and initramfs.is_file():
        with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
            root = Path(tmp)
            extract_initramfs(initramfs, root)
            for required in image.get("require", []):
                if rootfs_has(root, required):
                    print(f"ok   {required}")
                else:
                    failures.append(f"{required} is not in {initramfs.name}")
            manifest.update(ipa_manifest(root))

    # scripts/build.sh records the Ubuntu packages the ESP's loaders come from.
    packages = out_dir / f"{name}.packages.txt"
    if packages.is_file():
        lines = packages.read_text().splitlines()
        manifest["packages"] = dict(line.split(None, 1) for line in lines if line)

    for missing in missing_provenance(image["kind"], manifest):
        failures.append(f"the manifest is missing the {missing}")
    if not failures:
        manifest_path = out_dir / f"{name}.manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        print(f"wrote {manifest_path}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Static checks for one built image")
    parser.add_argument("image")
    parser.add_argument("--dir", type=Path, default=Path("out"))
    args = parser.parse_args()
    try:
        failures = run(args.image, args.dir)
    except CheckFailed as e:
        failures = [str(e)]
    for failure in failures:
        print(f"FAIL {args.image}: {failure}", file=sys.stderr)
    if failures:
        return 1
    print(f"{args.image}: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
