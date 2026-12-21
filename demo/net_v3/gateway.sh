#!/usr/bin/env bash
set -Eeuo pipefail
if [[ ${1:-} != --locked ]]; then
    exec flock --timeout 60 --close /run/lock/mvq-vrrp.lock bash "${BASH_SOURCE[0]}" --locked "$@"
fi
shift
state=/run/mvq-gateway
routers=(mvq-gw1 mvq-gw2)
die() { echo "$*" >&2; exit 1; }
owned() { [[ -e $state/owned ]]; }
link() { ip -n "$1" link "${@:2}"; }

down() {
    owned || return 0
    for ns in "${routers[@]}"; do
        if [[ -e /run/netns/$ns ]]; then
            while read -r pid; do [[ -z "$pid" ]] || kill "$pid" 2>/dev/null || true; done < <(ip netns pids "$ns")
            ip netns delete "$ns"
        fi
        dir="/run/frr/$ns"
        for base in zebra vrrpd; do
            rm -f "$dir/$base.conf" "$dir/$base.pid" "$dir/$base.vty" "$dir/$base.log"
        done
        rm -f "$dir/zserv.api"
        rmdir "$dir" 2>/dev/null || true
    done
    if [[ -e /run/netns/mvq-br ]]; then
        ip -n mvq-br route del 10.20.40.0/24 via 10.20.254.4 2>/dev/null || true
        link mvq-br del gw-transit 2>/dev/null || true
        ip -n mvq-br address replace 10.20.40.1/24 dev lan.40
    fi
    rm -f "$state/owned"
    rmdir "$state"
}

vrrp_interface() {
    local ns=$1 dev=$2 id=$3 addr=$4 mac
    printf -v mac '00:00:5e:00:01:%02x' "$id"
    link "$ns" add "vip$id" link "$dev" type macvlan mode bridge
    link "$ns" set "vip$id" address "$mac"
    ip -n "$ns" addr add "$addr" dev "vip$id"
    # Both virtual interfaces start inactive pending the election.
    link "$ns" set "vip$id" protodown on
    link "$ns" set "vip$id" up
}

router_up() {
    local idx=$1 ns=${routers[$1]} dir
    local host=$((idx+2)) priority=$((150-50*idx))
    dir="/run/frr/$ns"
    ip netns add "$ns"
    link "$ns" set lo up
    link mvq-br add "gw-user$idx" type veth peer name user0 netns "$ns"
    link mvq-br set "gw-user$idx" master lan up
    ip netns exec mvq-br bridge vlan add dev "gw-user$idx" vid 40 pvid untagged
    link mvq-br add "gw-core$idx" type veth peer name core0 netns "$ns"
    link mvq-br set "gw-core$idx" master gw-transit up
    for dev in user0 core0; do link "$ns" set "$dev" up; done
    ip -n "$ns" addr add "10.20.40.$host/24" dev user0
    ip -n "$ns" addr add "10.20.254.$host/29" dev core0
    ip -n "$ns" route add default via 10.20.254.1 dev core0
    ip netns exec "$ns" sysctl -qw net.ipv4.ip_forward=1 net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.default.rp_filter=0
    # Only the owning interface may answer for a VIP, never the physical parent.
    ip netns exec "$ns" sysctl -qw net.ipv4.conf.all.arp_ignore=1
    vrrp_interface "$ns" user0 40 10.20.40.1/32
    vrrp_interface "$ns" core0 41 10.20.254.4/32
    install -d -o frr -g frr -m 0750 "$dir"
    printf 'hostname %s\n' "$ns" >"$dir/zebra.conf"
    cp "$dir/zebra.conf" "$dir/vrrpd.conf"
    for spec in 'user0 40 10.20.40.1' 'core0 41 10.20.254.4'; do
        read -r dev id addr <<<"$spec"
        printf 'interface %s\n vrrp %s version 3\n vrrp %s priority %s\n vrrp %s advertisement-interval 1000\n vrrp %s ip %s\nexit\n' \
            "$dev" "$id" "$id" "$priority" "$id" "$id" "$addr" >>"$dir/vrrpd.conf"
    done
    chown frr:frr "$dir/"*.conf
    for daemon in zebra vrrpd; do
        ip netns exec "$ns" "/usr/lib/frr/$daemon" -N "$ns" -d -A 127.0.0.1 -f "$dir/$daemon.conf" \
            -i "$dir/$daemon.pid" --log "file:$dir/$daemon.log" 8>&- 9>&-
    done
}

up() {
    owned && return 0
    [[ -e /run/netns/mvq-operator ]] || die 'Start the v3 network first.'
    for ns in "${routers[@]}"; do
        [[ ! -e /run/netns/$ns && ! -e /run/frr/$ns ]] || die "Unowned router $ns already exists"
    done
    ip -n mvq-br link show gw-transit >/dev/null 2>&1 && die 'Unowned gateway transit bridge exists'
    mkdir "$state"
    touch "$state/owned"
    trap 'rc=$?; down; exit "$rc"' ERR
    link mvq-br add gw-transit type bridge
    link mvq-br set gw-transit up
    ip -n mvq-br addr add 10.20.254.1/29 dev gw-transit
    ip -n mvq-br addr del 10.20.40.1/24 dev lan.40
    ip -n mvq-br route add 10.20.40.0/24 via 10.20.254.4 dev gw-transit
    router_up 0
    router_up 1
    sleep 5
    trap - ERR
    status
}

status() {
    owned || die 'Gateway service is down.'
    for ns in "${routers[@]}"; do
        echo "$ns"
        ip netns exec "$ns" vtysh -N "$ns" -d vrrpd -c 'show vrrp'
    done
}
case "${1:-status}" in
    up) up ;;
    down) down ;;
    status) status ;;
    failover|restore)
        owned || die 'Gateway service is down.'
        desired=down
        [[ $1 != restore ]] || desired=up
        # Disable both physical adjacencies to model a lost primary router.
        for dev in gw-user0 gw-core0; do link mvq-br set "$dev" "$desired"; done
        ;;
    *) die 'Usage: gateway.sh up|down|status|failover|restore' ;;
esac
