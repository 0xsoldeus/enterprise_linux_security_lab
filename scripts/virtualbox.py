"""VirtualBox lifecycle for the lab's two x86-64 guests."""

from dataclasses import dataclass
from pathlib import Path
import os
import re
import shutil
import subprocess
import time


class LabError(RuntimeError):
    """An operation could not complete on the lab host."""


@dataclass(frozen=True)
class Node:
    name: str
    ip: str
    ssh_port: int
    role: str

    @property
    def nat_mac(self) -> str:
        return {"server": "080027771010", "client": "080027771011"}[self.role]

    @property
    def lab_mac(self) -> str:
        return {"server": "080027770010", "client": "080027770011"}[self.role]


def machine_fields(output: str) -> dict[str, str]:
    fields = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            if value.startswith('"') and value.endswith('"'):
                value = re.sub(r'\\(["\\])', r'\1', value[1:-1])
            fields[key.strip('"')] = value
    return fields


class VirtualBox:
    _PHASE_KEY = "RhcsaLab/InstallPhase"
    _INSTALL_DVD = ("IDE", 1, 0)
    _KICKSTART_DVD = ("IDE", 1, 1)

    def __init__(self, state_dir: Path):
        candidates = [
            Path("/Applications/VirtualBox.app/Contents/MacOS/VBoxManage"),
        ]
        if os.name == "nt":
            program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            candidates.append(program_files / "Oracle" / "VirtualBox" / "VBoxManage.exe")
        self.executable = shutil.which("VBoxManage") or next(
            (str(candidate) for candidate in candidates if candidate.is_file()), None
        )
        if self.executable is None:
            raise LabError("VirtualBox 7 or later is required. VBoxManage was not found.")
        version = self._run("--version").stdout.strip()
        match = re.match(r"(\d+)\.", version)
        if not match or int(match[1]) < 7:
            raise LabError(f"VirtualBox 7 or later is required. Found {version!r}.")
        self.vm_dir = (state_dir / "vms").resolve()

    def _run(self, *args, timeout=60, check=True):
        try:
            result = subprocess.run(
                [self.executable, *map(str, args)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise LabError(f"VBoxManage {args[0]} timed out after {timeout}s.") from exc
        except OSError as exc:
            raise LabError(f"Could not execute VBoxManage. {exc}") from exc
        if check and result.returncode:
            self._error(args[0], result)
        return result

    @staticmethod
    def _error(operation, result):
        detail = result.stderr.strip() or result.stdout.strip()
        raise LabError(f"VBoxManage {operation} exited with code {result.returncode}. {detail}")

    def _info(self, node: Node) -> dict[str, str] | None:
        result = self._run("showvminfo", node.name, "--machinereadable", check=False)
        if result.returncode:
            if "VBOX_E_OBJECT_NOT_FOUND" in result.stderr:
                return None
            self._error("showvminfo", result)
        fields = machine_fields(result.stdout)
        expected = self.vm_dir / node.name / (node.name + ".vbox")
        if not fields.get("CfgFile") or Path(fields["CfgFile"]).resolve() != expected:
            raise LabError(f"A VM named {node.name} already exists outside this lab's VM directory.")
        if "VMState" not in fields:
            raise LabError(f"VirtualBox did not report a state for {node.name}.")
        return fields

    def state(self, node: Node) -> str | None:
        fields = self._info(node)
        return fields["VMState"] if fields else None

    def _phase(self, node: Node) -> str:
        output = self._run("getextradata", node.name, self._PHASE_KEY).stdout.strip()
        return output.removeprefix("Value:").strip()

    def _set_phase(self, node: Node, phase: str):
        self._run("setextradata", node.name, self._PHASE_KEY, phase)

    def is_installed(self, node: Node) -> bool:
        return self.state(node) is not None and self._phase(node) == "installed"

    def _serial_log(self, node: Node) -> Path:
        return self.vm_dir / node.name / "installer-serial.log"

    def _installer_finished(self, node: Node) -> bool:
        marker = f"RHCSA_INSTALL_COMPLETE {node.name}".encode("ascii")
        try:
            return marker in self._serial_log(node).read_bytes().splitlines()
        except FileNotFoundError:
            return False

    def _attach(self, node: Node, info: dict, slot: tuple, kind: str, path: Path):
        controller, port, device = slot
        current = info.get(f"{controller}-{port}-{device}", "none")
        if current not in {"none", "emptydrive"}:
            if Path(current).resolve() != path.resolve():
                raise LabError(f"Unexpected storage medium in {node.name} {controller} port {port}. {current}")
            return
        self._run(
            "storageattach", node.name, "--storagectl", controller, "--port", port,
            "--device", device, "--type", kind, "--medium", path.resolve(),
        )

    def _configure(self, node: Node, info: dict, rhel_iso: Path, kickstart_iso: Path):
        self._run(
            "modifyvm", node.name, "--memory", 3072, "--cpus", 2, "--vram", 16,
            "--graphicscontroller", "vmsvga", "--firmware", "bios",
            "--acpi", "on", "--ioapic", "on", "--longmode", "on", "--pae", "on",
            "--boot1", "dvd", "--boot2", "disk", "--boot3", "none", "--boot4", "none",
            "--nic1", "nat", "--nictype1", "82540EM", "--macaddress1", node.nat_mac,
            "--cableconnected1", "on", "--nic2", "intnet", "--intnet2", "rhcsa-rhel9",
            "--nictype2", "82540EM", "--macaddress2", node.lab_mac, "--cableconnected2", "on",
            "--uart1", "0x3F8", 4, "--uartmode1", "file", self._serial_log(node),
        )
        forward = f"rhcsa-ssh,tcp,127.0.0.1,{node.ssh_port},,22"
        existing = {value for key, value in info.items() if key.startswith("Forwarding(")}
        if existing - {forward}:
            raise LabError(f"Unexpected NAT forwarding rule on {node.name}.")
        if forward not in existing:
            self._run("modifyvm", node.name, "--natpf1", forward)

        controllers = {value for key, value in info.items() if key.startswith("storagecontrollername")}
        if "SATA" not in controllers:
            self._run(
                "storagectl", node.name, "--name", "SATA", "--add", "sata",
                "--controller", "IntelAhci", "--portcount", 2,
            )
        if "IDE" not in controllers:
            self._run("storagectl", node.name, "--name", "IDE", "--add", "ide", "--controller", "PIIX4")

        disks = [("system.vdi", 0, 20480)]
        if node.role == "server":
            disks.append(("lab-data.vdi", 1, 2048))
            self._run("setextradata", node.name, "VBoxInternal/Devices/ahci/0/Config/Port1/SerialNumber", "RHCSADATA")
        for filename, port, size in disks:
            path = self.vm_dir / node.name / filename
            if not path.exists():
                self._run("createmedium", "disk", "--filename", path, "--size", size, "--format", "VDI")
            self._attach(node, info, ("SATA", port, 0), "hdd", path)

        self._attach(node, info, self._INSTALL_DVD, "dvddrive", rhel_iso)
        self._attach(node, info, self._KICKSTART_DVD, "dvddrive", kickstart_iso)

    def install(self, node: Node, rhel_iso: Path, kickstart_iso: Path, timeout: int = 3600):
        info = self._info(node)
        if info is None:
            if (self.vm_dir / node.name).exists():
                raise LabError(f"Existing VM files for {node.name} are not registered in VirtualBox.")
            self.vm_dir.mkdir(parents=True, exist_ok=True)
            self._run(
                "createvm", "--name", node.name, "--ostype", "RedHat9_64",
                "--basefolder", self.vm_dir, "--register",
            )
            info = self._info(node)
            if info is None:
                raise LabError(f"Could not find {node.name} after VirtualBox created it.")
            self._set_phase(node, "configuring")

        phase = self._phase(node)
        if phase == "installed":
            return
        if phase == "configuring":
            if info["VMState"] != "poweroff":
                raise LabError(f"Power off {node.name} in VirtualBox before preparing its installer.")
            self._configure(node, info, rhel_iso, kickstart_iso)
            self._set_phase(node, "prepared")
            phase = "prepared"

        if phase not in {"prepared", "installing"}:
            raise LabError(f"{node.name} has no recognized lab installation state.")
        state = info["VMState"]
        retry = phase == "installing" and (
            state == "aborted" or (state == "poweroff" and not self._installer_finished(node))
        )
        if phase == "prepared" or retry:
            if state in {"poweroff", "aborted"}:
                self._serial_log(node).unlink(missing_ok=True)
            self.start(node)
            self._set_phase(node, "installing")

        try:
            self.wait_poweroff(node, timeout)
        except LabError as exc:
            raise LabError(f"{exc} Inspect the {node.name} console in VirtualBox for the installer status.") from exc
        if not self._installer_finished(node):
            raise LabError(f"{node.name} powered off before Kickstart confirmed completion. Inspect the VirtualBox console and rerun up with the DVD ISO.")

        for controller, port, device in (self._KICKSTART_DVD, self._INSTALL_DVD):
            self._run(
                "storageattach", node.name, "--storagectl", controller, "--port", port,
                "--device", device, "--type", "dvddrive", "--medium", "emptydrive",
            )
        self._run("modifyvm", node.name, "--boot1", "disk", "--boot2", "none", "--uart1", "off")
        self._set_phase(node, "installed")

    def start(self, node: Node):
        state = self.state(node)
        if state == "running":
            return
        if state not in {"poweroff", "aborted", "saved"}:
            raise LabError(f"Cannot start {node.name} in VirtualBox state {state!r}.")
        self._run("startvm", node.name, "--type", "headless", timeout=120)

    def wait_poweroff(self, node: Node, timeout: int = 180):
        deadline = time.monotonic() + timeout
        while True:
            state = self.state(node)
            if state == "poweroff":
                return
            if state in {None, "aborted", "saved"}:
                raise LabError(f"{node.name} reached VirtualBox state {state!r} before a clean shutdown.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LabError(f"{node.name} did not power off within {timeout}s. Current state is {state!r}.")
            time.sleep(min(3, remaining))

    def shutdown(self, node: Node, timeout: int = 180):
        state = self.state(node)
        if state == "poweroff":
            return
        if state != "running":
            raise LabError(f"Cannot shut down {node.name} in VirtualBox state {state!r}.")
        self._run("controlvm", node.name, "acpipowerbutton")
        self.wait_poweroff(node, timeout)

    def has_snapshot(self, node: Node, name: str) -> bool:
        info = self._info(node) or {}
        return any(key.startswith("SnapshotName") and value == name for key, value in info.items())

    def take_snapshot(self, node: Node, name: str):
        if self.state(node) != "poweroff":
            raise LabError(f"Power off {node.name} before taking a snapshot.")
        if not self.has_snapshot(node, name):
            self._run("snapshot", node.name, "take", name, timeout=180)

    def restore_snapshot(self, node: Node, name: str):
        if self.state(node) != "poweroff":
            raise LabError(f"Power off {node.name} before restoring a snapshot.")
        if not self.has_snapshot(node, name):
            raise LabError(f"{node.name} has no snapshot named {name}.")
        self._run("snapshot", node.name, "restore", name, timeout=180)
