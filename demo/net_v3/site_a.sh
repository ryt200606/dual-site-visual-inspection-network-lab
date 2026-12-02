#!/usr/bin/env bash
# Optional second production workstation; its runtime is independent from branch B.
set -Eeuo pipefail
if [[ ${1:-} != --locked ]]; then
    exec flock --timeout 60 --close /run/lock/mvq-operations-site-a.lock bash "${BASH_SOURCE[0]}" --locked "$@"
fi
shift
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
demo=$PWD
service=$demo/operations/service.py
root=/var/tmp/mvq-course-demo
keys=$root/operations-v3
state=$keys/site-a
operator=mvq-operator-a
router=mvq-hq
edge=mvq-hqedge
python=${MVQ_EDGE_PYTHON:-/var/cache/mvq-v3-vision/bin/python}
model=${MVQ_MODEL_DIR:-$demo/evidence/v3/vision}
die() { echo "$*" >&2; exit 1; }
control() { /usr/bin/python3 "$service" "$@"; }

stop_pid() {
    local file="$state/$1.pid" pid
    if [[ -f $file ]]; then
        read -r pid <"$file"
        if [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] && grep -Fzxq "$service" "/proc/$pid/cmdline"; then
            kill "$pid" 2>/dev/null || true
            for _ in {1..30}; do [[ -r /proc/$pid/cmdline ]] || break; sleep .1; done
        fi
        rm -f "$file"
    fi
}

rule_handles() {
    ip netns exec "$router" nft -a -j list chain inet mvq forwarding |
        python3 -c 'import json,sys; print(" ".join(str(r["handle"]) for x in json.load(sys.stdin)["nftables"] if (r:=x.get("rule")) and r.get("comment","").startswith("mvq-ops-site-a:")))'
}

down() {
    [[ -e $state/owned ]] || return 0
    stop_pid sync
    stop_pid edge
    if [[ -e /run/netns/$router ]]; then
        for handle in $(rule_handles); do ip netns exec "$router" nft delete rule inet mvq forwarding handle "$handle"; done
    fi
    if [[ -e /run/netns/$operator ]]; then ip netns del "$operator"; fi
    rm -f "$state/owned"
}

add_rule() {
    local label=$1 iface=$2 address=$3 destination=$4 port=$5
    printf 'add rule inet mvq forwarding iifname "%s" ip saddr %s ip daddr %s tcp dport %s counter accept comment "mvq-ops-site-a:%s"\n' \
        "$iface" "$address" "$destination" "$port" "$label" | ip netns exec "$router" nft -f -
}

healthy() {
    ip netns exec "$operator" curl --noproxy '*' --cacert "$state/edge.crt" --max-time 2 -fsS https://10.10.20.10:8447/health
}
up() {
    [[ -s $keys/full.json && -s $root/tls.crt && -x $python ]] || die 'Start the base operations service and install the edge inference runtime.'
    [[ -d $model ]] || die "Missing inference model directory: $model"
    if [[ -f $state/owned ]]; then down; fi
    [[ ! -e /run/netns/$operator ]] || die "Unowned namespace $operator exists."
    ip -n "$router" link show p-ops-a >/dev/null 2>&1 && die 'Unowned access port p-ops-a exists.'
    ip -n "$router" address show dev lan.40 | grep -Fq '10.10.40.1/24' || die 'HQ VLAN 40 must exist.'
    # A Linux bridge with an automatic MAC may adopt the address of a newly added
    # port. Pin the existing router identity so old VLAN hosts keep a valid gateway.
    local bridge_mac
    bridge_mac=$(ip -n "$router" -j link show lan | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["address"])')
    ip -n "$router" link set dev lan address "$bridge_mac"
    for endpoint in 'mvq-supervisor 10.10.30.1' 'mvq-hqedge 10.10.20.1' 'mvq-hqcam 10.10.10.1'; do
        read -r ns gw <<<"$endpoint"
        if [[ -e /run/netns/$ns ]]; then
            ip -n "$ns" neigh flush to "$gw" dev eth0 >/dev/null
        fi
    done
    umask 077
    mkdir -p "$state"
    touch "$state/owned"
    trap 'rc=$?; down; exit "$rc"' ERR
    [[ -e $state/operator.json ]] || control export-keys --keys "$keys/full.json" --out "$state/operator.json" --identity operator:A
    [[ -e $state/agent.json ]] || control export-keys --keys "$keys/full.json" --out "$state/agent.json" --identity edge:A
    [[ -e $state/verify.json ]] || control export-keys --keys "$keys/full.json" --out "$state/verify.json" --server --identity operator:A
    if [[ ! -e $state/edge.key ]] || ! openssl verify -CAfile "$state/edge.crt" -verify_ip 10.10.20.10 "$state/edge.crt" >/dev/null 2>&1; then
        openssl req -x509 -newkey rsa:2048 -nodes -days 365 -sha256 -subj '/CN=MVQ site A edge' \
            -addext 'subjectAltName=IP:10.10.20.10' -keyout "$state/edge.key" -out "$state/edge.crt" 2>/dev/null
    fi
    ip netns add "$operator"
    ip -n "$router" link add p-ops-a type veth peer name eth0 netns "$operator"
    ip -n "$router" link set p-ops-a master lan up
    ip netns exec "$router" bridge vlan add dev p-ops-a vid 40 pvid untagged
    ip -n "$operator" link set lo up
    ip -n "$operator" link set eth0 up
    ip -n "$operator" addr add 10.10.40.10/24 dev eth0
    ip -n "$operator" route add default via 10.10.40.1
    add_rule capture lan.40 10.10.40.10 10.10.20.10 8447
    add_rule sync lan.20 10.10.20.10 10.10.50.13 8446
    add_rule image lan.20 10.10.20.10 10.10.50.12 8448
    nohup setsid ip netns exec "$edge" "$python" "$service" serve --role edge --site A --bind 10.10.20.10 \
        --port 8447 --keys "$state/verify.json" --db "$state/edge.sqlite" --cert "$state/edge.crt" --key "$state/edge.key" \
        --model-dir "$model" </dev/null >>"$state/edge.log" 2>&1 8>&- &
    echo $! >"$state/edge.pid"
    nohup setsid ip netns exec "$edge" /usr/bin/python3 "$service" sync --watch --site A --edge-db "$state/edge.sqlite" \
        --hq-url https://10.10.50.13:8446 --image-url https://10.10.50.12:8448 --keys "$state/agent.json" \
        --source 10.10.20.10 --image-source 10.10.20.10 --ca "$root/tls.crt" </dev/null >>"$state/sync.log" 2>&1 8>&- &
    echo $! >"$state/sync.pid"
    for _ in {1..25}; do
        if healthy >/dev/null 2>&1; then
            echo "Site A online: $operator -> 10.10.20.10:8447 -> HQ control and image services."
            trap - ERR
            return
        fi
        sleep .3
    done
    tail -10 "$state/edge.log" >&2
    down
    die 'Site A workstation health check timed out.'
}

case "${1:-status}" in
    up) up ;;
    down) down ;;
    status) healthy ;;
    *) die 'Usage: bash net_v3/site_a.sh up|down|status' ;;
esac
