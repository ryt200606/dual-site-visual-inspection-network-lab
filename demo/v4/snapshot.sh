#!/bin/bash
# Restore a *copy* into a private, loopback-only network and compare the full logical log.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
D=/var/tmp/mvq4
tag=${1:?new campaign name}
[[ "$tag" =~ ^[A-Za-z0-9]{1,18}$ ]]
out=../evidence/v4/infra/"$tag"
mkdir "$out"
dir=$(mktemp -d "$D/restore.XXXXXXXX")
for u in a b c;do
 bash net.sh ctl "$u" endpoint status -w json >"$out/$u.json"
 bash net.sh ctl "$u" alarm list >"$out/$u.alarms"
 test ! -s "$out/$u.alarms"
 bash net.sh ctl "$u" get /mqv4/head --consistency=s --print-value-only >"$out/$u-head.txt"
done
cmp "$out/a-head.txt" "$out/b-head.txt";cmp "$out/a-head.txt" "$out/c-head.txt"
bash net.sh ctl c get /mqv4/log/ --prefix -w json >"$dir/original"
bash net.sh ctl c snapshot save "$dir/snap.db"
"$D/bin/etcdutl" snapshot status "$dir/snap.db" -w json >"$out/snapshot.json"
"$D/bin/etcdutl" snapshot restore "$dir/snap.db" --data-dir="$dir/new" >/dev/null 2>"$dir/restore.log"
export D dir
unshare -n bash -s <<'RESTORE'
set -eu
ip link set lo up
"$D/bin/etcd" --data-dir="$dir/new" --log-level warn >"$dir/test.log" 2>&1 &
p=$!
trap 'kill "$p" 2>/dev/null || :; wait "$p" || :' EXIT
sleep 2
"$D/bin/etcdctl" --command-timeout=5s get /mqv4/head --print-value-only >"$dir/restored-head"
"$D/bin/etcdctl" --command-timeout=5s get /mqv4/log/ --prefix -w json >"$dir/restored"
RESTORE
cmp "$dir/restored-head" "$out/c-head.txt"
python3 - "$dir" "$out" <<'PY'
from pathlib import Path
from base64 import b64decode
from hashlib import sha256
import json,sys
folder,out=map(Path,sys.argv[1:])
def items(name):
    return [(b64decode(x['key']),b64decode(x['value'])) for x in json.loads((folder/name).read_bytes())['kvs']]
seq=items('restored')
assert seq and items('original')==seq
n=json.loads((out/'c-head.txt').read_bytes())['n']
assert len(seq)==n
summary={'positions':n,'same_head':True,'keys_and_bytes_equal':True,'log_sha256':sha256(b''.join(a+b for a,b in seq)).hexdigest(),'images_included':False}
print(summary)
(out/'comparison.json').write_text(json.dumps(summary,indent=2))
PY
