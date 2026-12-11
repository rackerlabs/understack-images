#!/usr/bin/env python3
"""Write release notes from image manifests.

    scripts/release_notes.py CURRENT_DIR [--previous DIR] [--previous-tag TAG]

CURRENT_DIR holds the *.manifest.json files tests/check.py wrote for this
release. --previous is a directory holding the previous release's manifests;
when given, the notes list what changed per image: source commits (e.g.
ironic-python-agent), the kernel, every ESP bootloader package change, how
many IPA Debian and Python packages changed. Full package lists are in the
manifests.
"""

import argparse
import json
from pathlib import Path


def load(directory: Path | None) -> dict[str, dict]:
    if not directory or not directory.is_dir():
        return {}
    return {
        m["image"]: m
        for m in (
            json.loads(p.read_text()) for p in sorted(directory.glob("*.manifest.json"))
        )
    }


def source_change(source: dict, old: str | None) -> str:
    """All sources are opendev.org repos, which have compare and commit pages."""
    url, new = source["url"].removesuffix(".git"), source["ref"]
    if old:
        return f"[{old[:12]} → {new[:12]}]({url}/compare/{old}...{new})"
    return f"[{new[:12]}]({url}/commit/{new})"


def image_changes(cur: dict, prev: dict) -> list[str]:
    lines: list[str] = []
    prev_sources = {s["name"]: s["ref"] for s in prev.get("sources", [])}
    for source in cur.get("sources", []):
        old = prev_sources.get(source["name"])
        if old != source["ref"]:
            lines.append(f"- {source['name']}: {source_change(source, old)}")
    if cur.get("kernel") != prev.get("kernel"):
        lines.append(f"- kernel: {prev.get('kernel', '-')} → {cur.get('kernel', '-')}")
    for field, label in (("packages", "Debian"), ("python_packages", "Python")):
        now, before = cur.get(field, {}), prev.get(field, {})
        changed = sorted(
            p for p in now.keys() | before.keys() if now.get(p) != before.get(p)
        )
        if cur.get("kind") == "esp":
            # The ESP is just shim and GRUB: name every bootloader change.
            lines += [
                f"- {p}: {before.get(p, '-')} → {now.get(p, '-')}" for p in changed
            ]
        elif changed:
            lines.append(
                f"- {len(changed)} {label} packages changed (see the manifest)"
            )
    return lines


def render(
    current: dict[str, dict], previous: dict[str, dict], previous_tag: str | None
) -> str:
    out = ["## Images", "", "| Image | Artifacts | ironic-python-agent | Kernel |",
           "| --- | --- | --- | --- |"]  # fmt: skip
    for name, m in current.items():
        ipa = m.get("ironic_python_agent", {})
        ipa_text = f"{ipa['version']} ({ipa.get('git_version', '?')})" if ipa else "-"
        artifacts = "<br>".join(f"`{a}`" for a in m.get("artifacts", {}))
        out.append(f"| {name} | {artifacts} | {ipa_text} | {m.get('kernel', '-')} |")

    if previous:
        out += ["", f"## Changes since {previous_tag or 'the previous release'}", ""]
        for name, m in current.items():
            if name not in previous:
                out += [f"### {name}", "", "- new image", ""]
                continue
            changes = image_changes(m, previous[name])
            if changes:
                out += [f"### {name}", "", *changes, ""]
        for name in previous.keys() - current.keys():
            out += [f"### {name}", "", "- removed from this release", ""]

    out += ["", "## Verifying", "",
            "Every file has a signed build provenance attestation. `SHA512SUMS` matches",
            "the `os_hash_value` Glance records on upload. See \"Verifying a release\" in",
            "the [README](https://github.com/rackerlabs/understack-images#verifying-a-release).",
            ""]  # fmt: skip
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Write release notes from image manifests"
    )
    parser.add_argument("current", type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--previous-tag")
    args = parser.parse_args()
    current = load(args.current)
    if not current:
        raise SystemExit(f"no *.manifest.json files in {args.current}")
    print(render(current, load(args.previous), args.previous_tag))


if __name__ == "__main__":
    main()
