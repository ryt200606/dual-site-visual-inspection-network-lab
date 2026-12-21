#!/bin/bash
# Legacy WAN/LAN/SAN regressions on the isolated, pre-started two-site lab.
set -eu
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
id=${1:?provide a unique run name}
[[ $id =~ ^[a-zA-Z0-9]{1,16}$ ]]
out="$PWD/evidence/v4/modules/$id"
mkdir "$out"
run_case(){
 local n=$1 seconds=$2 rc=0
 shift 2
 echo "$n start $(date -Iseconds)" |tee -a "$out/progress"
 timeout --kill-after=15 "$seconds" "$@" >"$out/$n.log" 2>&1 || rc=$?
 echo "$n result=$rc $(date -Iseconds)" |tee -a "$out/progress"
}
bash lab.sh policy static
bash lab.sh scheduler weighted
bash lab.sh transport batch
run_case lan 100 python3 net_v3/check_lan.py --out "$out/lan"
run_case tls 60 python3 net_v3/check_transport.py --out "$out/tls.json"
run_case wan 110 python3 net_v3/check_wan.py --out "$out/wan.json"
run_case outage 230 python3 v4/module_trials.py wan "$id" "$out"
run_case san 180 python3 v4/module_trials.py san "$id" "$out"
run_case images 160 python3 operations/verify_san.py host --cut-paths --out "$out/recovery.json"
for t in split slo;do
 run_case "$t" 200 python3 net_v3/check_business_policy.py --mode "$t" --batch "${id}${t}" --out "$out/$t"
done
bash lab.sh policy slo
bash lab.sh transport batch
bash lab.sh scheduler weighted
echo finished >>"$out/progress"
