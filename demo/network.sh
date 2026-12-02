#!/usr/bin/env bash
set -Eeuo pipefail

readonly state=/run/mvq-network
readonly scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
readonly service_bridge=mvq-service
readonly -a namespaces=(mvq-br mvq-hq mvq-edge mvq-camera mvq-qa mvq-hqedge mvq-hqcam mvq-isp-a mvq-isp-b mvq-supervisor mvq-operator)
readonly -a routers=(mvq-br mvq-hq)

die() { printf '%s\n' "$*" >&2; exit 1; }
run() { ip netns exec "$@"; }
nip() { local ns=$1; shift; ip -n "$ns" "$@"; }
exists() { [[ -e /run/netns/$1 ]]; }
ready() { [[ -e $state/ready ]] && exists mvq-br && exists mvq-hq; }

link_pair() {
    local left_ns=$1 left_if=$2 right_ns=$3 right_if=$4
    nip "$left_ns" link add "$left_if" type veth peer name "$right_if" netns "$right_ns"
    nip "$left_ns" link set "$left_if" up
    nip "$right_ns" link set "$right_if" up
}

address() { nip "$1" addr add "$3" dev "$2"; }

vlan_port() {
    local router=$1 port=$2 vid=$3
    nip "$router" link set "$port" master lan
    run "$router" bridge vlan add dev "$port" vid "$vid" pvid untagged
}

lan_endpoint() {
    local router=$1 port=$2 vid=$3 endpoint=$4 iface=$5 cidr=$6
    link_pair "$router" "$port" "$endpoint" "$iface"
    vlan_port "$router" "$port" "$vid"
    address "$endpoint" "$iface" "$cidr"
}

make_lan() {
    local router=$1 octet=$2 edge=$3 camera=$4 qa=${5-} vid
    nip "$router" link add lan type bridge vlan_filtering 1 vlan_default_pvid 0
    nip "$router" link set lan up
    for vid in 10 20 30 40 99; do
        run "$router" bridge vlan add dev lan vid "$vid" self
        nip "$router" link add link lan name "lan.$vid" type vlan id "$vid"
        nip "$router" link set "lan.$vid" up
        address "$router" "lan.$vid" "10.$octet.$vid.1/24"
    done
    lan_endpoint "$router" p-camera 10 "$camera" eth0 "10.$octet.10.10/24"
    lan_endpoint "$router" p-edgecam 10 "$edge" cam0 "10.$octet.10.20/24"
    lan_endpoint "$router" p-edge 20 "$edge" eth0 "10.$octet.20.10/24"
    if [[ $octet == 20 ]]; then
        address "$edge" eth0 10.20.20.11/24
        address "$edge" eth0 10.20.20.12/24
        address "$edge" eth0 10.20.20.13/24
        nip "$router" route add 10.20.20.11/32 via 10.20.20.10 dev lan.20
        nip "$router" route add 10.20.20.12/32 via 10.20.20.10 dev lan.20
        nip "$router" route add 10.20.20.13/32 via 10.20.20.10 dev lan.20
        lan_endpoint "$router" p-operator 40 mvq-operator eth0 10.20.40.10/24
        nip mvq-operator route add default via 10.20.40.1
    else
        lan_endpoint "$router" p-supervisor 30 mvq-supervisor eth0 10.10.30.10/24
        nip mvq-supervisor route add default via 10.10.30.1
    fi
    nip "$edge" route add default via "10.$octet.20.1"
    nip "$camera" route add default via "10.$octet.10.1"
    if [[ -n $qa ]]; then
        lan_endpoint "$router" p-qa 30 "$qa" eth0 "10.$octet.30.10/24"
        nip "$qa" route add default via "10.$octet.30.1"
    fi
}

make_service() {
    if ip link show "$service_bridge" >/dev/null 2>&1; then
        [[ -d /sys/class/net/$service_bridge/bridge ]] || die "$service_bridge must be a bridge"
    else
        ip link add "$service_bridge" type bridge
        touch /run/mvq-service.owner
    fi
    ip link set "$service_bridge" up
    if ! ip -4 -o addr show dev "$service_bridge" | grep -Fq '10.10.50.254/24'; then
        ip addr add 10.10.50.254/24 dev "$service_bridge"
        touch "$state/service-address-added"
    fi
    ip link add mvq-svc-uplink type veth peer name svc netns mvq-hq
    ip link set mvq-svc-uplink master "$service_bridge" up
    nip mvq-hq link set svc up
    address mvq-hq svc 10.10.50.1/24
    nip mvq-hq route add 10.10.50.11/32 via 10.10.50.10 dev svc
    nip mvq-hq route add 10.10.50.12/32 via 10.10.50.10 dev svc
    nip mvq-hq route add 10.10.50.13/32 via 10.10.50.10 dev svc
}

make_wan() {
    local path=$1 underlay=$2 overlay=$3 port=$4 isp="mvq-isp-$1"
    link_pair mvq-hq "wan-$path" "$isp" to-hq
    link_pair mvq-br "wan-$path" "$isp" to-br
    address "$isp" to-hq "$underlay.1/30"
    address mvq-hq "wan-$path" "$underlay.2/30"
    address "$isp" to-br "$underlay.5/30"
    address mvq-br "wan-$path" "$underlay.6/30"
    run "$isp" sysctl -qw net.ipv4.ip_forward=1
    nip mvq-hq route add "$underlay.6/32" via "$underlay.1" dev "wan-$path"
    nip mvq-br route add "$underlay.2/32" via "$underlay.5" dev "wan-$path"

    local hq_key="$state/hq-$path.key" branch_key="$state/br-$path.key" hq_pub branch_pub
    (umask 077; wg genkey >"$hq_key"; wg genkey >"$branch_key")
    hq_pub=$(wg pubkey <"$hq_key")
    branch_pub=$(wg pubkey <"$branch_key")
    nip mvq-hq link add "wg-$path" type wireguard
    nip mvq-br link add "wg-$path" type wireguard
    address mvq-hq "wg-$path" "10.255.$overlay.1/30"
    address mvq-br "wg-$path" "10.255.$overlay.2/30"
    run mvq-hq wg set "wg-$path" listen-port "$port" private-key "$hq_key" \
        peer "$branch_pub" allowed-ips "10.255.$overlay.2/32,10.20.20.0/24,10.20.30.0/24" \
        endpoint "$underlay.6:$port" persistent-keepalive 10
    run mvq-br wg set "wg-$path" listen-port "$port" private-key "$branch_key" \
        peer "$hq_pub" allowed-ips "10.255.$overlay.1/32,10.10.50.0/24" \
        endpoint "$underlay.2:$port" persistent-keepalive 10
    nip mvq-hq link set "wg-$path" mtu 1420 up
    nip mvq-br link set "wg-$path" mtu 1420 up
}

wan_fault() {
    local path=$1 desired=$2 delay loss=0% iface
    local -a extras=()
    case "$path" in a) delay=8ms ;; b) delay=20ms ;; *) die 'path must be a or b' ;; esac
    case "$desired" in
        up) ;;
        down) loss=100% ;;
        degraded) delay=85ms ;;
        lossy) loss=50% ;;
        upstream-delay|downstream-delay) ;;
        jitter) delay=55ms; extras=(25ms distribution normal) ;;
        bandwidth) ;;
        *) die 'state must be up, down, degraded, lossy, upstream-delay, downstream-delay, jitter or bandwidth' ;;
    esac
    for iface in to-hq to-br; do
        local effective=$delay
        if [[ $desired == upstream-delay && $iface == to-hq || $desired == downstream-delay && $iface == to-br ]]; then
            effective=160ms
        fi
        local -a spec=(delay "$effective" "${extras[@]}" loss "$loss" limit 1000)
        [[ $desired != bandwidth ]] || spec+=(rate 2mbit)
        # Netem change retains optional fields (e.g. rate) when they are omitted.
        # Alternating handles causes the kernel to install a fresh queue every time.
        local handle=70:
        if [[ $(run "mvq-isp-$path" tc qdisc show dev "$iface") == "qdisc netem 70:"* ]]; then handle=71:; fi
        run "mvq-isp-$path" tc qdisc replace dev "$iface" root handle "$handle" netem "${spec[@]}"
    done
    printf '%s\n' "$desired" >"$state/wan-$path"
}

shape() {
    local router=$1 iface=$2 rate=$3 standard=$(($3 - 2)) port pref=100 key protocol
    run "$router" tc qdisc replace dev "$iface" root handle 1: htb default 30 r2q 100
    run "$router" tc class replace dev "$iface" parent 1: classid 1:1 htb rate "${rate}mbit" burst 12kb
    run "$router" tc class replace dev "$iface" parent 1:1 classid 1:10 htb rate 1mbit ceil "${rate}mbit" prio 0
    run "$router" tc class replace dev "$iface" parent 1:1 classid 1:20 htb rate 1mbit ceil "${rate}mbit" prio 1
    run "$router" tc class replace dev "$iface" parent 1:1 classid 1:30 htb rate "${standard}mbit" ceil "${rate}mbit" prio 2
    run "$router" tc qdisc replace dev "$iface" parent 1:10 handle 10: pfifo limit 128
    run "$router" tc qdisc replace dev "$iface" parent 1:20 handle 20: pfifo limit 128
    run "$router" tc qdisc replace dev "$iface" parent 1:30 handle 30: pfifo limit 128
    # Routing and BFD keep the same protection in both A/B QoS modes.
    for key in src_port dst_port; do
        for port in 179 3784 3785; do
            if [[ $port == 179 ]]; then protocol=tcp; else protocol=udp; fi
            run "$router" tc filter add dev "$iface" parent 1: protocol ip pref "$pref" \
                flower ip_proto "$protocol" "$key" "$port" classid 1:10
            ((pref += 1))
        done
    done
    run "$router" tc filter add dev "$iface" parent 1: protocol ip pref 106 \
        flower ip_proto icmp classid 1:10
}

qos_mode() {
    local mode=$1 router iface
    [[ $mode == on || $mode == off ]] || die 'qos mode must be on or off'
    for router in "${routers[@]}"; do
        for iface in wg-a wg-b; do
            run "$router" tc filter del dev "$iface" parent 1: protocol ip pref 120 2>/dev/null || true
            run "$router" tc filter del dev "$iface" parent 1: protocol ip pref 121 2>/dev/null || true
            run "$router" tc filter del dev "$iface" parent 1: protocol ip pref 122 2>/dev/null || true
            run "$router" tc filter del dev "$iface" parent 1: protocol ip pref 123 2>/dev/null || true
            if [[ $mode == on ]]; then
                run "$router" tc filter add dev "$iface" parent 1: protocol ip pref 120 \
                    flower ip_proto tcp dst_port 8443 classid 1:20
                run "$router" tc filter add dev "$iface" parent 1: protocol ip pref 121 \
                    flower ip_proto tcp src_port 8443 classid 1:20
                run "$router" tc filter add dev "$iface" parent 1: protocol ip pref 122 \
                    flower ip_proto tcp dst_port 8446 classid 1:20
                run "$router" tc filter add dev "$iface" parent 1: protocol ip pref 123 \
                    flower ip_proto tcp src_port 8446 classid 1:20
            fi
        done
    done
    printf '%s\n' "$mode" >"$state/qos"
}

firewall() {
    run mvq-br nft -f - <<'NFT'
table inet mvq {
    counter denied_camera {}
    counter denied_san {}
    counter denied_other {}
    counter denied_operator {}
    chain ingress {
        type filter hook prerouting priority filter; policy accept;
        iifname "lan.30" ip daddr { 10.20.10.0/24, 10.10.10.0/24 } counter name denied_camera drop
        iifname "lan.30" tcp dport 3260 counter name denied_san drop
    }
    chain input {
        type filter hook input priority filter; policy drop;
        iifname "lo" accept
        ct state established,related accept
        iifname { "wan-a", "wan-b" } udp dport { 51820, 51821 } accept
        iifname { "wg-a", "wg-b" } tcp dport 179 accept
        iifname { "wg-a", "wg-b" } udp dport { 3784, 3785 } accept
        iifname { "wg-a", "wg-b" } ip protocol icmp accept
    }
    chain forwarding {
        type filter hook forward priority filter; policy drop;
        ct state established,related accept
        iifname "lan.20" ip saddr 10.20.20.10 ip daddr 10.10.50.10 tcp dport { 8443, 8444 } accept
        iifname "lan.20" ip saddr 10.20.20.13 ip daddr 10.10.50.13 tcp dport 8446 accept
        iifname "lan.20" ip saddr 10.20.20.12 ip daddr 10.10.50.12 tcp dport 8448 accept
        iifname { "lan.40", "gw-transit" } ip saddr 10.20.40.10 ip daddr 10.20.20.10 tcp dport 8447 accept
        iifname { "lan.40", "gw-transit" } counter name denied_operator drop
        iifname "lan.20" ip saddr 10.20.20.11 ip daddr 10.10.50.11 tcp dport 8443 accept
        iifname "lan.20" ip saddr 10.20.20.12 ip daddr 10.10.50.12 tcp dport 8444 accept
        iifname "lan.30" ip saddr 10.20.30.10 ip daddr 10.10.50.10 tcp dport 8445 accept
        iifname "lan.30" ip saddr 10.20.30.10 ip daddr 10.10.50.11 tcp dport 8445 accept
        iifname "lan.30" ip saddr 10.20.30.10 ip daddr 10.10.50.11 tcp dport 8449 accept
        iifname "lan.30" counter name denied_other drop
    }
}
NFT
    run mvq-hq nft -f - <<'NFT'
table inet mvq {
    chain input {
        type filter hook input priority filter; policy drop;
        iifname "lo" accept
        ct state established,related accept
        iifname { "wan-a", "wan-b" } udp dport { 51820, 51821 } accept
        iifname { "wg-a", "wg-b" } tcp dport 179 accept
        iifname { "wg-a", "wg-b" } udp dport { 3784, 3785 } accept
        iifname { "wg-a", "wg-b" } ip protocol icmp accept
    }
    chain forwarding {
        type filter hook forward priority filter; policy drop;
        ct state established,related accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.20.10 ip daddr 10.10.50.10 tcp dport { 8443, 8444 } accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.20.13 ip daddr 10.10.50.13 tcp dport 8446 accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.20.12 ip daddr 10.10.50.12 tcp dport 8448 accept
        iifname "lan.30" ip saddr 10.10.30.10 ip daddr 10.10.50.13 tcp dport 8446 accept
        iifname "lan.30" ip saddr 10.10.30.10 ip daddr 10.10.50.12 tcp dport 8448 accept
        iifname "lan.30" ip saddr 10.10.30.10 ip daddr 10.10.50.11 tcp dport 8445 accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.20.11 ip daddr 10.10.50.11 tcp dport 8443 accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.20.12 ip daddr 10.10.50.12 tcp dport 8444 accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.30.10 ip daddr 10.10.50.10 tcp dport 8445 accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.30.10 ip daddr 10.10.50.11 tcp dport 8445 accept
        iifname { "wg-a", "wg-b" } ip saddr 10.20.30.10 ip daddr 10.10.50.11 tcp dport 8449 accept
        iifname "lan.20" ip saddr 10.10.20.10 ip daddr 10.10.50.10 tcp dport { 8443, 8444 } accept
        iifname "lan.20" ip saddr 10.10.20.10 ip daddr 10.10.50.11 tcp dport 8443 accept
        iifname "lan.20" ip saddr 10.10.20.10 ip daddr 10.10.50.12 tcp dport 8444 accept
    }
}
NFT
}

frr_start() {
    local router=$1 asn=$2 remote=$3 self=$4 peer=$5 local_prefix=$6 remote_prefix=$7
    local directory="/run/frr/$router" remote_qa= local_qa= remote_meta remote_image local_meta local_image remote_control local_control
    if [[ $router == mvq-br ]]; then local_qa=10.20.30.0/24; else remote_qa=10.20.30.0/24; fi
    if [[ $router == mvq-br ]]; then
        remote_meta=10.10.50.11/32; remote_image=10.10.50.12/32
        local_meta=10.20.20.11/32; local_image=10.20.20.12/32
    else
        remote_meta=10.20.20.11/32; remote_image=10.20.20.12/32
        local_meta=10.10.50.11/32; local_image=10.10.50.12/32
    fi
    local_control=${local_meta%.11/32}.13/32
    remote_control=${remote_meta%.11/32}.13/32
    install -d -o frr -g frr -m 0750 "$directory"
    cat >"$directory/zebra.conf" <<EOF
hostname $router
EOF
    cat >"$directory/bfdd.conf" <<EOF
hostname $router
bfd
 profile MVQ
  transmit-interval 200
  receive-interval 200
  detect-multiplier 3
 exit
 peer 10.255.1.$peer
  profile MVQ
  no shutdown
 exit
 peer 10.255.2.$peer
  profile MVQ
  no shutdown
 exit
EOF
    cat >"$directory/bgpd.conf" <<EOF
hostname $router
ip prefix-list MVQ-IN seq 10 permit $remote_prefix
${remote_qa:+ip prefix-list MVQ-IN seq 20 permit $remote_qa}
ip prefix-list MVQ-IN seq 30 permit $remote_meta
ip prefix-list MVQ-IN seq 40 permit $remote_image
ip prefix-list MVQ-IN seq 50 permit $remote_control
ip prefix-list MVQ-OUT seq 10 permit $local_prefix
${local_qa:+ip prefix-list MVQ-OUT seq 20 permit $local_qa}
ip prefix-list MVQ-OUT seq 30 permit $local_meta
ip prefix-list MVQ-OUT seq 40 permit $local_image
ip prefix-list MVQ-OUT seq 50 permit $local_control
ip prefix-list MVQ-META seq 10 permit $remote_meta
ip prefix-list MVQ-META seq 20 permit $remote_control
ip prefix-list MVQ-IMAGE seq 10 permit $remote_image
${remote_qa:+ip prefix-list MVQ-QUERY seq 10 permit $remote_qa}
route-map MVQ-MAIN permit 10
 match ip address prefix-list MVQ-META
 set local-preference 200
route-map MVQ-MAIN permit 20
 match ip address prefix-list MVQ-IMAGE
 set local-preference 200
${remote_qa:+route-map MVQ-MAIN permit 30
 match ip address prefix-list MVQ-QUERY
 set local-preference 200}
route-map MVQ-MAIN permit 100
 match ip address prefix-list MVQ-IN
 set local-preference 200
route-map MVQ-BACKUP permit 10
 match ip address prefix-list MVQ-META
 set local-preference 100
route-map MVQ-BACKUP permit 20
 match ip address prefix-list MVQ-IMAGE
 set local-preference 100
${remote_qa:+route-map MVQ-BACKUP permit 30
 match ip address prefix-list MVQ-QUERY
 set local-preference 100}
route-map MVQ-BACKUP permit 100
 match ip address prefix-list MVQ-IN
 set local-preference 100
router bgp $asn
 bgp router-id 10.255.1.$self
 bgp network import-check
 neighbor 10.255.1.$peer remote-as $remote
 neighbor 10.255.1.$peer bfd profile MVQ
 neighbor 10.255.1.$peer timers 3 9
 neighbor 10.255.2.$peer remote-as $remote
 neighbor 10.255.2.$peer bfd profile MVQ
 neighbor 10.255.2.$peer timers 3 9
 address-family ipv4 unicast
  network $local_prefix
${local_qa:+  network $local_qa}
  network $local_meta
  network $local_image
   network $local_control
  neighbor 10.255.1.$peer route-map MVQ-MAIN in
  neighbor 10.255.2.$peer route-map MVQ-BACKUP in
  neighbor 10.255.1.$peer prefix-list MVQ-OUT out
  neighbor 10.255.2.$peer prefix-list MVQ-OUT out
 exit-address-family
EOF
    chown frr:frr "$directory/"*.conf
    local daemon
    for daemon in zebra bfdd bgpd; do
        run "$router" "/usr/lib/frr/$daemon" -N "$router" -d -A 127.0.0.1 \
            -f "$directory/$daemon.conf" -i "$directory/$daemon.pid" --log "file:$directory/$daemon.log" 9>&-
    done
}

policy_running() {
    local pid
    [[ -s $state/policy.pid ]] || return 1
    read -r pid <"$state/policy.pid"
    [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] || return 1
    (tr '\0' '\n' <"/proc/$pid/cmdline") 2>/dev/null | grep -Fxq -- "$scripts/wan_policy.py"
}

policy_start() {
    local attempt
    policy_running && return 0
    [[ -s $state/policy-mode ]] || printf '%s\n' static >"$state/policy-mode"
    local started_at
    started_at=$(date +%s)
    : >>"$state/policy.log"
    nohup setsid python3 "$scripts/wan_policy.py" --state-dir "$state" </dev/null >>"$state/policy.log" 2>&1 9>&- &
    printf '%s\n' "$!" >"$state/policy.pid"
    for attempt in {1..40}; do
        if [[ -s $state/policy.json ]] && policy_running && python3 -c \
            'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("updated_at",0) < float(sys.argv[2]))' \
            "$state/policy.json" "$started_at"; then return 0; fi
        sleep 0.1
    done
    die 'WAN policy controller did not publish startup status.'
}

policy_stop() {
    local pid attempt
    if policy_running; then
        read -r pid <"$state/policy.pid"
        kill "$pid" 2>/dev/null || true
        for attempt in {1..25}; do
            policy_running || break
            sleep 0.1
        done
        if policy_running; then kill -KILL "$pid" 2>/dev/null || true; fi
    fi
}

policy_set() {
    local mode=$1 attempt
    [[ $mode == static || $mode == adaptive || $mode == split || $mode == slo ]] || die 'policy must be static, adaptive, split or slo'
    policy_start
    printf '%s\n' "$mode" >"$state/policy-mode.tmp"
    mv -f "$state/policy-mode.tmp" "$state/policy-mode"
    for attempt in {1..40}; do
        if [[ -s $state/policy.json ]] && python3 -c \
            'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(d.get("mode") != sys.argv[2] or d.get("error") is not None)' \
            "$state/policy.json" "$mode"; then return 0; fi
        sleep 0.1
    done
    die 'WAN policy mode was not applied. Inspect policy-json and policy.log.'
}

policy_status() {
    policy_running && [[ -s $state/policy.json ]] || die 'WAN policy controller is not ready'
    cat "$state/policy.json"
}

network_down() {
    if [[ -e /run/mvq-gateway/owned ]]; then bash "$scripts/net_v3/gateway.sh" down; fi
    local ns pid attempt
    local -a pids
    if [[ -d $state ]]; then
        policy_stop
        for ns in "${namespaces[@]}"; do
            if exists "$ns"; then
                mapfile -t pids < <(ip netns pids "$ns")
                if ((${#pids[@]})); then
                    kill "${pids[@]}" 2>/dev/null || true
                    for attempt in {1..10}; do
                        [[ -z $(ip netns pids "$ns") ]] && break
                        sleep 0.1
                    done
                    while read -r pid; do
                        if [[ -n $pid ]]; then kill -KILL "$pid" 2>/dev/null || true; fi
                    done < <(ip netns pids "$ns")
                fi
                ip netns del "$ns"
            fi
        done
        if [[ -e $state/service-address-added && ! -e /run/mvq-service.owner ]]; then
            ip addr del 10.10.50.254/24 dev "$service_bridge" 2>/dev/null || true
        fi
        for ns in "${routers[@]}"; do
            rm -f "/run/frr/$ns/"{zebra,bfdd,bgpd}.{conf,pid,log,vty} "/run/frr/$ns/"{zserv.api,bfdd.sock}
            rmdir "/run/frr/$ns" 2>/dev/null || true
        done
        rm -f "$state/"{hq-a.key,hq-b.key,br-a.key,br-b.key,wan-a,wan-b,qos,ready,service-address-added}
        rm -f "$state/"{policy.json,policy.json.tmp,policy-events.jsonl,policy-mode,policy-mode.tmp,policy.log,policy.pid}
        rmdir "$state"
    fi
    if [[ -e /run/mvq-service.owner ]]; then
        if [[ -d /sys/class/net/$service_bridge/brif ]] &&
            [[ -z $(ls -A "/sys/class/net/$service_bridge/brif") ]]; then
            ip link del "$service_bridge"
            rm -f /run/mvq-service.owner
        elif ! ip link show "$service_bridge" >/dev/null 2>&1; then
            rm -f /run/mvq-service.owner
        fi
    fi
}

network_up() {
    local command ns attempt
    if ready; then
        policy_start
        return
    fi
    if [[ -d $state ]]; then network_down; fi
    for command in ip bridge tc wg nft vtysh python3 ping; do
        command -v "$command" >/dev/null || die "Missing dependency: $command (see README)"
    done
    for ns in "${namespaces[@]}"; do
        if exists "$ns"; then die "Namespace already exists: $ns"; fi
    done
    mkdir -m 0700 "$state"
    trap 'rc=$?; network_down; exit "$rc"' ERR
    for ns in "${namespaces[@]}"; do
        ip netns add "$ns"
        nip "$ns" link set lo up
    done
    for ns in "${routers[@]}"; do
        run "$ns" sysctl -qw net.ipv4.ip_forward=1 net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.default.rp_filter=0
        # Same-VLAN forwarding stays at L2 even on hosts with br_netfilter loaded.
        if run "$ns" test -f /proc/sys/net/bridge/bridge-nf-call-iptables; then
            run "$ns" sysctl -qw net.bridge.bridge-nf-call-iptables=0 net.bridge.bridge-nf-call-ip6tables=0
        fi
    done
    make_lan mvq-br 20 mvq-edge mvq-camera mvq-qa
    make_lan mvq-hq 10 mvq-hqedge mvq-hqcam
    make_service
    make_wan a 192.0.2 1 51820
    make_wan b 198.51.100 2 51821
    wan_fault a up
    wan_fault b up
    for ns in "${routers[@]}"; do
        shape "$ns" wg-a 20
        shape "$ns" wg-b 5
    done
    qos_mode on
    firewall
    frr_start mvq-hq 65010 65020 1 2 10.10.50.0/24 10.20.20.0/24
    frr_start mvq-br 65020 65010 2 1 10.20.20.0/24 10.10.50.0/24
    touch "$state/ready"
    for attempt in {1..25}; do
        if nip mvq-br route show 10.10.50.0/24 | grep -Fq 'dev wg-a'; then break; fi
        sleep 1
    done
    trap - ERR
    if ! nip mvq-br route show 10.10.50.0/24 | grep -Fq 'dev wg-a'; then
        die 'Network initialized but WAN did not converge. Inspect status and FRR logs before down.'
    fi
    policy_start
}

status_json() {
    python3 - "$state" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

state = Path(sys.argv[1])

def call(*argv):
    return subprocess.run(argv, capture_output=True, check=True, text=True, timeout=3).stdout

def ns(*argv):
    return call('ip', 'netns', 'exec', 'mvq-br', *argv)

route = json.loads(ns('ip', '-j', 'route', 'show', '10.10.50.0/24'))
device = route[0].get('dev') if route else None
active_path = {'wg-a': 'a', 'wg-b': 'b'}.get(device)
peers = json.loads(ns('vtysh', '-N', 'mvq-br', '-c', 'show bfd peers json'))
bgp = json.loads(ns('vtysh', '-N', 'mvq-br', '-c', 'show bgp ipv4 unicast summary json'))
bgp_peers = bgp.get('ipv4Unicast', bgp).get('peers', {})
nftables = json.loads(ns('nft', '-j', 'list', 'counters', 'table', 'inet', 'mvq'))
counters = {row['counter']['name'].removeprefix('denied_'): row['counter']['packets']
            for row in nftables['nftables'] if 'counter' in row}
paths = {}
for path, overlay in [('a', 1), ('b', 2)]:
    address = f'10.255.{overlay}.1'
    port = json.loads(ns('ip', '-j', 'link', 'show', f'wan-{path}'))[0]
    handshake = ns('wg', 'show', f'wg-{path}', 'latest-handshakes').strip().split('\t')[-1]
    paths[path] = {
        'physical_up': 'LOWER_UP' in port['flags'],
        'provider_state': (state / f'wan-{path}').read_text().strip(),
        'bfd': next((item.get('status', 'unknown') for item in peers if item.get('peer') == address), 'unknown'),
        'bgp': bgp_peers.get(address, {}).get('state', 'unknown'),
        'latest_handshake': int(handshake) if handshake else 0,
    }
print(json.dumps({'active_path': active_path, 'paths': paths, 'qa_denied': counters,
                  'qos': (state / 'qos').read_text().strip()}))
PY
}

((EUID == 0)) || die 'Run with sudo in the WSL Ubuntu distribution.'
exec 9>/run/lock/mvq-network.lock
flock -x 9
case "${1-}" in
    up) network_up ;;
    down) network_down ;;
    status-json) ready || die 'Lab is down'; status_json ;;
    status) ready || die 'Lab is down'; status_json | python3 -m json.tool ;;
    wan) [[ $# == 3 ]] && ready || die 'Usage: network.sh wan a|b up|down|degraded|lossy (lab must be up)'; wan_fault "$2" "$3" ;;
    qos) [[ $# == 2 ]] && ready || die 'Usage: network.sh qos on|off (lab must be up)'; qos_mode "$2" ;;
    policy) [[ $# == 2 ]] && ready || die 'Usage: network.sh policy static|adaptive|split (lab must be up)'; policy_set "$2" ;;
    policy-json) ready || die 'Lab is down'; policy_status ;;
    restart-controller) ready || die 'Lab is down'; policy_stop; policy_start ;;
    *) die 'Usage: network.sh up|down|status|status-json|wan a|b up|down|degraded|lossy|qos on|off|policy static|adaptive|split|policy-json' ;;
esac
