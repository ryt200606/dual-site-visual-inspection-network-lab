#!/usr/bin/env bash
set -Eeuo pipefail
if [[ ${1:-} != --locked ]]; then
    exec flock --timeout 120 --close /run/lock/mvq-operations-v3.lock bash "${BASH_SOURCE[0]}" --locked "$@"
fi
shift
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
src=$PWD/operations
runtime=/var/tmp/mvq-course-demo
state=$runtime/operations-v3
edge_python=${MVQ_EDGE_PYTHON:-/usr/bin/python3}
model=${MVQ_MODEL_DIR:-$PWD/evidence/v3/vision}
cmd() { python3 "$src/service.py" "$@"; }
guest() { bash storage.sh ssh app -- "$@"; }
health() {
    ip netns exec "$1" curl --noproxy '*' --cacert "$runtime/tls.crt" --connect-timeout 1 --max-time 2 -fsS "https://$2/health"
}
keys() {
    umask 077
    install -d -m 0700 "$state"
    [[ -s $state/full.json ]] || cmd init-keys --keys "$state/full.json"
    for spec in 'hq hq' 'operator-b operator:B' 'qa qa' 'edge-b edge:B'; do
        read -r file ident <<<"$spec"
        if [[ ! -s $state/$file.json ]]; then
            cmd export-keys --keys "$state/full.json" --out "$state/$file.json" --identity "$ident"
        fi
    done
    [[ -s $state/hq-verify.json ]] || cmd export-keys --keys "$state/full.json" --out "$state/hq-verify.json" --server \
        --identity hq --identity qa --identity edge:A --identity edge:B
    [[ -s $state/edge-verify.json ]] || cmd export-keys --keys "$state/full.json" --out "$state/edge-verify.json" --server \
        --identity operator:B --identity qa
}
stop_local() {
    local name=$1 pid
    if [[ -s $state/$name.pid ]]; then
        read -r pid <"$state/$name.pid"
        if [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] &&
           grep -Fzxq "$src/service.py" "/proc/$pid/cmdline"; then
            kill "$pid" 2>/dev/null || true
            for attempt in {1..30}; do [[ ! -r /proc/$pid/cmdline ]] && break; sleep 0.1; done
            if [[ -r /proc/$pid/cmdline ]] && grep -Fzxq "$src/service.py" "/proc/$pid/cmdline"; then
                echo "Owned process $name did not stop." >&2
                return 1
            fi
        fi
        rm -f "$state/$name.pid"
    fi
}
stop() {
    if [[ -e $state/site-a/owned ]]; then bash net_v3/site_a.sh down; fi
    stop_local sync
    stop_local edge
    guest 'for unit in mvq-ops-control mvq-ops-image mvq-ops-read; do
        load=$(systemctl show -p LoadState --value "$unit.service") || exit 1
        if [ "$load" != not-found ]; then sudo systemctl stop "$unit.service" || exit 1; fi
        if systemctl is-active --quiet "$unit.service"; then echo "Writer $unit remains active" >&2; exit 1; fi
    done'
}
up() {
    [[ -e /run/netns/mvq-operator ]] || { echo 'Start the v3 LAN using lab.sh up first.' >&2; return 1; }
    keys
    [[ -x $edge_python && -e $runtime/tls.crt ]] || { echo 'Missing Python runtime or lab certificate.' >&2; return 1; }
    guest 'mountpoint -q /srv/mvq/archive && mountpoint -q /srv/mvq/backup && sudo install -d -m 0700 /srv/mvq/archive/ops-v3 /srv/mvq/backup/ops-v3'
    local a_was_online=0
    [[ ! -e $state/site-a/owned ]] || a_was_online=1
    local -a modules=(service.py store.py actions.py reconcile.py camera_outbox.py)
    local manifest=$state/release.sha256 name source stage digest
    : >"$manifest"
    for name in "${modules[@]}" verify.json deploy_guest.py; do
        case $name in
            verify.json) source=$state/hq-verify.json ;;
            deploy_guest.py) source=$PWD/net_v3/deploy_guest.py ;;
            *) source=$src/$name ;;
        esac
        digest=$(sha256sum "$source" | cut -d' ' -f1)
        printf '%s  %s\n' "$digest" "$name" >>"$manifest"
    done
    stage=/home/mvqlab/mvq-releases/$(sha256sum "$manifest" | cut -d' ' -f1)
    guest "install -d -m 0700 $stage"
    for name in "${modules[@]}"; do bash storage.sh put app "$src/$name" "$stage/$name"; done
    bash storage.sh put app "$state/hq-verify.json" "$stage/verify.json"
    bash storage.sh put app "$PWD/net_v3/deploy_guest.py" "$stage/deploy_guest.py"
    bash storage.sh put app "$manifest" "$stage/SHA256SUMS"
    guest "cd $stage && sha256sum -c --status SHA256SUMS && python3 -B service.py --help >/dev/null"
    stop
    guest "sudo python3 -B $stage/deploy_guest.py --stage $stage" | tee "$state/last-deploy.json"
    local common='--role hq --db /srv/mvq/archive/ops-v3/hq.sqlite --legacy-db /srv/mvq/archive/quality.sqlite --keys /opt/mvq/operations/verify.json --fence /srv/mvq/backup/ops-v3/authority.sqlite --writer primary --cert /opt/mvq/tls.crt --key /opt/mvq/tls.key'
    guest "sudo systemd-run --quiet --collect --unit mvq-ops-control --property=Restart=on-failure /usr/bin/python3 /opt/mvq/operations/service.py serve $common --plane control --bind 10.10.50.13 --port 8446"
    guest "sudo systemd-run --quiet --collect --unit mvq-ops-image --property=Restart=on-failure /usr/bin/python3 /opt/mvq/operations/service.py serve $common --plane image --bind 10.10.50.12 --port 8448"
    guest "sudo systemd-run --quiet --collect --unit mvq-ops-read --property=Restart=on-failure /usr/bin/python3 /opt/mvq/operations/service.py serve $common --plane readonly --bind 10.10.50.11 --port 8449"
    local -a predictor=(--model-dir "$model")
    [[ ${MVQ_FIXTURE_ONLY:-0} != 1 ]] || predictor=(--predictor-fixture)
    nohup setsid ip netns exec mvq-edge "$edge_python" "$src/service.py" serve --role edge --site B \
        --bind 10.20.20.10 --port 8447 --db "$state/edge-b.sqlite" --keys "$state/edge-verify.json" \
        --cert "$runtime/tls.crt" --key "$runtime/tls.key" "${predictor[@]}" </dev/null >>"$state/edge.log" 2>&1 &
    echo $! >"$state/edge.pid"
    nohup setsid ip netns exec mvq-edge /usr/bin/python3 "$src/service.py" sync --watch --site B \
        --edge-db "$state/edge-b.sqlite" --keys "$state/edge-b.json" --hq-url https://10.10.50.13:8446 \
        --source 10.20.20.13 --image-url https://10.10.50.12:8448 --image-source 10.20.20.12 \
        --ca "$runtime/tls.crt" </dev/null >>"$state/sync.log" 2>&1 &
    echo $! >"$state/sync.pid"
    for attempt in {1..20}; do
        if health mvq-supervisor 10.10.50.13:8446 >/dev/null 2>&1 && health mvq-operator 10.20.20.10:8447 >/dev/null 2>&1 && health mvq-qa 10.10.50.11:8449 >/dev/null 2>&1; then
            if ((a_was_online)); then bash net_v3/site_a.sh up; fi
            echo 'HQ supervisor and branch operator reached their respective HTTPS services.'
            return
        fi
        sleep 0.3
    done
    guest 'sudo journalctl -n 12 --no-pager -u mvq-ops-control -u mvq-ops-image'
    tail -12 "$state/edge.log"
    return 1
}
case "${1:-status}" in
    up) up ;;
    down) stop ;;
    status) health mvq-supervisor 10.10.50.13:8446; health mvq-operator 10.20.20.10:8447 ;;
    backup) guest 'sudo python3 /opt/mvq/operations/service.py backup --db /srv/mvq/archive/ops-v3/hq.sqlite --out /srv/mvq/backup/ops-v3/snapshot.sqlite --fence /srv/mvq/backup/ops-v3/authority.sqlite --writer primary' ;;
    *) echo 'Usage: lab.sh operations up|down|status|backup' >&2; exit 2 ;;
esac
