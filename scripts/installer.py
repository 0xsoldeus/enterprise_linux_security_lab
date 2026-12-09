"""Generate the local Kickstart media for each RHEL VirtualBox guest."""

from configparser import ConfigParser, Error as ConfigError
from io import BytesIO
from pathlib import Path
from textwrap import dedent

from scripts.virtualbox import LabError, Node


def iso_library():
    try:
        import pycdlib
    except ImportError as error:
        raise LabError("Install the ISO library with python -m pip install -r requirements.txt.") from error
    return pycdlib


def validate_dvd(path: Path) -> None:
    pycdlib = iso_library()
    iso = pycdlib.PyCdlib()
    try:
        iso.open(str(path))
        try:
            tree_info = BytesIO()
            iso.get_file_from_iso_fp(tree_info, rr_path="/.treeinfo")
            config = ConfigParser(interpolation=None)
            config.read_string(tree_info.getvalue().decode())
            if (
                config["general"]["family"] != "Red Hat Enterprise Linux"
                or config["general"]["version"].split(".")[0] != "9"
                or config["general"]["arch"] != "x86_64"
            ):
                raise LabError("Use the x86_64 Red Hat Enterprise Linux 9 Binary DVD ISO.")
            for repository in ("BaseOS", "AppStream"):
                iso.get_record(rr_path=f"/{repository}/repodata/repomd.xml")
        finally:
            iso.close()
    except (OSError, ConfigError, KeyError, ValueError, pycdlib.pycdlibexception.PyCdlibException) as error:
        raise LabError(f"Unable to read a RHEL 9 x86_64 Binary DVD with BaseOS and AppStream at {path}.") from error


def kickstart(node: Node, public_key: str, guest_script: str) -> str:
    nat_mac = ":".join(node.nat_mac[index:index + 2] for index in range(0, 12, 2))
    lab_mac = ":".join(node.lab_mac[index:index + 2] for index in range(0, 12, 2))
    # Use only the key type and data. A key comment can contain Kickstart delimiters.
    key_type, key_data, *_ = public_key.split()
    return dedent(f"""\
        #version=RHEL9
        text
        cdrom
        lang en_US.UTF-8
        keyboard us
        timezone Etc/UTC --utc
        network --bootproto=dhcp --device={nat_mac} --activate --onboot=yes --hostname={node.name}
        network --bootproto=static --device={lab_mac} --ip={node.ip} --netmask=255.255.255.0 --nodefroute --noipv6 --activate --onboot=yes
        rootpw --lock
        sshkey --username=root "{key_type} {key_data}"
        firewall --enabled --service=ssh
        selinux --enforcing
        services --enabled=sshd,firewalld,auditd
        firstboot --disable
        ignoredisk --only-use=sda
        clearpart --all --initlabel --drives=sda
        autopart --type=lvm
        bootloader --boot-drive=sda
        poweroff

        %packages
        @^minimal-environment
        audit
        curl-minimal
        e2fsprogs
        firewalld
        httpd
        lvm2
        openssh-server
        policycoreutils-python-utils
        xfsprogs
        %end

        %post --erroronfail --log=/root/rhcsa-kickstart.log
        set -eu
        install -d -m 0755 /etc/ssh/sshd_config.d /usr/local/sbin
        cat >/etc/ssh/sshd_config.d/00-rhcsa-lab.conf <<'SSHD_CONFIG'
        PermitRootLogin prohibit-password
        PasswordAuthentication no
        KbdInteractiveAuthentication no
        PubkeyAuthentication yes
        UsePAM yes
        SSHD_CONFIG
        echo {node.role} >/etc/rhcsa-lab-role
        cat >/usr/local/sbin/rhcsa-lab <<'RHCSA_GUEST_SCRIPT'
        """) + guest_script.rstrip() + dedent(f"""\

        RHCSA_GUEST_SCRIPT
        chmod 0755 /usr/local/sbin/rhcsa-lab
        restorecon -F /usr/local/sbin/rhcsa-lab /etc/rhcsa-lab-role /etc/ssh/sshd_config.d/00-rhcsa-lab.conf
        %end

        %post --nochroot --erroronfail
        set -eu
        stty -F /dev/ttyS0 115200 clocal -crtscts -ixon -ixoff
        printf '%s\\n' 'RHCSA_INSTALL_COMPLETE {node.name}' >/dev/ttyS0
        %end
        """)


def write_kickstart_iso(path: Path, node: Node, public_key: str) -> None:
    if path.exists():
        return  # Keep the same media across retries of an interrupted installation.
    pycdlib = iso_library()
    guest_script = Path(__file__).with_name("guest.sh").read_text(encoding="utf-8")
    payload = kickstart(node, public_key, guest_script).encode()
    temporary = path.with_suffix(".tmp")
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", vol_ident="OEMDRV")
    try:
        iso.add_fp(BytesIO(payload), len(payload), iso_path="/KS.CFG;1", rr_name="ks.cfg")
        iso.write(str(temporary))
        temporary.replace(path)
    finally:
        iso.close()
        temporary.unlink(missing_ok=True)
