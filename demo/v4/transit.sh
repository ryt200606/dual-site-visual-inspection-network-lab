#!/usr/bin/env bash
# Carry the A/B cluster link over the real two-provider FRR topology.
# All names and firewall changes below belong to the lab namespaces only.
set -euo pipefail
ns(){ local u=$1;shift;ip netns exec "$u" "$@"; }
endpoint(){
 local site=$1 addr=$2
 ns "$site" wg set wgab peer "$(ns "$site" wg show wgab peers)" endpoint "$addr:51101"
}
plug(){
 local app=$1 gw=$2 a=$3 b=$4
 if ! ns "$gw" ip link show toha &>/dev/null;then
  ip link add p-ha type veth peer name toha
  ip link set p-ha netns "$app"
  ip link set toha netns "$gw"
  ns "$app" ip address add "$a/32" dev p-ha
  ns "$app" ip link set p-ha up
  ns "$gw" ip link set toha up
  local pt=169.254.244.1; [[ "$app" = mq4b ]] && pt=169.254.244.2
  ns "$gw" ip address add "$pt/32" dev toha noprefixroute
  ns "$app" ip route replace "$b/32" via "$pt" dev p-ha onlink src "$a"
  ns "$gw" ip route replace "$a/32" dev toha
  ns "$gw" nft insert rule inet mvq forwarding iifname toha oifname '"wg-*"' ip saddr "$a" ip daddr "$b" udp dport 51101 counter accept comment '"mq4-isolink"'
  ns "$gw" nft insert rule inet mvq forwarding iifname '"wg-*"' oifname toha ip saddr "$b" ip daddr "$a" udp dport 51101 counter accept comment '"mq4-isolink"'
 fi
 # Hosts have service /32s on a point-to-point veth. Do not rely on ARP gleaning
 # from the first packet; a later probe from a link-local address may be discarded.
 local mac=$(ns "$app" cat /sys/class/net/p-ha/address)
 ns "$gw" ip neigh replace "$a" dev toha lladdr "$mac" nud permanent
}
unplug(){
 local app=$1 gw=$2 direct=$3
 ns "$app" ip link set pab up
 endpoint "$app" "$direct"
 ns "$app" ip link set wgab mtu 1380
 if ns "$gw" ip link show toha &>/dev/null;then ns "$gw" ip link del toha;fi
 while read -r h;do
    [[ $h =~ ^[0-9]+$ ]] && ns "$gw" nft delete rule inet mvq forwarding handle "$h"
 done < <(ns "$gw" nft -a list chain inet mvq forwarding|awk '/mq4-isolink/ {print $NF}')
}
case ${1:-status} in
up)
 plug mq4a mvq-hq 10.10.50.21 10.20.20.21
 plug mq4b mvq-br 10.20.20.21 10.10.50.21
 for s in a b;do ns mq4$s ip link set wgab mtu 1320;ns mq4$s ip link set pab down;done
 endpoint mq4a 10.20.20.21
 endpoint mq4b 10.10.50.21
 ns mq4b ping -I 10.42.0.1 -c 3 -W 1 -i .2 10.41.0.1
 ;;
down) unplug mq4a mvq-hq 172.29.1.2;unplug mq4b mvq-br 172.29.1.1;;
status)
 for v in mvq-br mvq-hq;do
  ns "$v" ip r show proto bgp
  ns "$v" nft -a list chain inet mvq forwarding|grep mq4-isolink || :
 done
 for s in a b;do ns mq4$s wg show wgab endpoints;done;;
*) exit 2;;
esac
