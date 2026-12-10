#!/usr/bin/env python3
"""Boot an IPA kernel and initramfs in QEMU against a stub Ironic API.

    tests/boot_ipa.py IMAGE [--dir out] [--timeout SECONDS]

The VM gets one virtio NIC on QEMU user networking (the host is 10.0.2.2
from inside the guest) and an empty virtio disk. The kernel command line
points ipa-api-url and ipa-inspection-callback-url (as Ironic does for
managed inspection) at an HTTP stub running in this process, which answers
the same calls Ironic would:

    GET  /                          API version discovery
    POST /v1/continue_inspection    inspection data (agent inspection)
    GET  /v1/lookup                 node lookup by MAC address
    POST /v1/heartbeat/<node>       heartbeat with the agent's callback URL

The test passes when the agent has posted an inventory that lists the VM's
NIC and disk, looked up the node, heartbeated with the agent token the
lookup handed out, and answered GET /v1/status on its own API (reached
through a QEMU host port forward).

The serial console is written to DIR/IMAGE.serial.log, and the stub's
request log to DIR/IMAGE.boot-test.json.
"""

import argparse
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
AGENT_TOKEN = "understack-images-boot-test-token-0123456789"
MAC = "52:54:00:12:34:56"
AGENT_PORT = 9999  # IPA's default listen port
# Ironic API version the stub advertises. 1.68 is the version from which IPA
# turns on automatic TLS for its own API, matching a current Ironic.
API_VERSION = "1.68"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.inventory: dict | None = None
        self.lookup = False
        self.heartbeat: dict | None = None
        self.problems: list[str] = []

    def record(self, method: str, path: str, note: str = "") -> None:
        with self.lock:
            self.requests.append(
                {"time": time.time(), "method": method, "path": path, "note": note}
            )
        print(f"stub: {method} {path} {note}".rstrip(), flush=True)


def make_handler(state: State):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _json(self, code: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-OpenStack-Ironic-API-Version", API_VERSION)
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {}

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path in ("/", ""):
                state.record("GET", "/")
                version = {"id": "v1", "version": API_VERSION, "min_version": "1.1"}
                return self._json(
                    200, {"default_version": version, "versions": [version]}
                )
            if url.path == "/v1/lookup":
                query = urllib.parse.parse_qs(url.query)
                addresses = query.get("addresses", [""])[0].lower().split(",")
                state.record("GET", "/v1/lookup", f"addresses={addresses}")
                if MAC not in addresses:
                    with state.lock:
                        state.problems.append(f"lookup without {MAC}: {addresses}")
                    return self._json(404, {"error_message": "node not found"})
                state.lookup = True
                return self._json(
                    200,
                    {
                        "node": {
                            "uuid": NODE_UUID,
                            "properties": {},
                            "instance_info": {},
                            "driver_internal_info": {},
                        },
                        "config": {
                            "heartbeat_timeout": 300,
                            "agent_token": AGENT_TOKEN,
                        },
                    },
                )
            state.record("GET", url.path, "unexpected")
            self._json(404, {"error_message": "not found"})

        def do_POST(self):
            url = urllib.parse.urlsplit(self.path)
            body = self._body()
            if url.path == "/v1/continue_inspection":
                inventory = body.get("inventory", {})
                state.record(
                    "POST",
                    url.path,
                    f"interfaces={len(inventory.get('interfaces', []))} "
                    f"disks={len(inventory.get('disks', []))}",
                )
                state.inventory = inventory
                return self._json(200, {"uuid": NODE_UUID})
            if url.path == f"/v1/heartbeat/{NODE_UUID}":
                state.record(
                    "POST",
                    url.path,
                    f"callback_url={body.get('callback_url')} "
                    f"agent_version={body.get('agent_version')}",
                )
                if body.get("agent_token") != AGENT_TOKEN:
                    with state.lock:
                        state.problems.append("heartbeat with the wrong agent token")
                    return self._json(409, {"error_message": "bad token"})
                state.heartbeat = body
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            state.record("POST", url.path, "unexpected")
            self._json(404, {"error_message": "not found"})

    return Handler


def qemu_accel() -> tuple[list[str], int]:
    """QEMU acceleration args, and a timeout multiplier for slow modes."""
    if os.access("/dev/kvm", os.R_OK | os.W_OK):
        return ["-accel", "kvm", "-cpu", "host"], 1
    print("warning: /dev/kvm is not usable; falling back to slow TCG emulation")
    return ["-accel", "tcg", "-cpu", "max"], 4


def agent_status(callback_url: str, forwarded_port: int) -> dict | None:
    """GET /v1/status from the agent, via the host port forward."""
    scheme = urllib.parse.urlsplit(callback_url).scheme or "http"
    url = f"{scheme}://127.0.0.1:{forwarded_port}/v1/status"
    context = ssl.create_default_context()
    # IPA serves a self-signed certificate when automatic TLS is on.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=10, context=context) as resp:
            return json.load(resp)
    except OSError as e:
        print(f"agent status {url}: {e}")
        return None


def run(args) -> int:
    qemu = shutil.which("qemu-system-x86_64")
    if not qemu:
        print("qemu-system-x86_64 is not installed", file=sys.stderr)
        return 2
    kernel = args.dir / f"{args.image}.kernel"
    initramfs = args.dir / f"{args.image}.initramfs"
    for path in (kernel, initramfs):
        if not path.is_file():
            print(f"{path} not found; build the image first", file=sys.stderr)
            return 2
    serial_log = args.dir / f"{args.image}.serial.log"
    report = args.dir / f"{args.image}.boot-test.json"

    state = State()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    api_port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    agent_fwd = free_port()

    accel, slow = qemu_accel()
    timeout = args.timeout * slow
    api_url = f"http://10.0.2.2:{api_port}"
    cmdline = " ".join(
        [
            "console=ttyS0,115200n8",
            "systemd.journald.forward_to_console=yes",
            f"ipa-api-url={api_url}",
            # What Ironic adds for managed (agent) inspection.
            f"ipa-inspection-callback-url={api_url}/v1/continue_inspection",
            "ipa-insecure=1",
            "ipa-debug=1",
            # Fail fast rather than wait 10 x 3s for a root disk.
            "ipa-disk-wait-attempts=2",
        ]
    )

    with tempfile.TemporaryDirectory() as tmp:
        disk = Path(tmp) / "disk.raw"
        with disk.open("wb") as f:
            f.truncate(4 * 1024**3)
        cmd = [
            qemu,
            "-machine", "q35",
            *accel,
            "-smp", "2",
            "-m", str(args.memory),
            "-display", "none",
            "-monitor", "none",
            "-serial", f"file:{serial_log}",
            "-no-reboot",
            "-kernel", str(kernel),
            "-initrd", str(initramfs),
            "-append", cmdline,
            "-netdev",
            f"user,id=net0,hostfwd=tcp:127.0.0.1:{agent_fwd}-:{AGENT_PORT}",
            "-device", f"virtio-net-pci,netdev=net0,mac={MAC}",
            "-drive", f"file={disk},format=raw,if=virtio,cache=unsafe",
        ]  # fmt: skip
        print("running:", " ".join(cmd), flush=True)
        vm = subprocess.Popen(cmd)
        started = time.monotonic()
        status = None
        try:
            while time.monotonic() - started < timeout:
                if vm.poll() is not None:
                    state.problems.append(f"QEMU exited early with {vm.returncode}")
                    break
                if state.heartbeat and status is None:
                    status = agent_status(state.heartbeat["callback_url"], agent_fwd)
                if state.heartbeat and status is not None:
                    break
                time.sleep(2)
        finally:
            vm.terminate()
            try:
                vm.wait(timeout=10)
            except subprocess.TimeoutExpired:
                vm.kill()
            server.shutdown()
        elapsed = time.monotonic() - started

    failures = list(state.problems)
    inventory = state.inventory or {}
    if not state.inventory:
        failures.append("no inspection data posted to /v1/continue_inspection")
    else:
        macs = [
            i.get("mac_address", "").lower() for i in inventory.get("interfaces", [])
        ]
        if MAC not in macs:
            failures.append(f"inventory interfaces {macs} do not include {MAC}")
        if not inventory.get("disks"):
            failures.append("inventory lists no disks")
        if not inventory.get("cpu") or not inventory.get("memory"):
            failures.append("inventory is missing cpu or memory")
    if not state.lookup:
        failures.append("no successful lookup")
    if not state.heartbeat:
        failures.append("no heartbeat")
    elif status is None:
        failures.append("agent API did not answer GET /v1/status")

    report.write_text(
        json.dumps(
            {
                "image": args.image,
                "passed": not failures,
                "failures": failures,
                "elapsed_seconds": round(elapsed),
                "accel": accel[1],
                "agent_version": (state.heartbeat or {}).get("agent_version"),
                "agent_status": status,
                "requests": state.requests,
            },
            indent=2,
        )
        + "\n"
    )

    if failures:
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        if serial_log.is_file():
            print(f"--- last 60 lines of {serial_log} ---", file=sys.stderr)
            lines = serial_log.read_text(errors="replace").splitlines()
            print("\n".join(lines[-60:]), file=sys.stderr)
        print(
            f"{args.image}: IPA boot test failed after {elapsed:.0f}s", file=sys.stderr
        )
        return 1
    print(
        f"{args.image}: IPA boot test passed in {elapsed:.0f}s "
        f"(agent {state.heartbeat.get('agent_version')})"  # type: ignore[union-attr]
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="IPA QEMU boot test")
    parser.add_argument("image")
    parser.add_argument("--dir", type=Path, default=Path("out"))
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="seconds to wait with KVM (multiplied when falling back to TCG)",
    )
    parser.add_argument("--memory", type=int, default=4096, help="VM memory in MiB")
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
