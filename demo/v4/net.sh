#!/usr/bin/env bash
# Isolated three-site control plane. Never routes traffic through the host.
set -euo pipefail
umask 077
D=/var/tmp/mvq4
cd "$D"
declare -A adr=([a]=10.41.0.1 [b]=10.42.0.1 [c]=10.43.0.1)
ns(){ local u=$1; shift; ip netns exec "mq4$u" "$@"; }
declare -a links=(ab ac bc)
makecerts(){
 if ! [[ -s ca.key ]]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 -keyout ca.key -out ca.crt -subj "/CN=MVQ4-LAB-CA"
 fi
 for u in a b c; do
  mkdir -p "$u"; cp ca.crt "$u/"
  for k in client server; do
   if [[ -s "$u/$k.crt" ]] && openssl verify -CAfile ca.crt "$u/$k.crt" >/dev/null; then continue; fi
   openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$u/$k.key" -out "$u/$k.csr" -subj "/CN=mq4-$u-$k"
   usage=clientAuth
   if [[ $k = server ]]; then usage=serverAuth,clientAuth; fi
   printf 'subjectAltName=IP:%s,DNS:mq4%s\nextendedKeyUsage=%s\n' "${adr[$u]}" "$u" "$usage" >"$u/$k.ext"
   openssl x509 -req -days 180 -in "$u/$k.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -extfile "$u/$k.ext" -out "$u/$k.crt"
  done
 done
}
peer(){
 local pair=$1 from=$2 to=$3 self=$4 other=$5
 local dev=wg$pair
 ns "$from" ip addr add "$self/30" dev "p$pair"
 ns "$from" ip link set "p$pair" up
 ns "$from" ip link add "$dev" type wireguard
 ns "$from" wg set "$dev" private-key "$from/$pair.key" listen-port "$6" peer "$(wg pubkey <"$to/$pair.key")" endpoint "$other:$6" allowed-ips "${adr[$to]}/32"
 ns "$from" ip link set "$dev" mtu 1380 up
 ns "$from" ip route replace "${adr[$to]}/32" dev "$dev" src "${adr[$from]}"
}
ctl(){
 ns "$1" "$D/bin/etcdctl" --endpoints="https://${adr[$1]}:2379" --cacert="$D/ca.crt" --cert="$D/$1/client.crt" --key="$D/$1/client.key" --command-timeout=4s "${@:2}"
}
start(){
 local u=$1 d=$D/$1 h=https://${adr[$1]}
 if [[ -s "$d/member.pid" ]] && [[ $(readlink "/proc/$(cat "$d/member.pid")/exe" || true) = "$D/bin/etcd" ]];then return;fi
 ip netns exec "mq4$u" "$D/bin/etcd" --name "$u" --data-dir "$d/data" \
  --initial-cluster "a=https://10.41.0.1:2380,b=https://10.42.0.1:2380,c=https://10.43.0.1:2380" \
  --initial-cluster-token mvq4-abc --listen-client-urls "$h:2379" --advertise-client-urls "$h:2379" \
  --listen-peer-urls "$h:2380" --initial-advertise-peer-urls "$h:2380" \
  --cert-file "$d/server.crt" --key-file "$d/server.key" --trusted-ca-file "$d/ca.crt" --client-cert-auth \
  --peer-cert-file "$d/server.crt" --peer-key-file "$d/server.key" --peer-trusted-ca-file "$d/ca.crt" --peer-client-cert-auth \
  --heartbeat-interval 100 --election-timeout 1100 --log-level warn </dev/null >>"$d/member.log" 2>&1 &
 echo $! >"$d/member.pid"
}
fault(){
 local pair u kind=$1 sel=$2
 [[ $sel =~ ^(ab|bc|ac|a|b|c|all)$ ]] || exit 2
 for pair in "${links[@]}"; do
  if [[ $sel = all || $pair = *"$sel"* ]]; then
   for u in "${pair:0:1}" "${pair:1:1}"; do
    if [[ $kind = cut ]];then ns "$u" tc qdisc replace dev "p$pair" root netem loss 100%
    else ns "$u" tc qdisc del dev "p$pair" root 2>/dev/null || :;fi
   done
  fi
 done
}
case ${1:-status} in
up)
 test -x bin/etcd
 makecerts
 for u in a b c; do
  if ! ip netns list | grep -q "^mq4$u\b";then
    ip netns add "mq4$u"
    ns "$u" ip link set lo up
    ns "$u" ip addr add "${adr[$u]}/32" dev lo
    ns "$u" sysctl -qw net.ipv4.ip_forward=0
    ns "$u" nft -f - <<'RULES'
table inet mvq4 {
 chain input {
   type filter hook input priority 0; policy drop;
   iifname "lo" accept
   ct state established,related accept
   iifname "p*" udp dport { 51101, 51102, 51103 } accept
   iifname "wg*" ip protocol icmp accept
   iifname "wg*" tcp dport { 2380, 8446, 8448, 8449 } accept
 }
}
RULES
  fi
 done
 i=0
 for pair in "${links[@]}"; do
  ((i+=1)); u=${pair:0:1}; v=${pair:1:1}
  if ns "$u" ip link show "wg$pair" &>/dev/null;then continue;fi
  ip link add "m4${pair}1" type veth peer name "m4${pair}2"
  ip link set "m4${pair}1" netns "mq4$u"
  ip link set "m4${pair}2" netns "mq4$v"
  ns "$u" ip link set "m4${pair}1" name "p$pair"
  ns "$v" ip link set "m4${pair}2" name "p$pair"
  wg genkey >"$u/$pair.key"; wg genkey >"$v/$pair.key"
  peer "$pair" "$u" "$v" "172.29.$i.1" "172.29.$i.2" "5110$i"
  peer "$pair" "$v" "$u" "172.29.$i.2" "172.29.$i.1" "5110$i"
 done
 fault heal all
 for u in a b c;do start "$u";done
 sleep 2
 for u in a b c; do ctl "$u" endpoint health;done
 ;;
cut|heal) fault "$1" "$2";;
status)
 for u in a b c;do ns "$u" ip -br addr; ns "$u" ip route; ns "$u" wg show all transfer; ctl "$u" endpoint status -w table;done;;
ctl) shift;ctl "$@";;
down)
 for u in a b c;do
  [[ -f "$u/member.pid" ]] || continue
  p=$(cat "$u/member.pid")
  if [[ $(readlink "/proc/$p/exe" || true) = "$D/bin/etcd" ]] && [[ $(ip netns identify "$p") = "mq4$u" ]];then kill -TERM "$p";fi
 done
 # A member can still be flushing its WAL after two seconds. Wait only
 # for these member processes, never signal any other site service.
 for attempt in {1..50};do
  alive=0
  for u in a b c;do
   [[ -f "$u/member.pid" ]] || continue
   p=$(cat "$u/member.pid")
   if [[ $(readlink "/proc/$p/exe" || true) = "$D/bin/etcd" ]] && [[ $(ip netns identify "$p") = "mq4$u" ]];then alive=1;fi
  done
  if (( alive == 0 ));then break;fi
  sleep 0.2
 done
 for u in a b c;do
  if ip netns list|grep -q "^mq4$u\b"; then
    if [[ -n $(ip netns pids "mq4$u") ]];then echo "Stop site services first: mq4$u" >&2;exit 1;fi
    ip netns del "mq4$u"
  fi
 done;;
*) echo 'net.sh up|cut a|heal all|status|down' >&2;exit 2;;
esac
