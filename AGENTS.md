# AGENTS.md

Guidance for AI agents maintaining this repo. README.md covers how to
build, test and release; this file covers what matters when changing things.

## The contract with consumers

- Artifact file names (`ipa-debian-trixie.initramfs`, `esp.img`, ...) are
  part of the download URL that UnderStack deployments use. Renaming an
  artifact, or an image in `images.toml`, breaks them. Add new names rather
  than renaming old ones.
- This is a public repo. Ship only software we can redistribute publicly. No
  vendor tools under restrictive licences (e.g. nvidia-smi), credentials,
  internal hostnames, or site-specific config. Anything needed only for
  Rackspace sites goes in the private image repo.
- README "Verifying a release" documents the provenance checks
  (`--signer-workflow .../release.yaml`, `--source-digest`). Renaming
  `release.yaml` or moving the attest step changes the signer and breaks
  those instructions; update them together.
- Sites upload artifacts to Glance and verify them by sha512 (Glance's
  default `os_hash_algo`). Every release must keep publishing `SHA512SUMS`,
  and the manifests must keep the per-artifact `sha512`.

## Adding or changing an image

`images.toml` holds each image's artifacts with their `max_mib` size
ceilings, and for the IPA its `definition` and `require` list. A new image
also needs an entry in the matrix in `.github/workflows/build.yaml`, and a
new IPA needs adding to the `boot` job there.

When you add a diskimage-builder element or a package that matters, add a
`require` path for a file it installs, so the static check fails if the
element silently stops working. When an artifact legitimately grows past its
`max_mib`, raise the ceiling in the same change and say why in the commit.

## IPA build gotchas

- IPA follows the OpenStack series understack runs: `DIB_REPOREF_ironic_python_agent`
  and `DIB_REPOREF_requirements` in each `ipa/*.yaml` (now `stable/2026.2`),
  and `ironic-python-agent-builder` in `requirements.txt` pinned to that
  series' release. Move all three together when understack moves to a new
  series. Without the refs, the builder installs IPA from master.
- Debian non-free firmware needs `DIB_DEBIAN_COMPONENTS` to include
  `non-free-firmware` (see `ipa/debian-trixie.yaml`).
- Elements are found via `ELEMENTS_PATH`, which `scripts/build.sh` sets to
  ironic-python-agent-builder's elements plus `ipa/elements`.
- Keep `diskimage-builder` and `ironic-python-agent-builder` pinned in
  `requirements.txt`.

## ESP gotchas

- Ironic builds UEFI virtual media ISOs with `esp.img` as the El Torito boot
  image and writes `grub.cfg` to `[DEFAULT]grub_config_path` on the ISO.
  The ESP's GRUB (Ubuntu's `grubnetx64`) only reads `/grub/grub.cfg`, so
  deployments must set `grub_config_path = grub/grub.cfg`.
  `tests/boot.py` builds that ISO and boots the IPA through the ESP; if you
  change the ESP's loaders or paths, it has to keep passing.
- The fleet runs with Secure Boot off (needed for VMware), and the boot test
  runs OVMF without Secure Boot to match. shim and GRUB are signed, so
  the ESP should also work with Secure Boot on, but nothing tests that.
- The shim and GRUB binaries come from the CI runner's Ubuntu packages
  (`ubuntu-24.04`); the manifest records their versions. Changing the runner
  image changes the ESP.

## Tests must stay meaningful

- Do not loosen a check, raise a timeout or drop a `require` path just to get
  CI green. Find out why it failed. A boot test failure comes with the serial
  console in the `serial-console` CI artifact.
- `tests/negative_control.py` (IPA removed from the initramfs must fail
  `check.py`) proves the checks can fail. Keep it in CI.
- There are no unit tests; the real builds, the negative control and the
  boot test are the tests. Keep `tests/` stdlib-only.
- `build / boot` is the only required check on main, and it fails unless
  every image job succeeded. Keep it that way, and keep its name: renaming
  it leaves PRs waiting on a check that never reports.

## Releases

- A release is a member of `understack-dev` pushing a `vYYYY.MM.N` tag on
  `main` (the `release-tags` ruleset stops anyone else);
  `.github/workflows/release.yaml` checks the tag, builds, tests, attests and
  publishes. Never create releases or upload assets any other way: the
  provenance and the Glance sha512s depend on every file coming from that
  workflow.
- Release notes come from the manifests (`scripts/release_notes.py`) plus
  GitHub's generated PR list.

## Tooling

- Pin GitHub Actions by commit SHA with a `# vN` comment.
- Python: ruff for lint and format. Shell: `set -euo pipefail`, shellcheck
  clean.
