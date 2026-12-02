#!/usr/bin/env bash
set -Eeuo pipefail

target=iqn.2026-11.demo.mvq:archive
initiator=iqn.2026-11.demo.mvq:app
portals=(10.110.10.20 10.110.20.20)
backup_disk=/dev/disk/by-id/virtio-mvqbackup

packages() {
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 update
    if [[ $role == san ]]; then
        apt-get -y --no-install-recommends install targetcli-fb
    else
        apt-get -y --no-install-recommends install open-iscsi multipath-tools
    fi
}

configure_target() {
    modprobe iscsi_target_mod
    mkdir -p /var/lib/mvq
    if [[ ! -f /var/lib/mvq/lun.img ]]; then truncate -s 2G /var/lib/mvq/lun.img; fi

    targetcli set global auto_add_default_portal=false
    targetcli set global auto_save_on_exit=false
    local tpg=/sys/kernel/config/target/iscsi/$target/tpgt_1
    if [[ ! -d $tpg ]]; then
        targetcli /iscsi create "$target"
    fi
    if [[ ! -d $tpg/lun/lun_0 ]]; then
        if ! compgen -G '/sys/kernel/config/target/core/fileio_*/mvqlun' >/dev/null; then
            targetcli /backstores/fileio create mvqlun /var/lib/mvq/lun.img write_back=false
        fi
        targetcli "/iscsi/$target/tpg1/luns" create /backstores/fileio/mvqlun
    fi
    if [[ -d $tpg/np/0.0.0.0:3260 ]]; then
        targetcli "/iscsi/$target/tpg1/portals" delete 0.0.0.0 3260
    fi
    targetcli "/iscsi/$target/tpg1" set attribute authentication=0 generate_node_acls=0
    if [[ ! -d $tpg/acls/$initiator ]]; then
        targetcli "/iscsi/$target/tpg1/acls" create "$initiator"
    fi
    local portal
    for portal in "${portals[@]}"; do
        if [[ ! -d $tpg/np/$portal:3260 ]]; then
            targetcli "/iscsi/$target/tpg1/portals" create "$portal" 3260
        fi
    done
    targetcli saveconfig
    systemctl enable rtslib-fb-targetctl.service
}

business_vips() {
    cat > /usr/local/sbin/mvq-business-vips <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
ip address replace 10.10.50.11/24 dev service0
ip address replace 10.10.50.12/24 dev service0
ip address replace 10.10.50.13/24 dev service0
ip route replace 10.10.30.0/24 via 10.10.50.1 dev service0
EOF
    chmod 0755 /usr/local/sbin/mvq-business-vips
    cat > /etc/systemd/system/mvq-business-vips.service <<'EOF'
[Unit]
Description=Course lab archive service addresses
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/mvq-business-vips
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable mvq-business-vips.service
    /usr/local/sbin/mvq-business-vips
}

configure_app() {
    business_vips
    modprobe iscsi_tcp
    modprobe dm_multipath
    printf 'InitiatorName=%s\n' "$initiator" > /etc/iscsi/initiatorname.iscsi
    cat > /etc/multipath.conf <<'EOF'
defaults {
    find_multipaths yes
    user_friendly_names no
    polling_interval 1
    max_polling_interval 2
    path_grouping_policy multibus
    path_selector "round-robin 0"
    path_checker tur
    rr_min_io_rq 1
    no_path_retry fail
}
blacklist {
    devnode "^(vd|loop|sr)"
}
EOF
    systemctl start iscsid.service
    systemctl restart multipathd.service
    local portal
    for portal in "${portals[@]}"; do
        if ! iscsiadm -m node -T "$target" -p "$portal:3260" >/dev/null 2>&1; then
            iscsiadm -m node -T "$target" -p "$portal:3260" --op new
        fi
        iscsiadm -m node -T "$target" -p "$portal:3260" -o update \
            -n node.session.timeo.replacement_timeout -v 6
        iscsiadm -m node -T "$target" -p "$portal:3260" -o update \
            -n node.conn[0].timeo.noop_out_interval -v 2
        iscsiadm -m node -T "$target" -p "$portal:3260" -o update \
            -n node.conn[0].timeo.noop_out_timeout -v 2
        if ! iscsiadm -m session 2>/dev/null | grep -Fq "$portal:3260,"; then
            iscsiadm -m node -T "$target" -p "$portal:3260" --login
        fi
    done
    udevadm settle --timeout=12
    multipath -r
    local device= deadline=$((SECONDS + 20))
    until [[ -b $device ]]; do
        device=$(multipath -ll | awk '/ LIO-ORG[[:space:]]*,/{print "/dev/mapper/" $1; exit}')
        if (( SECONDS >= deadline )); then
            echo "LIO multipath device did not appear." >&2
            iscsiadm -m session
            multipath -ll
            return 1
        fi
        [[ -b $device ]] || sleep 1
    done
    local topology
    deadline=$((SECONDS + 30))
    while :; do
        topology=$(multipath -ll "$(basename "$device")")
        if [[ $(grep -c ' active ready running' <<< "$topology") == 2 ]]; then break; fi
        if (( SECONDS >= deadline )); then
            printf '%s\n' "$topology" >&2
            echo "Expected two active paths for one LIO LUN." >&2
            return 1
        fi
        sleep .4
    done

    mount_disk "$device" /srv/mvq/archive mvq-archive
    mount_disk "$backup_disk" /srv/mvq/backup mvq-backup
    local previous=/dev/disk/by-id/virtio-mvqprevious
    if [[ -b $previous ]] && ! mountpoint -q /srv/mvq/backup-previous; then
        [[ $(blkid -p -s LABEL -o value "$previous") == mvq-backup ]]
        mkdir -p /srv/mvq/backup-previous
        mount -t ext4 -o ro,noload "$previous" /srv/mvq/backup-previous
    fi
    chown mvqlab:mvqlab /srv/mvq/{archive,backup}

    # Only the management port needs its directly connected QEMU subnet at runtime.
    ip route del default dev mgmt0 2>/dev/null || true
    ip route replace 10.20.0.0/16 via 10.10.50.1 dev service0
}

mount_disk() {
    local device=$1 mount_path=$2 label=$3 fs
    [[ -b $device ]] || { printf 'Missing lab disk %s\n' "$device" >&2; return 1; }
    mkdir -p "$mount_path"
    if mountpoint -q "$mount_path"; then return; fi
    fs=$(blkid -p -s TYPE -o value "$device" || true)
    if [[ -z $fs ]]; then
        if wipefs --noheadings "$device" | grep -q .; then
            echo "Unexpected signature on $device." >&2
            return 1
        fi
        mkfs.ext4 -q -L "$label" "$device"
    elif [[ $fs != ext4 || $(blkid -p -s LABEL -o value "$device") != "$label" ]]; then
        echo "Unexpected filesystem on $device." >&2
        return 1
    fi
    mount -t ext4 "$device" "$mount_path"
}

status_json() {
    python3 - <<'PY'
import json
import subprocess
from pathlib import Path

target = "iqn.2026-11.demo.mvq:archive"
result = subprocess.run(
    ["multipathd", "show", "paths", "raw", "format", "%d %t %T %o"],
    check=True,
    text=True,
    capture_output=True,
    timeout=3,
)
states = {line.split()[0]: line.split()[1:] for line in result.stdout.splitlines() if line.strip()}
paths = {}
for label, address in (("a", "10.110.10.20"), ("b", "10.110.20.20")):
    link = Path(f"/dev/disk/by-path/ip-{address}:3260-iscsi-{target}-lun-0")
    disk = link.resolve().name if link.exists() else ""
    state = states.get(disk, [])
    paths[label] = {
        "up": state == ["active", "ready", "running"],
        "target": address,
        "device": disk or None,
        "state": " ".join(state) or "absent",
    }
print(json.dumps({"paths": paths}))
PY
}

role=$1
case "$2:$role" in
    packages:app|packages:san) packages ;;
    configure:san) configure_target ;;
    configure:app) configure_app ;;
    business-vips:app) business_vips ;;
    status-json:app) status_json ;;
    *) echo "Usage: storage-guest.sh app|san packages|configure|business-vips" >&2; exit 1 ;;
esac
