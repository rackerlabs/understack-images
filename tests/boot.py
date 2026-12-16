#!/usr/bin/env python3
"""Boot an IPA through the ESP, the way Ironic boots virtual media.

    tests/boot.py IPA_IMAGE [--dir out] [--timeout SECONDS]

DIR must hold esp.img and IPA_IMAGE's .kernel and .initramfs. The test
builds the ISO Ironic builds for UEFI virtual media (ironic.common.images):
esp.img as the El Torito EFI boot image at boot/grub/efiboot.img, the kernel
and ramdisk at /vmlinuz and /initrd, and Ironic's grub config at
grub/grub.cfg. The ESP's GRUB (Ubuntu's grubnetx64) only reads that path, so
Ironic must set [DEFAULT]grub_config_path = grub/grub.cfg. Like Ironic, the
test sets the ISO's publisher id and passes it as ir_pub_id, so the agent's
config drive lookup sees there is no config drive and moves on at once.

OVMF boots the ISO as a CD-ROM, shim chains to GRUB, and GRUB loads the IPA.
The VM has an empty virtio disk and two virtio NICs: one on QEMU user
networking (the host is 10.0.2.2 from inside the guest) and one with link but
no DHCP server, like an unused port on a real host. The kernel command line
points ipa-api-url and ipa-inspection-callback-url (as Ironic does for
managed inspection) at a stub of the Ironic API in this process. The test
passes when the agent has posted an inventory listing both NICs and the VM's
disk, CPU and memory, looked up the node by both MACs, heartbeated with the
agent token from the lookup, and answered GET /v1/status on its own API
(through a QEMU host port forward).

It also checks that an operator can log in to the agent, as the deploys
configure it: sshkey and rootpwd on the kernel command line, read by
diskimage-builder's dynamic-login element. The test passes a throwaway SSH
key and password hash, then logs in over SSH with the key and requires root's
shadow entry to match the hash.

The serial console is written to DIR/IPA_IMAGE.serial.log.
"""

import argparse
import base64
import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

NODE_UUID = "00000000-0000-4000-8000-000000000001"
# Ironic gives each boot ISO a random publisher id and passes it as ir_pub_id,
# so the agent can tell its own ISO from a config drive.
PUBLISHER_ID = "00000000-0000-4000-8000-000000000002"
AGENT_TOKEN = "understack-images-boot-test-token-0123456789"
MAC = "52:54:00:12:34:56"  # on QEMU user networking, with DHCP
MAC2 = "52:54:00:12:34:57"  # link, but no DHCP server
AGENT_PORT = 9999  # IPA's default listen port
# 1.68 is the Ironic API version from which IPA turns on automatic TLS for
# its own API, as with a current Ironic.
API_VERSION = "1.68"

# Ironic's ironic/common/grub_conf.template, rendered for /vmlinuz and /initrd.
GRUB_CFG = """\
set default=0
set timeout=5
set hidden_timeout_quiet=false

menuentry "boot_partition" {{
linux /vmlinuz {kernel_params} --
initrd /initrd
}}
"""

# (code, vars) firmware pairs. Not the Secure Boot builds: the fleet runs
# with Secure Boot off.
OVMF = [
    ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_VARS_4M.fd"),
    ("/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/OVMF/OVMF_VARS.fd"),
    ("/usr/share/edk2/ovmf/OVMF_CODE.fd", "/usr/share/edk2/ovmf/OVMF_VARS.fd"),
]


class Stub:
    """What the agent told the stub Ironic API."""

    def __init__(self):
        self.inventory: dict | None = None
        self.lookup = False
        self.heartbeat: dict | None = None
        self.problems: list[str] = []


def make_handler(stub: Stub):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _reply(self, code: int, body: dict | None = None) -> None:
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            print(f"stub: GET {self.path}", flush=True)
            if url.path in ("/", ""):
                version = {"id": "v1", "version": API_VERSION, "min_version": "1.1"}
                return self._reply(
                    200, {"default_version": version, "versions": [version]}
                )
            if url.path == "/v1/lookup":
                addresses = urllib.parse.parse_qs(url.query).get("addresses", [""])[0]
                missing = {MAC, MAC2} - set(addresses.lower().split(","))
                if missing:
                    stub.problems.append(f"lookup without {missing}: {addresses}")
                    return self._reply(404, {"error_message": "node not found"})
                stub.lookup = True
                node = {"uuid": NODE_UUID, "properties": {}, "instance_info": {},
                        "driver_internal_info": {}}  # fmt: skip
                config = {"heartbeat_timeout": 300, "agent_token": AGENT_TOKEN}
                return self._reply(200, {"node": node, "config": config})
            self._reply(404, {"error_message": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                body = {}
            print(f"stub: POST {self.path}", flush=True)
            if self.path == "/v1/continue_inspection":
                stub.inventory = body.get("inventory", {})
                return self._reply(200, {"uuid": NODE_UUID})
            if self.path == f"/v1/heartbeat/{NODE_UUID}":
                if body.get("agent_token") != AGENT_TOKEN:
                    stub.problems.append("heartbeat with the wrong agent token")
                    return self._reply(409, {"error_message": "bad token"})
                stub.heartbeat = body
                return self._reply(202)
            self._reply(404, {"error_message": "not found"})

    return Handler


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_iso(
    workdir: Path, esp: Path, kernel: Path, initramfs: Path, cmdline: str
) -> Path:
    root = workdir / "iso"
    (root / "boot/grub").mkdir(parents=True)
    (root / "grub").mkdir()
    shutil.copy(esp, root / "boot/grub/efiboot.img")
    shutil.copy(kernel, root / "vmlinuz")
    shutil.copy(initramfs, root / "initrd")
    (root / "grub/grub.cfg").write_text(GRUB_CFG.format(kernel_params=cmdline))
    iso = workdir / "boot.iso"
    # The same mkisofs options Ironic uses.
    subprocess.run(
        ["xorriso", "-as", "mkisofs", "-r", "-V", "VMEDIA_BOOT_ISO", "-l",
         "-publisher", PUBLISHER_ID, "-e", "boot/grub/efiboot.img",
         "-no-emul-boot", "-o", str(iso), str(root)],
        check=True, capture_output=True,
    )  # fmt: skip
    return iso


def agent_status(callback_url: str, port: int) -> dict | None:
    """GET /v1/status from the agent through the host port forward."""
    scheme = urllib.parse.urlsplit(callback_url).scheme or "http"
    context = ssl.create_default_context()
    context.check_hostname = False  # IPA's automatic TLS is self-signed
    context.verify_mode = ssl.CERT_NONE
    try:
        url = f"{scheme}://127.0.0.1:{port}/v1/status"
        with urllib.request.urlopen(url, timeout=10, context=context) as resp:
            return json.load(resp)
    except OSError as e:
        print(f"agent status: {e}")
        return None


def login_args(workdir: Path) -> tuple[list[str], Path, str]:
    """Kernel arguments that set a throwaway SSH key and root password,
    the SSH private key, and the password hash root should end up with."""
    key = workdir / "id_ed25519"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "boot-test", "-f", str(key)],
        check=True,
    )  # fmt: skip
    pwhash = subprocess.run(
        ["openssl", "passwd", "-6", "-stdin"],
        input="boot-test", capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    pubkey = key.with_suffix(".pub").read_text().strip()
    # GRUB expands $ in a crypt hash and re-quotes arguments that contain
    # spaces as "sshkey=...", which dynamic-login misreads when that quote
    # follows rootpwd. So: base64-encode the hash, and sshkey goes first.
    rootpwd = base64.b64encode(pwhash.encode()).decode()
    return [f'sshkey="{pubkey}"', f"rootpwd={rootpwd}"], key, pwhash


def root_shadow_hash(key: Path, port: int) -> str | None:
    """Log in as root with key and return root's password hash."""
    result = subprocess.run(
        ["ssh", "-i", str(key), "-p", str(port), "-o", "BatchMode=yes",
         "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
         "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10",
         "root@127.0.0.1", "getent shadow root"],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    fields = result.stdout.split(":")
    if result.returncode != 0 or len(fields) < 2:
        print(f"ssh: {result.stderr.strip()}")
        return None
    return fields[1]


def failures_of(
    stub: Stub, status: dict | None, login: str | None, pwhash: str
) -> list[str]:
    failures = list(stub.problems)
    inventory = stub.inventory or {}
    if not stub.inventory:
        failures.append("no inspection data posted to /v1/continue_inspection")
    elif missing := {MAC, MAC2} - {
        i.get("mac_address", "").lower() for i in inventory.get("interfaces", [])
    }:
        failures.append(f"inventory does not list the NICs {sorted(missing)}")
    elif not (
        inventory.get("disks") and inventory.get("cpu") and inventory.get("memory")
    ):
        failures.append("inventory is missing disks, cpu or memory")
    if not stub.lookup:
        failures.append("no successful lookup")
    if not stub.heartbeat:
        failures.append("no heartbeat")
    elif status is None:
        failures.append("agent API did not answer GET /v1/status")
    elif login is None:
        failures.append(
            "could not log in over SSH with the sshkey from the kernel command line"
        )
    elif login != pwhash:
        failures.append(
            f"root's password hash is {login!r}, not the rootpwd from the kernel command line"
        )
    return failures


def run(args) -> int:
    kernel = args.dir / f"{args.image}.kernel"
    initramfs = args.dir / f"{args.image}.initramfs"
    esp = args.dir / "esp.img"
    ovmf = next(
        ((c, v) for c, v in OVMF if os.path.isfile(c) and os.path.isfile(v)), None
    )
    for path in (kernel, initramfs, esp):
        if not path.is_file():
            raise SystemExit(f"{path} not found")
    if (
        not ovmf
        or not shutil.which("qemu-system-x86_64")
        or not shutil.which("xorriso")
        or not shutil.which("ssh")
        or not shutil.which("openssl")
    ):
        raise SystemExit(
            "needs qemu-system-x86, ovmf, xorriso, openssh-client and openssl"
        )
    serial_log = args.dir / f"{args.image}.serial.log"

    stub = Stub()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(stub))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    api_url = f"http://10.0.2.2:{server.server_address[1]}"
    agent_port, ssh_port = free_port(), free_port()
    kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
    if not kvm:
        print("warning: /dev/kvm is not usable; falling back to slow TCG emulation")
    timeout = args.timeout * (1 if kvm else 4)

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        login_argv, key, pwhash = login_args(workdir)
        cmdline = " ".join([
            "console=ttyS0,115200n8",
            "systemd.journald.forward_to_console=yes",
            f"ipa-api-url={api_url}",
            f"ipa-inspection-callback-url={api_url}/v1/continue_inspection",
            "ipa-insecure=1",
            "ipa-debug=1",
            "ipa-disk-wait-attempts=2",  # not 10 x 3s waiting for a root disk
            f"ir_pub_id={PUBLISHER_ID}",
            *login_argv,
        ])  # fmt: skip
        iso = make_iso(workdir, esp, kernel, initramfs, cmdline)
        disk = workdir / "disk.raw"
        disk.write_bytes(b"")
        os.truncate(disk, 4 * 1024**3)
        vars_copy = workdir / "OVMF_VARS.fd"
        shutil.copy(ovmf[1], vars_copy)
        cmd = [
            "qemu-system-x86_64", "-machine", "q35",
            *(["-accel", "kvm", "-cpu", "host"] if kvm else ["-accel", "tcg", "-cpu", "max"]),
            "-smp", "2", "-m", "4096",
            "-display", "none", "-monitor", "none", "-no-reboot",
            "-serial", f"file:{serial_log}",
            "-drive", f"if=pflash,format=raw,readonly=on,file={ovmf[0]}",
            "-drive", f"if=pflash,format=raw,file={vars_copy}",
            # The ISO is the first boot device, as when Ironic sets it.
            "-drive", f"file={iso},media=cdrom,readonly=on,if=none,id=vmedia",
            "-device", "ide-cd,drive=vmedia,bus=ide.0,bootindex=0",
            "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{agent_port}-:{AGENT_PORT},hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
            # romfile= drops the NIC's iPXE ROM, so the firmware never netboots.
            "-device", f"virtio-net-pci,netdev=net0,mac={MAC},romfile=",
            # UDP to a closed local port: the NIC has link and its frames
            # drain, but nothing answers.
            "-netdev", f"socket,id=net1,udp=127.0.0.1:{free_port()},localaddr=127.0.0.1:{free_port()}",
            "-device", f"virtio-net-pci,netdev=net1,mac={MAC2},romfile=",
            "-drive", f"file={disk},format=raw,if=virtio,cache=unsafe",
        ]  # fmt: skip
        vm = subprocess.Popen(cmd)
        started = time.monotonic()
        status = shadow = None
        try:
            while time.monotonic() - started < timeout and status is None:
                if vm.poll() is not None:
                    stub.problems.append(f"QEMU exited early with {vm.returncode}")
                    break
                if stub.heartbeat:
                    status = agent_status(stub.heartbeat["callback_url"], agent_port)
                time.sleep(2)
            if status is not None:
                shadow = root_shadow_hash(key, ssh_port)
        finally:
            vm.kill()
            vm.wait()
            server.shutdown()
        elapsed = time.monotonic() - started

    failures = failures_of(stub, status, shadow, pwhash)
    if failures:
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        if serial_log.is_file():
            lines = serial_log.read_text(errors="replace").splitlines()
            print(
                f"--- last 60 lines of {serial_log} ---",
                *lines[-60:],
                sep="\n",
                file=sys.stderr,
            )
        print(f"{args.image}: boot test failed after {elapsed:.0f}s", file=sys.stderr)
        return 1
    agent = stub.heartbeat.get("agent_version")  # type: ignore[union-attr]
    print(f"{args.image}: boot test passed in {elapsed:.0f}s (agent {agent})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Boot an IPA through the ESP")
    parser.add_argument("image")
    parser.add_argument("--dir", type=Path, default=Path("out"))
    parser.add_argument(
        "--timeout", type=int, default=600,
        help="seconds to wait with KVM (4x without it)",
    )  # fmt: skip
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
