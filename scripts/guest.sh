#!/usr/bin/env bash
set -euo pipefail

readonly server_ip=192.168.77.10 client_ip=192.168.77.11
readonly admin_zone=rhcsa-admin web_zone=rhcsa-web
readonly http_rule="rule family=\"ipv4\" source address=\"${client_ip}/32\" service name=\"http\" accept"
readonly docroot=/srv/rhcsa-lab index_path=/srv/rhcsa-lab/index.html
readonly web_context='/srv/rhcsa-lab(/.*)?' web_marker='RHCSA lab is ready'
readonly override=/etc/systemd/system/httpd.service.d/99-rhcsa-lab-failure.conf
readonly vg=rhcsa_lab lv=exercise storage_mount=/mnt/rhcsa-lab
readonly storage_marker='RHCSA LVM recovery marker'
readonly volume="/dev/${vg}/${lv}"

die() { printf 'rhcsa-lab: %s\n' "$*" >&2; exit 1; }

[[ $EUID == 0 ]] || die 'Run as root.'
[[ -r /etc/rhcsa-lab-role ]] || die 'The lab role file is missing.'
role=$(< /etc/rhcsa-lab-role)
case "$role" in
    server) lab_ip=$server_ip; lab_zone=$web_zone ;;
    client) lab_ip=$client_ip; lab_zone=drop ;;
    *) die "Unknown lab role: $role" ;;
esac

# shellcheck source=/dev/null
source /etc/os-release
[[ $ID == rhel && ${VERSION_ID%%.*} == 9 ]] || die 'This lab requires RHEL 9.'

get_interfaces() {
    lab_if=$(ip -4 -o address show to "$lab_ip/32" | awk '{print $2}')
    admin_if=$(ip -4 route show default | awk '{for (i=1; i<NF; i++) if ($i=="dev") print $(i+1)}' | sort -u)
    [[ -n $lab_if && -n $admin_if && $lab_if != "$admin_if" &&
       $lab_if != *$'\n'* && $admin_if != *$'\n'* ]] || die 'Expected separate lab and NAT interfaces.'
}

set_connection_zone() {
    local interface=$1 zone=$2 profile
    profile=$(nmcli -t -f UUID,DEVICE connection show --active | awk -F: -v device="$interface" '$2==device {print $1}')
    [[ -n $profile && $profile != *$'\n'* ]] || die "NetworkManager profile not found for $interface."
    nmcli connection modify "$profile" connection.zone "$zone"
    firewall-cmd --zone="$zone" --change-interface="$interface" >/dev/null
}

new_firewall_zone() {
    if ! firewall-cmd --permanent --get-zones | tr ' ' '\n' | grep -Fx "$1" >/dev/null; then
        firewall-cmd --permanent --new-zone="$1" >/dev/null
    fi
}

provision_firewall() {
    get_interfaces
    systemctl enable --now firewalld
    new_firewall_zone "$admin_zone"
    firewall-cmd --permanent --zone="$admin_zone" --set-target=DROP >/dev/null
    firewall-cmd --permanent --zone="$admin_zone" --add-service=ssh >/dev/null
    if [[ $role == server ]]; then
        new_firewall_zone "$web_zone"
        firewall-cmd --permanent --zone="$web_zone" --set-target=DROP >/dev/null
        firewall-cmd --permanent --zone="$web_zone" --add-rich-rule="$http_rule" >/dev/null
    fi
    firewall-cmd --reload >/dev/null
    set_connection_zone "$admin_if" "$admin_zone"
    set_connection_zone "$lab_if" "$lab_zone"
    firewall-cmd --set-default-zone=drop >/dev/null
}

verify_firewall() {
    get_interfaces
    [[ $(firewall-cmd --get-default-zone) == drop ]] || die 'The default firewall zone is not drop.'
    [[ $(firewall-cmd --get-zone-of-interface="$admin_if") == "$admin_zone" ]] || die 'The NAT interface is in the wrong zone.'
    [[ $(firewall-cmd --get-zone-of-interface="$lab_if") == "$lab_zone" ]] || die 'The lab interface is in the wrong zone.'
    [[ $(firewall-cmd --permanent --zone="$admin_zone" --get-target) == DROP ]] || die 'The NAT zone must drop unsolicited traffic.'
    [[ $(firewall-cmd --zone="$admin_zone" --list-services) == ssh ]] || die 'The NAT zone must allow only SSH.'
    [[ -n $(ss -H -lnt 'sport = :22') ]] || die 'sshd is not listening.'
    [[ $(firewall-cmd --permanent --zone="$lab_zone" --get-target) == DROP ]] || die 'The lab zone must drop unsolicited traffic.'
    [[ -z $(firewall-cmd --zone="$lab_zone" --list-services) &&
       -z $(firewall-cmd --zone="$lab_zone" --list-ports) ]] || die 'Unexpected lab-zone services or ports.'
    if [[ $role == server ]]; then
        [[ $(firewall-cmd --zone="$lab_zone" --list-rich-rules) == "$http_rule" ]] || die 'The lab zone must allow HTTP only from the client.'
    else
        [[ -z $(firewall-cmd --zone="$lab_zone" --list-rich-rules) ]] || die 'The client lab zone must have no ingress exceptions.'
    fi
}

require_enforcing() {
    [[ $(getenforce) == Enforcing ]] || die 'SELinux must be enforcing.'
}

web_label() {
    local type=$1
    if semanage fcontext -l -C | awk -v rule="$web_context" '$1==rule {found=1} END {exit !found}'; then
        semanage fcontext -m -t "$type" "$web_context"
    else
        semanage fcontext -a -t "$type" "$web_context"
    fi
    restorecon -R -v "$docroot"
}

curl_lab() {
    curl --noproxy '*' --silent --show-error --connect-timeout 3 --max-time 6 "$@"
}

http_status() {
    curl_lab -o /dev/null -w '%{http_code}' 'http://127.0.0.1/index.html'
}

verify_http() {
    local url=$1
    [[ $(curl_lab --fail "$url") == "$web_marker" ]] || die "Unexpected web response from $url."
}

selinux_healthy() {
    [[ $(matchpathcon -n "$index_path") == *:httpd_sys_content_t:* ]] &&
        matchpathcon -V "$docroot" "$index_path" && [[ $(http_status) == 200 ]]
}

selinux_faulted() {
    [[ $(matchpathcon -n "$index_path") == *:default_t:* ]] &&
        matchpathcon -V "$docroot" "$index_path" && [[ $(http_status) == 403 ]]
}

provision_web() {
    install -d -m 0755 "$docroot"
    printf '%s\n' "$web_marker" > "$index_path"
    chmod 0644 "$index_path"
    cat > /etc/httpd/conf.d/rhcsa-lab.conf <<'EOF'
DocumentRoot "/srv/rhcsa-lab"
<Directory "/srv/rhcsa-lab">
    Options None
    AllowOverride None
    Require all granted
</Directory>
EOF
    web_label httpd_sys_content_t
    httpd -t
    systemctl enable httpd
    repair_systemd
}

systemd_healthy() {
    [[ ! -e $override ]] && systemctl is-active --quiet httpd
}

systemd_faulted() {
    [[ -f $override ]] && systemctl is-failed --quiet httpd
}

break_systemd() {
    install -d -m 0755 "${override%/*}"
    cat > "$override" <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/bin/false
EOF
    systemctl daemon-reload
    if systemctl restart httpd; then
        die 'Apache started with the failure override in place.'
    fi
    systemd_faulted || die 'Apache did not enter the failed state.'
}

repair_systemd() {
    rm -f -- "$override"
    systemctl daemon-reload
    if systemctl is-failed --quiet httpd; then
        systemctl reset-failed httpd
    fi
    systemctl restart httpd
    systemd_healthy || die 'Apache did not return to the active state.'
}

find_storage_disk() {
    data_disk=$(lsblk -dnr -o PATH,TYPE,SERIAL | awk '$2=="disk" && $3=="RHCSADATA" {print $1}')
    [[ $data_disk == /dev/* && $data_disk != *$'\n'* && -b $data_disk ]] || die 'Expected one dedicated RHCSADATA disk.'
}

assert_storage_vg() {
    local physical_volumes
    find_storage_disk
    physical_volumes=$(pvs --noheadings -o pv_name --select "vg_name=$vg" | awk 'NF {print $1}')
    [[ $physical_volumes == "$data_disk" ]] || die "$vg must use only the dedicated disk."
}

volume_mounted_here() {
    local mounted_device volume_device
    mounted_device=$(findmnt -nr -o MAJ:MIN --mountpoint "$storage_mount") || return 1
    volume_device=$(lsblk -dnr -o MAJ:MIN "$volume") || return 1
    [[ $mounted_device == "$volume_device" ]]
}

mount_volume() {
    if mountpoint -q "$storage_mount"; then
        volume_mounted_here || die "Another volume is mounted at $storage_mount."
    else
        mount "$volume" "$storage_mount"
    fi
}

provision_storage() {
    local signatures assigned_vg fstab_line current_line
    find_storage_disk
    if ! vgs "$vg" >/dev/null 2>&1; then
        [[ $(lsblk -nr -o TYPE "$data_disk") == disk ]] || die 'The data disk already has children.'
        [[ -z $(lsblk -nr -o MOUNTPOINTS "$data_disk") ]] || die 'The data disk is mounted.'
        signatures=$(wipefs --noheadings --output TYPE "$data_disk" | sort -u)
        case "$signatures" in
            '') pvcreate "$data_disk" ;;
            LVM2_member)
                assigned_vg=$(pvs --noheadings -o vg_name "$data_disk" | awk 'NF {print $1}')
                [[ -z $assigned_vg ]] || die "The data disk belongs to $assigned_vg."
                ;;
            *) die 'The data disk already contains a filesystem or partition table.' ;;
        esac
        vgcreate "$vg" "$data_disk"
    fi
    assert_storage_vg
    if ! lvs "$volume" >/dev/null 2>&1; then
        lvcreate --size 256M --name "$lv" "$vg"
    fi
    lvchange -ay "$volume"
    signatures=$(wipefs --noheadings --output TYPE "$volume" | sort -u)
    case "$signatures" in
        '') mkfs.ext4 -q "$volume" ;;
        ext4) ;;
        *) die "$volume already contains an unexpected filesystem signature." ;;
    esac
    install -d -m 0755 "$storage_mount"
    fstab_line="$volume $storage_mount ext4 defaults,nofail 0 2"
    current_line=$(awk -v path="$storage_mount" '$1 !~ /^#/ && $2==path {print $1,$2,$3,$4,$5,$6}' /etc/fstab)
    if [[ -z $current_line ]]; then
        printf '%s\n' "$fstab_line" >> /etc/fstab
        systemctl daemon-reload
    else
        [[ $current_line == "$fstab_line" ]] || die "Conflicting fstab entry for $storage_mount."
    fi
    mount_volume
    if [[ ! -e $storage_mount/marker ]]; then
        printf '%s\n' "$storage_marker" > "$storage_mount/marker"
    fi
}

lvm_healthy() {
    volume_mounted_here && [[ -r $storage_mount/marker && $(< "$storage_mount/marker") == "$storage_marker" ]]
}

lvm_faulted() {
    ! mountpoint -q "$storage_mount" && [[ ! -b $volume ]]
}

break_storage() {
    assert_storage_vg
    if mountpoint -q "$storage_mount"; then
        volume_mounted_here || die "Another volume is mounted at $storage_mount."
        umount "$storage_mount"
    fi
    lvchange -an "$volume"
    lvm_faulted || die 'The exercise volume is still available.'
}

repair_storage() {
    assert_storage_vg
    lvchange -ay "$volume"
    mount_volume
    lvm_healthy || die 'The original recovery marker was not found.'
}

verify() {
    require_enforcing
    verify_firewall
    if [[ $role == server ]]; then
        assert_storage_vg
        lvm_healthy || die 'The exercise volume or its recovery marker is unavailable.'
        systemd_healthy || die 'Apache is not active.'
        selinux_healthy || die 'Apache content labels or HTTP status are incorrect.'
        verify_http 'http://127.0.0.1/index.html'
    else
        verify_http "http://$server_ip/index.html"
        local result=0
        # shellcheck disable=SC2016
        timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/22"' _ "$server_ip" || result=$?
        [[ $result == 124 ]] || die 'Expected the server firewall to drop SSH from the client.'
    fi
    printf '%s verification passed\n' "$role"
}

check_scenario() {
    local scenario=$1
    if "${scenario}_healthy"; then
        printf '%s: healthy\n' "$scenario"
    elif "${scenario}_faulted"; then
        printf '%s: faulted\n' "$scenario"
    else
        die "Unexpected $scenario state."
    fi
}

exercise() {
    [[ $role == server ]] || die 'Break-fix exercises run on the server.'
    require_enforcing
    case "$1 $2" in
        'check selinux') check_scenario selinux ;;
        'check systemd') check_scenario systemd ;;
        'check lvm') assert_storage_vg; check_scenario lvm ;;
        'break selinux') web_label default_t; selinux_faulted || die 'Expected HTTP 403 with the incorrect context.' ;;
        'repair selinux') web_label httpd_sys_content_t; selinux_healthy || die 'Expected HTTP 200 after relabeling.' ;;
        'break systemd') break_systemd ;;
        'repair systemd') repair_systemd ;;
        'break lvm') break_storage ;;
        'repair lvm') repair_storage ;;
        *) die 'Expected {check,break,repair} {selinux,systemd,lvm}.' ;;
    esac
}

case "$# ${1:-}" in
    '1 provision')
        require_enforcing
        if [[ $role == server ]]; then
            provision_storage
            provision_web
        fi
        provision_firewall
        install -d -m 0755 /var/lib/rhcsa-lab
        ;;
    '1 verify') verify ;;
    '2 check'|'2 break'|'2 repair') exercise "$1" "$2" ;;
    *) die 'Usage: rhcsa-lab provision | verify | {check,break,repair} {selinux,systemd,lvm}' ;;
esac
