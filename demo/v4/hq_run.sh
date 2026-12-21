#!/usr/bin/env bash
# Lifecycle only for the two isolated lab HQ units, after net.sh up.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
[[ $EUID -eq 0 ]] || { echo "Use WSL root" >&2; exit 1; }
run_in(){ local s="$1"; shift; ip netns exec "mq4$s" /usr/bin/python3 -B "$@"; }
matching(){
    local s="$1" pid
    pid=$(systemctl show -p MainPID --value "mq4hq$s")
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] && [[ $(ip netns identify "$pid") == "mq4$s" ]] &&
    [[ $(readlink -f "/proc/$pid/cwd") == "$(pwd -P)" ]] &&
    tr '\0' ' ' <"/proc/$pid/cmdline" | grep -Fq "hq.py serve $s "
}
case "$1" in
    up|test-up)
        opts=()
        [[ $1 != test-up ]] || opts+=(--test-hooks)
        python3 -B hq.py prepare
        for s in a b;do
            if systemctl is-active --quiet "mq4hq$s"; then
                matching "$s" || { echo "Refusing unrelated unit" >&2; exit 1; }
                mode=up
                if systemctl show "mq4hq$s" -p ExecStart | grep -q -- '--test-hooks';then mode=test-up;fi
                [[ $mode == "$1" ]] || { echo "Use down before changing modes" >&2; exit 1; }
                continue
            fi
            systemd-run --quiet --collect --unit="mq4hq$s" --working-directory="$(pwd -P)" \
                /usr/sbin/ip netns exec "mq4$s" /usr/bin/python3 -B hq.py serve "$s" "${opts[@]}"
            sleep .6
        done
        ;;
    down)
        for s in b a; do
            if systemctl is-active --quiet "mq4hq$s";then
                matching "$s" || { echo "Refusing unrelated unit" >&2; exit 1; }
                systemctl stop "mq4hq$s"
            fi
        done
        ;;
    status)
        for s in a b;do
            run_in "$s" - "$s" <<'PY'
import sys, hq
site=sys.argv[1]
code,data=hq.request(site,site,"qa","/status")
data.pop("nonce",None)
print(site,code,hq.dump(data))
PY
        done
        ;;
    handoff)
        # Operator attests to business reconciliation. Bind review to B's
        # displayed epoch, last position and exact chain digest.
        [[ $# == 5 && $5 == --reviewed-risk-and-evidence ]] || {
            echo "handoff EPOCH HEAD DIGEST --reviewed-risk-and-evidence" >&2; exit 1; }
        run_in b - "$2" "$3" "$4" <<'PY'
import sys, hq
doc=dict(epoch=int(sys.argv[1]),head=int(sys.argv[2]),
         digest=None if sys.argv[3]=="null" else sys.argv[3],
         approve=True,risk_reconciled=True,evidence_checked=True)
code,data=hq.request("b","b","admin","/handoff",doc,timeout=5)
print(code,hq.dump(data))
if code!=200: raise SystemExit("No confirmed handoff. Check both /status endpoints before retrying.")
PY
        ;;
    *) echo "hq_run.sh up|test-up|status|down|handoff EPOCH HEAD DIGEST --reviewed-risk-and-evidence"; exit 1;;
esac

