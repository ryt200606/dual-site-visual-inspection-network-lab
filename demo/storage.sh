#!/usr/bin/env bash
set -Eeuo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cache=/var/cache/mvq-san
state=$cache/run
image=$cache/noble-server-cloudimg-amd64.img
image_sha=04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94
image_url=https://cloud-images.ubuntu.com/noble/20261017/noble-server-cloudimg-amd64.img
service_bridge=mvq-service
owner=mvq-san-managed

die() { printf '%s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 ]] || die "Run storage.sh as root."
umask 077
mkdir -p "$state"

select_guest() {
    case $1 in
        app) ssh_port=22471 ;;
        san) ssh_port=22472 ;;
        *) die "Unknown guest: $1" ;;
    esac
}

ssh_guest() {
    local vm=$1
    shift
    select_guest "$vm"
    ssh -T -o BatchMode=yes -o ConnectTimeout=2 -o ServerAliveInterval=3 \
        -o ServerAliveCountMax=3 -o StrictHostKeyChecking=accept-new \
        -o "UserKnownHostsFile=$state/known_hosts" -i "$state/key" \
        -p "$ssh_port" mvqlab@127.0.0.1 "$@"
}

put_guest() {
    local vm=$1 source=$2 dest=$3
    local escaped
    printf -v escaped '%q' "$dest"
    ssh_guest "$vm" "cat > $escaped" < "$source"
}

is_running() {
    local vm=$1 pid
    [[ -f $state/$vm.pid ]] || return 1
    read -r pid < "$state/$vm.pid"
    [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] || return 1
    grep -Fzxq "mvq-san-$vm" "/proc/$pid/cmdline"
}

fetch_image() {
    if [[ -f $image ]] && printf '%s  %s\n' "$image_sha" "$image" | sha256sum -c --status; then
        return
    fi
    curl -fLSs --retry 2 --max-time 600 -o "$image.partial" "$image_url"
    printf '%s  %s\n' "$image_sha" "$image.partial" | sha256sum -c
    mv -- "$image.partial" "$image"
}

owned_link() {
    [[ -e /sys/class/net/$1/ifalias ]] && [[ $(cat "/sys/class/net/$1/ifalias") == "$owner" ]]
}

add_link() {
    local name=$1 type=$2
    if ip link show dev "$name" >/dev/null 2>&1; then
        owned_link "$name" || die "Interface $name is already in use."
        return
    fi
    case $type in
        bridge) ip link add name "$name" type bridge ;;
        tap) ip tuntap add dev "$name" mode tap ;;
    esac
    ip link set dev "$name" alias "$owner"
}

make_fabric() {
    local path=$1 bridge="mvq-san$1" tap
    add_link "$bridge" bridge
    ip link set dev "$bridge" up
    for tap in "mvq-app$path" "mvq-tgt$path"; do
        add_link "$tap" tap
        ip link set dev "$tap" master "$bridge"
        ip link set dev "$tap" up
    done
}

prepare_guest() {
    local vm=$1 id=$2 key
    [[ -f $state/$vm.qcow2 ]] && return
    if [[ ! -f $state/key ]]; then
        ssh-keygen -q -t ed25519 -N '' -f "$state/key"
    fi
    key=$(cat "$state/key.pub")
    printf 'instance-id: mvq-san-%s\nlocal-hostname: mvq-%s\n' "$vm" "$vm" > "$state/$vm.meta"
    cat > "$state/$vm.user" <<EOF
#cloud-config
users:
  - name: mvqlab
    lock_passwd: true
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys:
      - $key
ssh_pwauth: false
disable_root: true
package_update: false
package_upgrade: false
EOF
    cat > "$state/$vm.network" <<EOF
version: 2
ethernets:
  management:
    match:
      macaddress: 52:54:6d:71:00:$id
    set-name: mgmt0
    dhcp4: true
    dhcp6: false
    accept-ra: false
  fabric_a:
    match:
      macaddress: 52:54:6d:71:0a:$id
    set-name: san0
    addresses: [10.110.10.$id/24]
    dhcp4: false
    dhcp6: false
    accept-ra: false
    optional: true
  fabric_b:
    match:
      macaddress: 52:54:6d:71:0b:$id
    set-name: san1
    addresses: [10.110.20.$id/24]
    dhcp4: false
    dhcp6: false
    accept-ra: false
    optional: true
EOF
    if [[ $vm == app ]]; then
        cat >> "$state/$vm.network" <<'EOF'
  business:
    match:
      macaddress: 52:54:6d:71:0c:10
    set-name: service0
    addresses: [10.10.50.10/24]
    routes:
      - to: default
        via: 10.10.50.1
        metric: 900
    dhcp4: false
    dhcp6: false
    accept-ra: false
    optional: true
EOF
    fi
    cloud-localds -N "$state/$vm.network" "$state/$vm.seed" "$state/$vm.user" "$state/$vm.meta"
    cp /usr/share/OVMF/OVMF_VARS_4M.fd "$state/$vm.vars"
    qemu-img create -q -f qcow2 -F qcow2 -b "$image" "$state/$vm.qcow2"
    qemu-img resize -q "$state/$vm.qcow2" 8G
}

start_guest() {
    local vm=$1 id=$2 acceleration=$3 boot_mode=$4 cpu=max tap=mvq-tgt restrict=on
    local -a extra=()
    select_guest "$vm"
    [[ $acceleration != kvm ]] || cpu=host
    [[ $boot_mode != provision ]] || restrict=off
    if [[ $vm == app ]]; then
        tap=mvq-app
        extra+=(
            -netdev 'tap,id=service,ifname=mvq-appsvc,script=no,downscript=no'
            -device 'virtio-net-pci,netdev=service,mac=52:54:6d:71:0c:10'
            -drive "if=none,id=backup,format=qcow2,file=$state/backup-v2.qcow2"
            -device 'virtio-blk-pci,drive=backup,serial=mvqbackup'
        )
        # Previous runs keep their original snapshots on a separately identifiable,
        # read-only disk. New backups always use the larger independent volume.
        if [[ -f $state/backup.qcow2 ]]; then
            extra+=(-drive "if=none,id=previousbackup,format=qcow2,readonly=on,file=$state/backup.qcow2"
                    -device 'virtio-blk-pci,drive=previousbackup,serial=mvqprevious')
        fi
    fi
    qemu-system-x86_64 -name "mvq-san-$vm" -machine "q35,accel=$acceleration" \
        -cpu "$cpu" -smp 2 -m 1536 -display none -monitor none -no-reboot \
        -pidfile "$state/$vm.pid" -serial "file:$state/$vm.serial" -daemonize \
        -drive 'if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd' \
        -drive "if=pflash,format=raw,file=$state/$vm.vars" \
        -drive "if=virtio,format=qcow2,file=$state/$vm.qcow2" \
        -drive "if=virtio,format=raw,readonly=on,file=$state/$vm.seed" \
        -netdev "user,id=manage,restrict=$restrict,hostfwd=tcp:127.0.0.1:$ssh_port-:22" \
        -device "virtio-net-pci,netdev=manage,mac=52:54:6d:71:00:$id" \
        -netdev "tap,id=fabrica,ifname=${tap}a,script=no,downscript=no" \
        -device "virtio-net-pci,netdev=fabrica,mac=52:54:6d:71:0a:$id" \
        -netdev "tap,id=fabricb,ifname=${tap}b,script=no,downscript=no" \
        -device "virtio-net-pci,netdev=fabricb,mac=52:54:6d:71:0b:$id" \
        "${extra[@]}" >> "$state/$vm.hypervisor.log" 2>&1 9>&-
}

wait_guest() {
    local vm=$1 deadline=$((SECONDS + 150))
    until ssh_guest "$vm" 'test -e /var/lib/cloud/instance/boot-finished' >/dev/null 2>&1; do
        if (( SECONDS >= deadline )) || ! is_running "$vm"; then
            tail -20 "$state/$vm.serial" >&2 || true
            die "Timed out waiting for $vm."
        fi
        sleep 1
    done
}

configure_guest() {
    local vm=$1 command=$2
    put_guest "$vm" "$script_dir/storage-guest.sh" /home/mvqlab/storage-guest.sh
    ssh_guest "$vm" "sudo timeout 240 bash /home/mvqlab/storage-guest.sh $vm $command"
}

stop_guests() {
    local vm pid deadline
    for vm in app san; do
        if is_running "$vm"; then
            timeout 12 ssh -T -o BatchMode=yes -o ConnectTimeout=2 \
                -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=$state/known_hosts" \
                -i "$state/key" -p "$( [[ $vm == app ]] && echo 22471 || echo 22472 )" \
                mvqlab@127.0.0.1 'sudo systemctl --no-block poweroff' >/dev/null 2>&1 || true
        fi
        deadline=$((SECONDS + 15))
        while is_running "$vm" && (( SECONDS < deadline )); do sleep .3; done
        if is_running "$vm"; then
            read -r pid < "$state/$vm.pid"
            kill -TERM "$pid"
            deadline=$((SECONDS + 5))
            while is_running "$vm" && (( SECONDS < deadline )); do sleep .3; done
        fi
        if is_running "$vm"; then
            die "Guest $vm is still running. Review $state/$vm.hypervisor.log."
        fi
        rm -f -- "$state/$vm.pid"
    done
}

down() {
    local iface
    for iface in mvq-tgta mvq-tgtb; do
        if owned_link "$iface"; then ip link set dev "$iface" up; fi
    done
    stop_guests
    for iface in mvq-appsvc mvq-appa mvq-appb mvq-tgta mvq-tgtb mvq-sana mvq-sanb; do
        if owned_link "$iface"; then ip link del dev "$iface"; fi
    done
}

up() {
    local vm cmd acceleration boot_mode=runtime provision=no
    if is_running app && is_running san && ssh_guest app 'mountpoint -q /srv/mvq/archive && mountpoint -q /srv/mvq/backup' >/dev/null 2>&1; then
        echo "Storage already running."
        return
    fi
    ip -d -json link show dev "$service_bridge" | grep -q '"info_kind":"bridge"' ||
        die "Start network.sh up first to create $service_bridge."
    for cmd in qemu-system-x86_64 qemu-img cloud-localds curl ssh ssh-keygen; do
        command -v "$cmd" >/dev/null || die "Missing $cmd."
    done
    [[ -f /usr/share/OVMF/OVMF_CODE_4M.fd ]] || die "Install the ovmf package."
    [[ -f $state/provisioned ]] || provision=yes
    down
    trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then echo "Storage setup failed; guest logs in '"$state"'." >&2; down || true; fi' EXIT
    fetch_image
    prepare_guest app 10
    prepare_guest san 20
    [[ -f $state/backup-v2.qcow2 ]] || qemu-img create -q -f qcow2 "$state/backup-v2.qcow2" 8G
    if [[ -n ${QEMU_ACCEL:-} ]]; then
        acceleration=$QEMU_ACCEL
    elif [[ -c /dev/kvm ]]; then
        acceleration=kvm
    else
        acceleration=tcg
    fi
    [[ $acceleration == kvm || $acceleration == tcg ]] || die "QEMU_ACCEL must be kvm or tcg."
    make_fabric a
    make_fabric b
    add_link mvq-appsvc tap
    ip link set dev mvq-appsvc master "$service_bridge"
    ip link set dev mvq-appsvc up

    if [[ $provision == yes ]]; then boot_mode=provision; fi
    start_guest san 20 "$acceleration" "$boot_mode"
    start_guest app 10 "$acceleration" "$boot_mode"
    wait_guest san
    wait_guest app
    if [[ $provision == yes ]]; then
        configure_guest san packages > "$state/san.provision.log" 2>&1 &
        local san_install=$!
        configure_guest app packages > "$state/app.provision.log" 2>&1 &
        local app_install=$!
        local result=0
        for cmd in "$san_install" "$app_install"; do wait "$cmd" || result=1; done
        if (( result != 0 )); then
            tail -20 "$state"/{app,san}.provision.log >&2
            die "Guest dependency setup failed."
        fi
        touch "$state/provisioned"
        stop_guests
        start_guest san 20 "$acceleration" runtime
        start_guest app 10 "$acceleration" runtime
        wait_guest san
        wait_guest app
    fi
    for vm in san app; do configure_guest "$vm" configure; done
    {
        qemu-system-x86_64 --version | head -1
        printf 'acceleration=%s\nimage_sha256=%s\n' "$acceleration" "$image_sha"
        for vm in san app; do
            ssh_guest "$vm" "hostname; uname -r; dpkg-query -W targetcli-fb open-iscsi multipath-tools 2>/dev/null || true"
        done
    } | tee "$state/environment.log"
    status
    trap - EXIT
}

status() {
    echo "SAN guest status:"
    if is_running san; then
        ssh_guest san 'sudo targetcli ls'
    else
        echo "target stopped"
    fi
    if is_running app; then
        ssh_guest app 'sudo iscsiadm -m session; sudo multipath -ll; findmnt /srv/mvq/archive; findmnt /srv/mvq/backup'
    else
        echo "initiator stopped"
    fi
}

set_path() {
    local path=$1 state=$2 tap
    [[ $path == a || $path == b ]] || die "Use path a or b."
    [[ $state == up || $state == down ]] || die "Use path up or down."
    tap=mvq-tgt$path
    owned_link "$tap" || die "Storage path $path is absent."
    ip link set dev "$tap" "$state"
}

command=${1:-}
case $command in
    up|down|path)
        exec 9>"$state/lock"
        flock -w 20 9 || die "Another storage operation is in progress."
        ;;
esac
case $command in
    up) up ;;
    down) down ;;
    status) status ;;
    status-json) ssh_guest app 'sudo bash -s -- app status-json' < "$script_dir/storage-guest.sh" ;;
    path) [[ $# == 3 ]] || die "Usage: storage.sh path a|b up|down"; set_path "$2" "$3" ;;
    ssh) [[ $# -ge 4 && $3 == -- ]] || die "Usage: storage.sh ssh app|san -- COMMAND"; shift; vm=$1; shift 2; ssh_guest "$vm" "$@" ;;
    put) [[ $# == 4 ]] || die "Usage: storage.sh put app|san LOCAL REMOTE"; put_guest "$2" "$3" "$4" ;;
    verify) python3 "$script_dir/storage-verify.py" "${2:-}" ;;
    *) die "Usage: storage.sh up|down|status|status-json|verify [OUT]|path a|b up|down|ssh app|san -- COMMAND|put app|san LOCAL REMOTE" ;;
esac
