# enterprise_linux_security_lab
Built a multi-node RHEL 9 lab in VirtualBox utilizing snapshot-driven "break-fix" workflows to simulate and rapidly recover from storage (LVM) and systemd failures. Hardened web and network security by resolving Apache 403 errors via SELinux context management (semanage fcontext, restorecon) and enforcing strict default-deny access using firewalld.
