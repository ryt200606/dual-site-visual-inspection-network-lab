#!/usr/bin/env bash
# Exercise a disposable copy of a previously provisioned WSL course lab.
# Run from demo as root, with lab.sh and v3.sh stopped. Never boot original guest disks.
set -Eeuo pipefail
cd -- "$(dirname -- "$0")/.."
[[ $EUID == 0 && -f /var/cache/mvq-san/run/provisioned ]]
if [[ $1 != --inside ]]; then
    [[ ! -d /run/mvq-network && -z $(ip netns list | grep '^mvq-' || true) ]]
    ! pgrep -af '^qemu-system-x86_64 -name mvq-san-' >/dev/null || exit 3
    exec flock --nonblock --close /var/tmp/mvq-course-demo/campaign-v3.lock \
      unshare --mount --net --propagation private --fork bash net_v3/paired_lab.sh --inside "$@"
fi
shift
[[ $(readlink /proc/self/ns/mnt) != "$(readlink /proc/1/ns/mnt)" ]]
[[ $(readlink /proc/self/ns/net) != "$(readlink /proc/1/ns/net)" ]]
umask 077
mount -t sysfs sysfs /sys
mount -t tmpfs -o size=180M paired-run /run
install -d /run/{frr,lock,netns}
chown frr:frr /run/frr
ip link set lo up
scratch=$(mktemp -d /var/tmp/mvq-paired-XXXXXXXX)
cleanup() {
    trap - EXIT
    if [[ -d /run/mvq-network ]]; then
        timeout 90 bash lab.sh down || { echo 'Check isolated lab cleanup' >&2; exit 3; }
    fi
    if [[ $scratch =~ ^/var/tmp/mvq-paired-[[:alnum:]]{8}$ && -d $scratch ]]; then
        rm -rf -- "$scratch"
    fi
}
trap cleanup EXIT
cp -a --sparse=always /var/cache/mvq-san/run "$scratch/disks"
rm -f -- "$scratch/disks/app.pid" "$scratch/disks/san.pid"
mkdir "$scratch/edge"
mount --bind "$scratch/disks" /var/cache/mvq-san/run
mount --bind "$scratch/edge" /var/tmp/mvq-course-demo
export PYTHONDONTWRITEBYTECODE=1
echo "Private paired lab, pid $$"
timeout 240 bash lab.sh up
bash storage.sh ssh app -- 'df -h /srv/mvq/archive'
if [[ $1 == --wait ]]; then
    echo "Paired lab ready, pid $$"
    timeout 2100 bash -c 'until [[ -e /run/paired-finished ]]; do sleep 1; done'
else
    timeout 1900 python3 -u net_v3/paired_policy.py run "$1"
fi
