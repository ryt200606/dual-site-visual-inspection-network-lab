#!/bin/bash
# Run with the original dual-ISP lab and A as current authority, observers only.
set -euo pipefail
cd "$(dirname "$0")/.."
id=${1:?unique-id}
[[ $id =~ ^[A-Za-z0-9]{1,20}$ ]]
proof="evidence/v4/joint/${id}-net"
mkdir -p evidence/v4/joint
mkdir "$proof"
pids=()
finish(){
 for p in "${pids[@]}";do kill -INT "$p" 2>/dev/null || :;done
 for p in "${pids[@]}";do wait "$p" || :;done
 bash network.sh wan a up
 bash v4/transit.sh status >"$proof/after.txt"
 bash v4/transit.sh down
 bash lab.sh policy slo
}
trap finish EXIT
if ! ip netns exec mq4a ip link show p-ha &>/dev/null;then
 bash lab.sh policy static
 bash v4/transit.sh up
fi
bash v4/hq_run.sh status >"$proof/authority.txt"
grep -q 'a 200 .*"owner":"a","ready":true' "$proof/authority.txt" || exit 23
bash v4/transit.sh status >"$proof/before.txt"
for item in 'mvq-br wg-a udp port 51101' 'mvq-br wg-b udp port 51101' 'mq4b wgab tcp port 8446 or tcp port 8449';do
 read -r site dev filter <<< "$item"
 ip netns exec "$site" tcpdump -Z root -U -s 76 -i "$dev" -w "$proof/$dev.pcap" "$filter" 2>"$proof/$dev.log" &
 pids+=($!)
done
timeout --kill-after=8 350 ip netns exec mq4b python3 -Bu v4/joint.py "$id" "${2:-10}" | tee "$proof/times.txt"
