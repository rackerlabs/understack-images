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
Debian package and IPA Python package version. Release notes are generated from the manifests, so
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

### Logging in to the agent

The IPA includes diskimage-builder's `dynamic-login` element: `sshkey` and
`rootpwd` on the kernel command line set root's SSH key and password. For
virtual media, put them in `[redfish]kernel_append_params` like this:

```ini
kernel_append_params = ... sshkey="ssh-ed25519 AAAA... you@example" rootpwd=<base64 hash>
```

with the hash from `openssl passwd -6 -stdin | base64 -w0`. Both the base64
and the order matter, because GRUB, which boots the IPA from virtual media,
changes the command line. It expands every `$` in a plain crypt hash, and it
re-quotes arguments that contain spaces as `"sshkey=..."`, which
`dynamic-login` misreads if that quote comes after `rootpwd`. The boot test
logs in this way.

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

## Building

`images.toml` lists the images with their size ceilings and the files the IPA
must contain; `ipa/` holds the diskimage-builder definition and our elements.
`scripts/build.sh IMAGE [OUTDIR]` builds one image into `out/` by default.

The IPA is built with diskimage-builder and ironic-python-agent-builder
(versions pinned in `requirements.txt`), on a Debian or Ubuntu host with
passwordless sudo:

```sh
sudo apt install debootstrap qemu-utils squashfs-tools kpartx cpio
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
scripts/build.sh ipa-debian-trixie    # out/ipa-debian-trixie.{kernel,initramfs}
```

The ESP copies signed binaries from Ubuntu packages, so it builds on Ubuntu:

```sh
sudo apt install grub-efi-amd64-signed shim-signed mtools dosfstools
scripts/build.sh esp                  # out/esp.img
```

## Testing

```sh
tests/check.py ipa-debian-trixie            # static checks, writes the manifest
tests/check.py esp
tests/negative_control.py ipa-debian-trixie # a broken initramfs must fail check.py
tests/boot.py ipa-debian-trixie             # boot the IPA through the ESP
```

CI runs all of them on every pull request, and a release only publishes after
they pass.

**Static checks** (`tests/check.py`, needs `cpio`):

- every artifact is under its `max_mib` ceiling in `images.toml`
- every `require` path exists in the IPA initramfs, following symlinks: the
  `ironic-python-agent` binary, its systemd unit and the unit being enabled,
  plus files from our elements
- the manifest carries every provenance record: for the IPA, the
  ironic-python-agent version and commit, the ironic-python-agent and
  requirements source commits, the Debian and Python package lists and the
  kernel; for the ESP, the shim-signed and grub-efi-amd64-signed versions

**Negative control** (`tests/negative_control.py`): repacks the initramfs
without ironic-python-agent and fails if the static checks pass on it.

**Boot test** (`tests/boot.py`, needs `qemu-system-x86`, `ovmf`, `xorriso`,
`ssh`, `openssl`, and `esp.img` next to the IPA files): builds the ISO Ironic builds for UEFI
virtual media (`esp.img` as the El Torito EFI image, the IPA kernel and
initramfs, Ironic's grub config at `grub/grub.cfg`) and boots it with OVMF,
using KVM when `/dev/kvm` is usable. shim chains to GRUB, GRUB loads the IPA,
and the agent talks to an in-process stub of the Ironic API. The VM has two
NICs, one with DHCP and one with link but no DHCP server. It passes when the
agent:

1. posts inspection data listing both NICs and the VM's disk, CPU and memory,
2. looks up its node by both MAC addresses,
3. heartbeats with the agent token from the lookup,
4. answers `GET /v1/status` on its own API, and
5. lets root log in over SSH with a throwaway `sshkey` from the kernel command
   line, with root's password set from the `rootpwd` next to it.

The serial console is written to `out/<image>.serial.log`; CI uploads it as
the `serial-console` artifact.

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
