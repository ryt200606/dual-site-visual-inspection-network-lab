#!/usr/bin/env bash
# Lifecycle for the full real experiment. Run inside the local WSL installation.
set -Eeuo pipefail
cd -- "$(dirname -- "$0")"
export MVQ_MODEL_DIR="${MVQ_MODEL_DIR:-$PWD/evidence/v3/vision}"
export MVQ_EDGE_PYTHON="${MVQ_EDGE_PYTHON:-/var/cache/mvq-v3-vision/bin/python}"
runtime=/var/tmp/mvq-course-demo
case ${1:-status} in
 up|down)
    [[ $EUID == 0 ]] || { echo 'Run the course emulator as WSL root' >&2; exit 2; }
    install -d -m 0700 "$runtime"
    if [[ ${MVQ_V3_LIFECYCLE_LOCKED:-0} != 1 ]]; then
        rc=0
        flock --close --nonblock --conflict-exit-code 73 "$runtime/campaign-v3.lock" env MVQ_V3_LIFECYCLE_LOCKED=1 bash "$0" "$@" || rc=$?
        if [[ $rc == 73 ]]; then echo 'An experiment is using the laboratory' >&2; fi
        exit "$rc"
    fi
    ;;
esac
case ${1:-status} in
 doctor)
    for program in ip tc wg vtysh qemu-system-x86_64 qemu-img cloud-localds tshark tcpdump curl nft; do
        command -v "$program"
    done
    test -r /usr/share/OVMF/OVMF_CODE_4M.fd
    test -r "$MVQ_MODEL_DIR/model-routing.json"
    for fold in 1 2 3; do test -r "$MVQ_MODEL_DIR/fold-$fold/model.onnx"; done
    "$MVQ_EDGE_PYTHON" -c 'import onnxruntime as o; from PIL import Image; print("ONNX Runtime", o.__version__,o.get_available_providers())'
    ;;
 up)
    bash "$0" doctor
    bash lab.sh up
    if ! bash lab.sh gateway status >/dev/null 2>&1; then bash lab.sh gateway up; fi
    if ! bash lab.sh operations status >/dev/null 2>&1; then bash lab.sh operations up; fi
    if ! bash net_v3/site_a.sh status >/dev/null 2>&1; then bash net_v3/site_a.sh up; fi
    if ! bash workstations/stations.sh status >/dev/null 2>&1; then bash workstations/stations.sh up "${2:-MVQWorkbench}"; fi
    if [[ ! -f $runtime/v3-settings-applied ]]; then
        bash lab.sh transport batch
        bash lab.sh scheduler weighted
        bash lab.sh policy slo
        touch "$runtime/v3-settings-applied"
    fi
    echo 'A 厂复检台 http://127.0.0.1:8874/  B 厂复检台 http://127.0.0.1:8871/  总部质量台 http://127.0.0.1:8872/  网络观测台 http://127.0.0.1:8873/'
    ;;
 status)
    bash lab.sh gateway status
    bash lab.sh operations status
    bash net_v3/site_a.sh status
    bash workstations/stations.sh status
    ;;
 down)
    bash workstations/stations.sh down
    bash net_v3/site_a.sh down
    rm -f "$runtime/v3-settings-applied"
    if bash lab.sh operations status >/dev/null 2>&1 || [[ -f /var/tmp/mvq-course-demo/operations-v3/edge.pid ]]; then
      bash lab.sh operations down
    fi
    if bash lab.sh gateway status >/dev/null 2>&1; then bash lab.sh gateway down; fi
    bash lab.sh down
    ;;
 *) echo 'Usage: bash v3.sh doctor|up|status|down [run-id]' >&2; exit 2;;
esac
