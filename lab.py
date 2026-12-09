#!/usr/bin/env python3
"""Build and operate the two-node RHEL 9 lab in VirtualBox."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

from scripts.installer import validate_dvd, write_kickstart_iso
from scripts.virtualbox import LabError, Node, VirtualBox


SERVER = Node("rhcsa-rhel9-server", "192.168.77.10", 22710, "server")
CLIENT = Node("rhcsa-rhel9-client", "192.168.77.11", 22711, "client")
NODES = (SERVER, CLIENT)
SCENARIOS = ("selinux", "systemd", "lvm")
BASELINE = "rhcsa-baseline"
STATE_DIR = Path(__file__).resolve().parent / ".lab"


@contextmanager
def exclusive_run():
    lock = STATE_DIR / "run.lock"
    try:
        with lock.open("x", encoding="ascii") as owner:
            owner.write(f"{os.getpid()}\n")
    except FileExistsError as error:
        raise LabError(f"Another lab command may be running. Check the PID in {lock}.") from error
    try:
        yield
    finally:
        lock.unlink()


class Lab:
    def __init__(self):
        self.vbox = VirtualBox(STATE_DIR)
        self.key = STATE_DIR / "id_ed25519"
        self.public_key = self.key.with_suffix(".pub")

    def ensure_key(self):
        if self.key.is_file() and self.public_key.is_file():
            return
        if self.key.exists() or self.public_key.exists():
            raise LabError(f"The SSH key pair in {STATE_DIR} is incomplete. Restore its missing file.")
        if any(self.vbox.state(node) is not None for node in NODES):
            raise LabError(f"Restore the SSH key pair for the existing lab in {STATE_DIR}.")
        if not shutil.which("ssh-keygen"):
            raise LabError("OpenSSH ssh-keygen must be on PATH.")
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rhcsa-lab", "-f", str(self.key)],
            check=True,
        )

    def ssh(self, node, *command, capture=False, check=True):
        if not self.key.is_file():
            raise LabError(f"Lab SSH identity missing at {self.key}. Run `up` or restore the key.")
        if not shutil.which("ssh"):
            raise LabError("The OpenSSH client must be on PATH.")
        invocation = [
            "ssh", "-F", "none", "-i", str(self.key), "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new", "-o", f"HostKeyAlias={node.name}",
            "-o", f'UserKnownHostsFile="{(STATE_DIR / "known_hosts").as_posix()}"',
            "-p", str(node.ssh_port), "root@127.0.0.1",
        ]
        if command:
            invocation.append(shlex.join(command))
        result = subprocess.run(invocation, capture_output=capture, text=True)
        if check and result.returncode:
            details = f" {result.stderr.strip()}" if capture and result.stderr.strip() else ""
            raise LabError(f"{node.name} returned exit code {result.returncode}.{details}")
        return result

    def wait_ssh(self, node):
        print(f"Waiting for {node.name} over SSH", flush=True)
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            result = self.ssh(node, "true", capture=True, check=False)
            if result.returncode == 0:
                return
            if "Host key verification failed" in result.stderr or "Permission denied" in result.stderr:
                raise LabError(f"SSH authentication failed for {node.name}. {result.stderr.strip()}")
            time.sleep(3)
        raise LabError(f"Timed out waiting for {node.name}. {result.stderr.strip()}")

    def guest(self, node, *command):
        return self.ssh(node, "/usr/local/sbin/rhcsa-lab", *command)

    def up(self, rhel_iso, install_timeout):
        missing = [node for node in NODES if not self.vbox.is_installed(node)]
        if missing and rhel_iso is None:
            raise LabError("Pass --iso with the path to the RHEL 9 x86_64 Binary DVD ISO.")
        if not shutil.which("ssh"):
            raise LabError("The OpenSSH client must be on PATH.")
        if missing:
            rhel_iso = rhel_iso.expanduser().resolve()
            validate_dvd(rhel_iso)
        self.ensure_key()
        if missing:
            public_key = self.public_key.read_text(encoding="ascii")
            for node in missing:
                media = STATE_DIR / f"{node.role}-OEMDRV.iso"
                write_kickstart_iso(media, node, public_key)
                self.vbox.install(node, rhel_iso, media, install_timeout)

        self.start()
        for node in NODES:
            marker = "/var/lib/rhcsa-lab/provisioned"
            status = self.ssh(node, "test", "-f", marker, capture=True, check=False).returncode
            if status == 1:
                self.guest(node, "provision")
                self.ssh(node, "touch", marker)
            elif status != 0:
                raise LabError(f"Unable to check provisioning on {node.name}.")

        self.verify()
        pending = [node for node in NODES if not self.vbox.has_snapshot(node, BASELINE)]
        if pending:
            self.stop()
            for node in pending:
                self.vbox.take_snapshot(node, BASELINE)
                print(f"Saved {BASELINE} on {node.name}", flush=True)
            self.start()
            self.verify()

    def start(self):
        for node in NODES:
            if not self.vbox.is_installed(node):
                raise LabError(f"Run `up` to install {node.name} first.")
            self.vbox.start(node)
        for node in NODES:
            self.wait_ssh(node)

    def stop(self):
        for node in reversed(NODES):
            state = self.vbox.state(node)
            if state == "running" and self.key.is_file():
                result = self.ssh(node, "systemctl", "--no-block", "poweroff", capture=True, check=False)
                if result.returncode == 0:
                    self.vbox.wait_poweroff(node)
                    continue
            if state is not None:
                self.vbox.shutdown(node)

    def verify(self):
        for node in NODES:
            self.guest(node, "verify")

    def require_baseline(self):
        for node in NODES:
            if not self.vbox.has_snapshot(node, BASELINE):
                raise LabError(f"{node.name} has no {BASELINE} snapshot. Run `up` to create it.")

    def reset(self):
        self.require_baseline()
        self.stop()
        for node in NODES:
            self.vbox.restore_snapshot(node, BASELINE)
        self.start()
        self.verify()

    def verify_fault(self, scenario):
        self.guest(SERVER, "check", scenario)
        if scenario == "lvm":
            return
        probe = self.ssh(
            CLIENT, "curl", "--silent", "--show-error", "--noproxy", "*", "--connect-timeout", "5",
            "--max-time", "10", "--output", "/dev/null", "--write-out", "%{http_code}",
            f"http://{SERVER.ip}/index.html", capture=True, check=False,
        )
        expected = (0, "403") if scenario == "selinux" else (7, "000")
        if (probe.returncode, probe.stdout.strip()) != expected:
            raise LabError(f"Unexpected client response during {scenario}. {probe.stdout} {probe.stderr.strip()}")
        print(f"Client confirmed {'HTTP 403' if scenario == 'selinux' else 'Apache is unreachable'}", flush=True)

    def exercise(self, scenarios, recovery):
        if recovery == "snapshot":
            self.require_baseline()
        self.verify()
        for scenario in scenarios:
            print(f"Running {scenario} with {recovery} recovery", flush=True)
            try:
                self.guest(SERVER, "break", scenario)
                self.verify_fault(scenario)
            finally:
                if recovery == "snapshot":
                    self.reset()
                else:
                    self.guest(SERVER, "repair", scenario)
                    self.verify()


def positive_seconds(value):
    seconds = int(value)
    if seconds < 1:
        raise argparse.ArgumentTypeError("expected a positive number of seconds")
    return seconds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="install, provision, verify and snapshot the lab")
    up.add_argument("--iso", type=Path, help="path to the RHEL 9 x86_64 Binary DVD ISO")
    up.add_argument("--install-timeout", type=positive_seconds, default=3600, help="seconds to wait per VM (default 3600)")
    commands.add_parser("status", help="show VirtualBox state for both guests")
    commands.add_parser("stop", help="shut down both guests")
    commands.add_parser("verify", help="check Apache, SELinux, firewalld and LVM")
    commands.add_parser("reset", help="restore both baseline snapshots and discard later guest changes")
    login = commands.add_parser("ssh", help="open a console over the local management port")
    login.add_argument("node", choices=[node.role for node in NODES])
    exercise = commands.add_parser("exercise", help="inject a fault, confirm it and recover automatically")
    exercise.add_argument("scenario", choices=(*SCENARIOS, "all"))
    exercise.add_argument("--recovery", choices=("repair", "snapshot"), default="repair")
    for action in ("check", "break", "repair"):
        command = commands.add_parser(action, help=f"{action.capitalize()} one scenario on the server")
        command.add_argument("scenario", choices=SCENARIOS)
    args = parser.parse_args()

    try:
        lab = Lab()
        if args.command == "status":
            for node in NODES:
                print(node.name, lab.vbox.state(node) or "not created")
        elif args.command == "ssh":
            return lab.ssh(next(node for node in NODES if node.role == args.node), check=False).returncode
        elif args.command == "verify":
            lab.verify()
        elif args.command == "check":
            lab.guest(SERVER, "check", args.scenario)
        else:
            STATE_DIR.mkdir(mode=0o700, exist_ok=True)
            with exclusive_run():
                if args.command == "up":
                    lab.up(args.iso, args.install_timeout)
                elif args.command == "stop":
                    lab.stop()
                elif args.command == "reset":
                    lab.reset()
                elif args.command == "exercise":
                    scenarios = SCENARIOS if args.scenario == "all" else (args.scenario,)
                    lab.exercise(scenarios, args.recovery)
                else:
                    lab.guest(SERVER, args.command, args.scenario)
    except (LabError, OSError, subprocess.SubprocessError) as error:
        print(f"Lab error. {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Run `status` to see which VMs are still running.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
