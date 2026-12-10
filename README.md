# understack-images

Boot images for [UnderStack](https://github.com/rackerlabs/understack)'s
OpenStack Ironic bare metal service, built, tested and released from here.

| Image | Artifacts | What it is |
| --- | --- | --- |
| `ipa-debian-trixie` | `.kernel`, `.initramfs` | Ironic Python Agent ramdisk, Debian 13 (includes Intel E810 ice DDP firmware) |
| `esp` | `esp.img` | FAT EFI system partition with Ubuntu's signed shim and GRUB, used by Ironic to build UEFI virtual media ISOs |

Each release also carries `SHA256SUMS`, `SHA512SUMS` and an
`<image>.manifest.json` per image. The manifest records each artifact's size,
sha256 and sha512 and, for IPA
images, the ironic-python-agent version and git commit, the kernel and every
Debian package version. Release notes are generated from the manifests, so
they show what changed since the previous release.

## Downloading

Release assets have stable names, so a release URL only differs by tag:

```text
https://github.com/rackerlabs/understack-images/releases/download/<tag>/<artifact>
```

### Ironic settings for the ESP

The ESP's GRUB reads `/grub/grub.cfg`, so Ironic must be configured with
`[DEFAULT]grub_config_path = grub/grub.cfg`. With Ironic's default
(`EFI/BOOT/grub.cfg`), virtual media boot stops at a `grub>` prompt.

## Verifying a release

Each check below links one step back towards the source: the files you
have, the build that produced them, the commit it built from, and what that
build pulled in. They need `gh` (logged in), `jq` and `sha256sum`.

**1. Download and check the files.**

```sh
TAG=v2026.12.0
gh release download "$TAG" -R rackerlabs/understack-images -D "$TAG"
cd "$TAG"
sha256sum -c SHA256SUMS
```

**2. Check each file was built by this repo's release workflow, from the
tagged commit.** The release workflow signs a build provenance attestation
(SLSA v1) for every file it publishes. The tag itself is signed by the
maintainer who cut the release (`git tag -v "$TAG"` in a clone, or the
"Verified" badge on the tag in GitHub).

```sh
COMMIT=$(gh api "repos/rackerlabs/understack-images/commits/$TAG" -q .sha)
for f in *; do
  [ -f "$f" ] || continue
  gh attestation verify "$f" \
    -R rackerlabs/understack-images \
    --signer-workflow rackerlabs/understack-images/.github/workflows/release.yaml \
    --source-ref "refs/tags/$TAG" \
    --source-digest "$COMMIT" \
    --deny-self-hosted-runners
done
```

This proves the file's digest was produced by `release.yaml` on a
GitHub-hosted runner, running for tag `$TAG` and building commit `$COMMIT`
of this repo. Anything else,
including a file rebuilt or altered after the release, fails. Add `--format
json` to see the full provenance (workflow run, ref, runner).

**3. Check what the build pulled in.** The build fetches some inputs at build
time, and the attested manifest records exactly which ones it got:

```sh
jq '.ironic_python_agent, .sources, .kernel' ipa-debian-trixie.manifest.json
jq '.packages' esp.manifest.json   # shim-signed and grub-efi-amd64-signed
```

To confirm the IPA commit came from the branch the definition asks for
(`DIB_REPOREF_ironic_python_agent` in `ipa/debian-trixie.yaml`):

```sh
REF=$(jq -r '.sources[] | select(.name == "ironic-python-agent") | .ref' ipa-debian-trixie.manifest.json)
git clone -q --bare https://opendev.org/openstack/ironic-python-agent ipa.git
git -C ipa.git branch --contains "$REF"   # expect stable/2026.2
```

**4. Check what is in Glance.** Glance hashes uploads with sha512 by default
(`os_hash_algo`), so a Glance image's `os_hash_value` must match the
release's `SHA512SUMS`:

```sh
openstack image show <image> -f value -c os_hash_algo -c os_hash_value
grep ' ipa-debian-trixie.initramfs$' SHA512SUMS
```

The same lookup tells you which release a Glance image came from.

## Layout

```text
images.toml           every image: kind, artifacts, size ceilings, required files
ipa/                  IPA ramdisks
  debian-trixie.yaml  diskimage-builder definition
  elements/           our diskimage-builder elements
scripts/
  build.sh            build one image: scripts/build.sh IMAGE [OUTDIR]
  images.py           reads images.toml (used by CI, make and the tests)
  next-version.sh     next vYYYY.MM.N release tag
  release_notes.py    release notes from manifests
tests/
  check.py            static checks, writes the manifest
  boot_ipa.py         IPA boot test against a stub Ironic API
  boot_esp.py         ESP boot test through an Ironic-style ISO
  negative-control.sh checks that check.py rejects an initramfs without IPA
.github/workflows/
  ci.yaml             pull requests and main: build + test everything
  build.yaml          the shared build/test jobs
  release.yaml        cut a release (manual)
```

## Building

IPA images are built with diskimage-builder and ironic-python-agent-builder
(versions pinned in `requirements.txt`), on a Debian or Ubuntu host with
passwordless sudo:

```sh
sudo apt install debootstrap qemu-utils squashfs-tools kpartx
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
make build/ipa-debian-trixie          # writes out/ipa-debian-trixie.{kernel,initramfs}
```

The ESP copies signed binaries from Ubuntu packages, so it builds on Ubuntu:

```sh
sudo apt install grub-efi-amd64-signed shim-signed mtools dosfstools
make build/esp
```

## Testing

```sh
make test/ipa-debian-trixie   # check + boot test
make check/esp                # static checks only
```

Every pull request runs all of these for every image. A release is only
published after they pass.

**Static checks** (`tests/check.py`; needs `cpio`, plus `mtools` for the ESP):

- every artifact exists, is not empty and is under its `max_mib` ceiling
- kernels are bzImages, `.efi` files are PE executables, `esp.img` has a FAT
  boot sector
- every `require` path in `images.toml` exists in the IPA initramfs
  (unpacked with `cpio`) or the ESP (read with `mtools`), following symlinks. For IPA this includes the `ironic-python-agent`
  binary, its systemd unit and the unit being enabled, plus a file from each
  of our elements
- IPA images contain the ironic-python-agent dist-info (its version goes into
  the manifest)

CI also runs a **negative control** (`tests/negative-control.sh`): it
repacks the built initramfs without ironic-python-agent and fails if the
static checks pass on the result.

**IPA boot test** (`tests/boot_ipa.py`, needs `qemu-system-x86`): boots the
kernel and initramfs in QEMU (KVM when `/dev/kvm` is usable, otherwise slow
TCG) with one virtio NIC and one virtio disk, and `ipa-api-url` pointing at
an in-process stub of the Ironic API. It passes when the agent:

1. posts inspection data listing the VM's NIC, disk, CPU and memory,
2. looks up its node by MAC address,
3. heartbeats with the agent token from the lookup, and
4. answers `GET /v1/status` on its own API.

**ESP boot test** (`tests/boot_esp.py`, needs `qemu-system-x86`, `ovmf` and
`xorriso`): builds an ISO the way Ironic does for UEFI virtual media
(`esp.img` as the El Torito EFI image, a `grub.cfg` at `grub/grub.cfg`),
boots it with OVMF and passes when GRUB prints a marker from that config.

Both boot tests write the serial console to `out/<image>.serial.log`. CI
uploads it, and the IPA stub's request log, as the `logs-<image>` artifact.

## Releasing

Releases are tagged `vYYYY.MM.N`: year and month (UTC), then a counter that
starts at 0 each month (`v2026.12.0`, `v2026.12.1`, `v2027.01.0`).

To release, push a signed tag on a commit on `main` that CI passed on:

```sh
git fetch origin --tags
TAG=$(scripts/next-version.sh)              # or pick the version yourself
git tag -s "$TAG" -m "$TAG" origin/main
git push origin "$TAG"
```

The tag must be signed with a GPG or SSH key added to your GitHub account,
so GitHub shows it as verified. The release workflow then:

1. checks the tag: `vYYYY.MM.N`, annotated and signed, verified by GitHub,
   and on `main`
2. builds and tests every image, as CI does
3. writes `SHA256SUMS` and `SHA512SUMS` and signs a build provenance
   attestation for every file
4. publishes the GitHub release with the artifacts, checksums, manifests and
   release notes attached

If the workflow fails, the tag stays but no release is published. Re-run the
failed jobs if the failure was transient. Otherwise fix the problem on
`main` and tag the next number; release notes always compare against the
last *published* release, so a skipped number does no harm. Pushes to
`main` publish nothing.

Images released before this repo existed are `understack-images-<timestamp>`
releases of [rackerlabs/understack](https://github.com/rackerlabs/understack/releases).
