# Enterprise Linux Security Lab (RHCSA)

Build a two-node RHEL 9 lab in VirtualBox for snapshot-driven break-fix exercises. Practice diagnosing an Apache 403 with SELinux enforcing, recovering a failed systemd service and bringing an unavailable LVM volume back online. Use a second RHEL guest to verify Apache access and default-deny firewall rules.

## Requirements

- An x86-64 host with hardware virtualization enabled, VirtualBox 7.x, and at least 8 GiB of RAM for the host and guests. The VMs each use 3 GiB of RAM and a dynamically allocated 20 GiB system disk. The server also has a 2 GiB data disk.
- Python 3.10 or later and the OpenSSH client (`ssh` and `ssh-keygen`).
- The **RHEL 9 x86-64 Binary DVD ISO** from Red Hat. The installer uses BaseOS and AppStream from the DVD. Package installation can run offline after you acquire the ISO. [Red Hat downloads](https://developers.redhat.com/products/rhel/download)
- Host ports `22710` and `22711` available on `127.0.0.1`.

## Build the lab

From the repository directory, create a virtual environment and run the installer. On Windows, use `py -3 -m venv .venv` and run the remaining commands with `.venv\Scripts\python.exe`.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python lab.py up --iso /path/to/rhel-9-x86_64-dvd.iso
```

The command creates both VMs, generates per-guest Kickstart media, installs RHEL, provisions the exercises and verifies them. It saves a powered-off `rhcsa-baseline` snapshot on each VM, then starts and rechecks both. Allow up to an hour per installation by default. If an install times out, inspect the named VM’s console in VirtualBox and rerun with the same ISO path. Override the timeout with `--install-timeout SECONDS`.

| VirtualBox guest | Internal IP | Local SSH port | Role |
| --- | --- | --- | --- |
| `rhcsa-rhel9-server` | `192.168.77.10` | `22710` | Apache, SELinux, firewalld and LVM |
| `rhcsa-rhel9-client` | `192.168.77.11` | `22711` | HTTP and firewall verification |

Both guests use the `rhcsa-rhel9` VirtualBox internal network. Each guest has a separate NAT adapter for outbound traffic and SSH forwarded from host loopback. The server accepts HTTP on its internal adapter only from the client IP. The verification checks that HTTP returns the lab page and that client connections to the server’s listening SSH port time out. The installer generates a local SSH key for guest management and disables password authentication. Keep the `.lab` directory with its VMs and SSH keys.

## Run the exercises

```sh
.venv/bin/python lab.py exercise all
.venv/bin/python lab.py exercise all --recovery snapshot
```

The first command repairs each fault in place. The second restores both baseline snapshots after confirming each fault. Snapshot restoration discards guest changes made after the baseline.

| Exercise | Fault | In-place recovery |
| --- | --- | --- |
| `selinux` | A persistent `default_t` label on the lab document root produces HTTP 403. | Set `httpd_sys_content_t` with `semanage fcontext`, apply it with `restorecon` and verify HTTP 200 with SELinux enforcing. |
| `systemd` | A drop-in replaces Apache’s start command, placing the unit in a failed state. | Remove the drop-in, reload systemd, restart Apache and verify HTTP 200. |
| `lvm` | The lab filesystem is unmounted and its logical volume deactivated. | Reactivate and mount the volume, then read the original marker from the dedicated disk. |

For hands-on practice, run a single fault and inspect the server before repairing it.

```sh
.venv/bin/python lab.py break selinux
.venv/bin/python lab.py check selinux
.venv/bin/python lab.py ssh server
```

Inside the guest, use `ls -Zd /srv/rhcsa-lab`, `ausearch -m AVC -ts recent` and `journalctl -u httpd` to investigate. Exit SSH, then use `lab.py repair selinux` to repair the fault or `lab.py reset` to restore both snapshots. The same commands accept `systemd` or `lvm` in place of `selinux`.

## Operate the lab

```sh
.venv/bin/python lab.py verify
.venv/bin/python lab.py status
.venv/bin/python lab.py stop
.venv/bin/python lab.py up
```

`up` starts and verifies an installed lab without the DVD. If an exercise is still faulted, finish its repair or reset the snapshots. If the host process was killed and left `.lab/run.lock`, check its PID and remove the lock only after confirming the process has exited.
