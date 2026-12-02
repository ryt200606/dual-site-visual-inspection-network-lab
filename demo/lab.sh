#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
demo_dir=$PWD
state=/var/tmp/mvq-course-demo
export MVQ_STATE="$state"

if [[ $EUID -ne 0 ]]; then
    echo 'Run with sudo inside WSL Ubuntu 24.04.' >&2
    exit 1
fi

wait_https() {
    local port=$1 host=${2:-10.10.50.10}
    for (( attempt=0; attempt<40; attempt++ )); do
        if curl --noproxy '*' -fsS --connect-timeout 1 --max-time 2 --cacert "$state/tls.crt" \
            "https://$host:$port/health" >/dev/null; then
            return
        fi
        sleep .25
    done
    return 1
}

stop_process() {
    local pidfile=$1
    local pid
    if [[ -s $pidfile ]]; then
        read -r pid < "$pidfile"
        if (tr '\0' '\n' < "/proc/$pid/cmdline") 2>/dev/null | grep -Fxq "$2"; then
            kill "$pid" 2>/dev/null || true
        fi
        rm -f -- "$pidfile"
    fi
}

stop() {
    if [[ -f $state/operations-v3/edge.pid ]]; then bash net_v3/operations.sh down; fi
    if [[ -f /run/mvq-gateway/owned ]]; then bash net_v3/gateway.sh down; fi
    stop_process "$state/branch.pid" "$demo_dir/quality.py"
    stop_process "$state/hq.pid" "$demo_dir/quality.py"
    stop_process "$state/dashboard.pid" "$demo_dir/dashboard.py"
    bash storage.sh down
    bash network.sh down
}

with_fault_event() {
    local layer=$1 path=$2 target=$3
    if [[ $layer == WAN ]]; then bash network.sh wan "$path" "$target"; else bash storage.sh path "$path" "$target"; fi
    python3 - "$layer" "$path" "$target" <<'PY'
import sys
from acceptance import mark
layer, path, target = sys.argv[1:]
mark(f"现场操作：{layer} {path.upper()} {'恢复' if target == 'up' else '故障注入'}")
PY
}

start_edge() {
    local ns=$1 site=$2 ip=$3 lane=$4
    local -a endpoints=()
    if [[ $site == B ]]; then
        endpoints=(--metadata-archive 10.10.50.11 --image-archive 10.10.50.12
                   --metadata-source 10.20.20.11 --image-source 10.20.20.12)
    fi
    nohup setsid ip netns exec "$ns" python3 "$demo_dir/quality.py" edge \
        --site "$site" --bind "$ip" --db "$state/$lane.sqlite" \
        --cert "$state/tls.crt" --token "$state/upload.token" "${endpoints[@]}" \
        </dev/null >> "$state/$lane.jsonl" 2>&1 &
    printf '%s\n' "$!" > "$state/$lane.pid"
}

set_control() {
    local option=$1 mode=${2:-} file
    case "$option:$mode" in
        image-policy:fixed|image-policy:adaptive|image-policy:constant) file=branch.policy.json ;;
        scheduler:fifo|scheduler:weighted) file=branch.scheduler.json ;;
        transport:legacy|transport:persistent|transport:batch) file=branch.transport.json ;;
        *) echo 'Usage: lab.sh image-policy fixed|adaptive|constant, or lab.sh scheduler fifo|weighted' >&2; return 2 ;;
    esac
    install -d -m 0700 "$state"
    local temp
    temp=$(mktemp "$state/$file.XXXXXX")
    printf '{"mode":"%s"}\n' "$mode" > "$temp"
    mv -f -- "$temp" "$state/$file"
}

outbox_status() {
    python3 "$demo_dir/quality.py" outbox --db "$state/branch.sqlite"
}

restart_edge() {
    local pid=
    if [[ -s $state/branch.pid ]]; then read -r pid < "$state/branch.pid"; fi
    stop_process "$state/branch.pid" "$demo_dir/quality.py"
    for (( attempt=0; attempt<40; attempt++ )); do
        [[ -z $pid || ! -r /proc/$pid/cmdline ]] && break
        if ! (tr '\0' '\n' < "/proc/$pid/cmdline") 2>/dev/null | grep -Fxq "$demo_dir/quality.py"; then break; fi
        sleep .1
    done
    start_edge mvq-edge B 10.20.10.20 branch
    local endpoint='10.20.10.20:8090'
    for (( attempt=0; attempt<60; attempt++ )); do
        if ip netns exec mvq-edge ss -H -ltn "src $endpoint" | grep -Fq "$endpoint"; then return 0; fi
        sleep .2
    done
    printf 'Restarted edge did not bind %s\n' "$endpoint" >&2
    tail -5 "$state/branch.jsonl" >&2
    return 1
}

start_dashboard() {
    nohup setsid python3 "$demo_dir/dashboard.py" </dev/null >> "$state/dashboard.log" 2>&1 &
    printf '%s\n' "$!" > "$state/dashboard.pid"
}

restart_dashboard() {
    stop_process "$state/dashboard.pid" "$demo_dir/dashboard.py"
    for (( attempt=0; attempt<40; attempt++ )); do
        [[ -z $(ss -H -ltn 'sport = :8765') ]] && break
        sleep .1
    done
    [[ -z $(ss -H -ltn 'sport = :8765') ]] || { echo "Dashboard port still in use." >&2; return 1; }
    start_dashboard
    for (( attempt=0; attempt<30; attempt++ )); do
        curl --noproxy '*' -fsS --max-time 1 http://127.0.0.1:8765/ >/dev/null 2>&1 && return
        sleep .2
    done
    tail -5 "$state/dashboard.log" >&2
    return 1
}

start() {
    install -d -m 0700 "$state"
    if [[ -s $state/dashboard.pid ]] &&
        (tr '\0' '\n' < "/proc/$(cat "$state/dashboard.pid")/cmdline") 2>/dev/null | grep -Fxq "$demo_dir/dashboard.py"; then
        echo 'Demo already started. Run status, or down then up.'
        return
    fi
    umask 077
    if [[ ! -s $state/tls.key ]] || ! openssl x509 -in "$state/tls.crt" -checkend 86400 -noout >/dev/null 2>&1 ||
        ! openssl verify -CAfile "$state/tls.crt" -verify_ip 10.10.50.11 "$state/tls.crt" >/dev/null 2>&1 ||
        ! openssl verify -CAfile "$state/tls.crt" -verify_ip 10.10.50.13 "$state/tls.crt" >/dev/null 2>&1 ||
        ! openssl verify -CAfile "$state/tls.crt" -verify_ip 10.20.20.10 "$state/tls.crt" >/dev/null 2>&1; then
        openssl req -x509 -newkey rsa:2048 -sha256 -days 365 -nodes -subj '/CN=MVQ archive lab' \
            -addext 'subjectAltName=IP:10.10.50.10,IP:10.10.50.11,IP:10.10.50.12,IP:10.10.50.13,IP:10.20.20.10' \
            -keyout "$state/tls.key" -out "$state/tls.crt" 2>/dev/null
    fi
    if [[ ! -s $state/upload.token ]]; then
        openssl rand -hex 24 > "$state/upload.token"
    fi
    bash network.sh up
    bash storage.sh up
    bash storage.sh ssh app -- 'sudo bash -s -- app business-vips' < "$demo_dir/storage-guest.sh"
    bash storage.sh ssh app -- 'sudo install -d -m 0755 /opt/mvq'
    for file in quality.py tls.crt tls.key upload.token; do
        src=$state/$file
        if [[ $file == quality.py ]]; then src=$demo_dir/$file; fi
        bash storage.sh put app "$src" "/tmp/mvq-$file"
        bash storage.sh ssh app -- "sudo install -m 0600 /tmp/mvq-$file /opt/mvq/$file && rm -f /tmp/mvq-$file"
    done
    bash storage.sh ssh app -- 'sudo systemctl stop mvq-archive 2>/dev/null || true'
    bash storage.sh ssh app -- 'mountpoint -q /srv/mvq/archive && mountpoint -q /srv/mvq/backup && sudo systemd-run --unit=mvq-archive --collect --property=Restart=on-failure /usr/bin/python3 /opt/mvq/quality.py archive --metadata-bind 10.10.50.11 --image-bind 10.10.50.12 --db /srv/mvq/archive/quality.sqlite --cert /opt/mvq/tls.crt --key /opt/mvq/tls.key --token /opt/mvq/upload.token'
    wait_https 8445
    wait_https 8445 10.10.50.11
    wait_https 8444 10.10.50.12
    start_edge mvq-edge B 10.20.10.20 branch
    start_edge mvq-hqedge A 10.10.10.20 hq
    start_dashboard
    for (( attempt=0; attempt<20; attempt++ )); do
        if curl --noproxy '*' -fsS http://127.0.0.1:8765/ >/dev/null 2>&1 &&
            ip netns exec mvq-camera curl --noproxy '*' -fsS http://10.20.10.20:8090/health >/dev/null 2>&1 &&
            ip netns exec mvq-hqcam curl --noproxy '*' -fsS http://10.10.10.20:8090/health >/dev/null 2>&1; then
            echo 'Dashboard: http://localhost:8765'
            return
        fi
        sleep .25
    done
    return 1
}

case ${1:-} in
    up) start ;;
    down) stop ;;
    status)
        bash network.sh status
        bash storage.sh status
        curl --noproxy '*' -fsS --max-time 2 http://127.0.0.1:8765/api/state
        printf '\n'
        ;;
    sample|verify|record-demo|compare-replay) python3 acceptance.py "$@" ;;
    verify-upgrade|record-upgrade) python3 verify_upgrade.py "$@" ;;
    verify-split) shift; python3 verify_split.py "$@" ;;
    record-split) shift; python3 verify_split.py "$@" --suite demo --dataset kolektorsdd ;;
    wan) with_fault_event WAN "${2:?missing path}" "${3:?missing state}" ;;
    qos) bash network.sh "$@" ;;
    policy) bash network.sh "$@" ;;
    image-policy|scheduler|transport) set_control "$@" ;;
    gateway) shift; bash net_v3/gateway.sh "$@" ;;
    operations) shift; bash net_v3/operations.sh "$@" ;;
    outbox) outbox_status ;;
    restart-edge) restart_edge ;;
    restart-dashboard) restart_dashboard ;;
    san) with_fault_event SAN "${2:?missing path}" "${3:?missing state}" ;;
    *) echo 'Usage: sudo bash lab.sh up|down|status|sample|verify|verify-upgrade|verify-split|record-demo|record-upgrade|record-split|compare-replay|wan a|b up|down|degraded|lossy|san a|b up|down|qos on|off|policy static|adaptive|split|image-policy fixed|adaptive|constant|scheduler fifo|weighted|outbox|restart-edge' >&2; exit 2 ;;
esac
