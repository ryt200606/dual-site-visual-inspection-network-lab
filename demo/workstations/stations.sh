#!/usr/bin/env bash
set -Eeuo pipefail
cd -- "$(dirname -- "$0")"
runtime=/var/tmp/mvq-course-demo
state="$runtime/operations-v3"
run_id=${2:-MVQWorkbench}
case "$run_id" in *[!a-zA-Z0-9_-]*) echo "Invalid run ID" >&2; exit 2;; esac
ports=(8871 8872 8873 8874)
roles=(branch hq observer branch)
labels=(branch hq observer branch-a)
sites=(B B B A)
identities=(operator:B hq qa operator:A)
files=(operator-b hq qa site-a/operator)
namespaces=(mvq-operator mvq-supervisor mvq-qa mvq-operator-a)
endpoints=(https://10.20.20.10:8447 https://10.10.50.13:8446 https://10.10.50.11:8449 https://10.10.20.10:8447)
authorities=("$runtime/tls.crt" "$runtime/tls.crt" "$runtime/tls.crt" "$state/site-a/edge.crt")

context() {
    curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:${ports[$1]}/context" |
        python3 -c 'import json,sys; x=json.load(sys.stdin); assert (x["role"],x["site"],x["namespace"])==tuple(sys.argv[1:4]); assert not sys.argv[4] or x["run_id"]==sys.argv[4]; print(x["namespace"],x["role"],x["site"],x["run_id"])' \
            "${roles[$1]}" "${sites[$1]}" "${namespaces[$1]}" "${2:-}"
}

stop_station() {
    local label=$1 pidfile="$state/ui-$1.pid" pid
    [[ -f "$pidfile" ]] || return 0
    read -r pid <"$pidfile"
    if [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] &&
        grep -Fzxq -- "$PWD/console.py" "/proc/$pid/cmdline"; then
        kill "$pid"
        for attempt in {1..20}; do [[ ! -r /proc/$pid/cmdline ]] && break; sleep .1; done
    fi
    rm -f "$pidfile"
}

case ${1:-status} in
 up)
    needed=()
    for i in "${!ports[@]}"; do
        if ss -ltnH "sport = :${ports[$i]}" | grep -q .; then
            context "$i" >/dev/null || { echo "Unexpected listener on port ${ports[$i]}" >&2; exit 1; }
            if context "$i" "$run_id" >/dev/null 2>&1; then continue; fi
            stop_station "${labels[$i]}"
            if ss -ltnH "sport = :${ports[$i]}" | grep -q .; then echo "Cannot replace unowned port ${ports[$i]}" >&2; exit 1; fi
        fi
        test -r "$state/${files[$i]}.json"
        test -r "${authorities[$i]}"
        needed+=("$i")
    done
    for i in "${needed[@]}"; do
        args=()
        if [[ ${roles[$i]} == hq ]]; then args+=(--image-upstream https://10.10.50.12:8448); fi
        nohup setsid "${MVQ_EDGE_PYTHON:-/var/cache/mvq-v3-vision/bin/python}" "$PWD/console.py" --model-dir "${MVQ_MODEL_DIR:-$PWD/../evidence/v3/vision}" --role "${roles[$i]}" --identity "${identities[$i]}" \
            --upstream "${endpoints[$i]}" --keys "$state/${files[$i]}.json" --ca "${authorities[$i]}" \
            --namespace "${namespaces[$i]}" --site "${sites[$i]}" --port "${ports[$i]}" --run-id "$run_id" \
            --policy /run/mvq-network/policy.json "${args[@]}" </dev/null >>"$state/ui-${labels[$i]}.log" 2>&1 &
        echo $! >"$state/ui-${labels[$i]}.pid"
    done
    for i in "${needed[@]}"; do
        for attempt in {1..20}; do
            if context "$i" >/dev/null 2>&1; then break; fi
            sleep .15
        done
        context "$i"
    done
    ;;
 down)
    for label in "${labels[@]}"; do
        stop_station "$label"
    done
    ;;
 status)
    for i in "${!ports[@]}"; do context "$i"; done
    ;;
 *) echo 'usage: bash workstations/stations.sh up|down|status [run-id]' >&2; exit 2;;
esac
