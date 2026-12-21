#!/bin/bash
set -euo pipefail
umask 077
root=/var/tmp/mvq4
install -d -m 0700 "$root" "$root/bin"
cd "$root"
a=etcd-v3.6.5-linux-amd64.tar.gz
if [[ ! -s $a ]]; then curl -fSL --max-time 90 --retry 2 -o "$a.part" https://storage.googleapis.com/etcd/v3.6.5/"$a"; mv "$a.part" "$a"; fi
echo "66bad39ed920f6fc15fd74adcb8bfd38ba9a6412f8c7852d09eb11670e88cac3  $a" | sha256sum -c -
tar xzf "$a" -C bin --strip-components=1 --wildcards '*/etcd' '*/etcdctl' '*/etcdutl'
bin/etcd --version
bin/etcdctl version
bin/etcdutl version
