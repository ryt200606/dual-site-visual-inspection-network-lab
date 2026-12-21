"""核验网络设计报告的归档数据，或用原始 JPEG 复核图像实验。"""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "demo"
DATA = DEMO / "data" / "kolektorsdd"
MODELS = DEMO / "evidence" / "v3" / "vision"
SAMPLE = "kos37/Part0"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require_file(path, hint):
    if not path.is_file():
        raise ValueError(f"找不到 {path}。{hint}")


def require_packages(modules, install):
    missing = [name for name in modules if importlib.util.find_spec(name) is None]
    if missing:
        raise ValueError(
            f"当前 Python 缺少 {', '.join(missing)}。请在仓库根目录使用同一环境执行 "
            f"python -m pip install {install}，再重试。当前解释器为 {sys.executable}"
        )


def command(*arguments, cwd=ROOT):
    subprocess.run([sys.executable, "-B", "-X", "utf8", *arguments], cwd=cwd, check=True)


def prepare_data(archive):
    fetch = DEMO / "data" / "fetch_kolektorsdd.py"
    require_file(fetch, "请在含 demo/data 的完整仓库中运行。")
    arg = []
    if archive is not None:
        path = archive.expanduser().resolve()
        require_file(path, "请通过 --archive 指定官方 KolektorSDD ZIP。")
        arg = ["--archive", str(path)]
        print("检验本地数据，必要时从所给 ZIP 导入。", flush=True)
    else:
        print("检验本地数据；如有缺失或摘要不符，将下载官方 KolektorSDD ZIP。"
              "离线可使用 --archive 本地ZIP。", flush=True)
    command(str(fetch), *arg)


def verify():
    """Read the archived evidence without downloading images or starting network services."""
    print("三地容灾实测及日志核验",flush=True)
    command("demo/v4/audit.py","--manifest-only")
    print("双站基线档案的建设任务与班次记录", flush=True)
    command("tools/check_network.py")
    print("双站拥塞配对的输入、时钟与抓包（本版报告图 3）", flush=True)
    command("demo/net_v3/audit_paired.py")
    print("双站容量、恢复取样时刻及 16 个用例（本版报告表 2、图 4）", flush=True)
    command("demo/publication/written/reanalyse.py", "--check")


def audit(archive):
    script = DEMO / "trials_v3" / "audit.py"
    require_file(script, "请取回完整仓库及 demo/evidence 目录。")
    require_packages(["PIL"], "Pillow")
    prepare_data(archive)
    command(str(script), "--lab-only")
    command("demo/v4/audit.py")
    command("demo/v4/pre_cut.py")


def infer(archive):
    require_packages(["PIL", "numpy", "onnxruntime"], "-r demo/vision/requirements.txt")
    model_hint = "请取回仓库中的 demo/evidence/v3/vision 模型目录。"
    route = MODELS / "model-routing.json"
    require_file(route, model_hint)
    routing = json.loads(route.read_bytes())
    folds = set(routing["known_jpeg_fold"].values()) | {routing["default_fold"]}
    for fold in folds:
        for name in ("model.json", "model.onnx"):
            require_file(MODELS / f"fold-{fold}" / name, model_hint)

    jpeg = DATA / f"{SAMPLE}.jpg"
    manifest = DATA / "manifest.json"
    if archive is not None or not jpeg.is_file() or not manifest.is_file():
        prepare_data(archive)
    row = next((r for r in json.loads(manifest.read_bytes())["items"] if r["id"] == SAMPLE), None)
    if row is None or digest(jpeg) != row["sha256"]:
        raise ValueError(f"{SAMPLE} 与数据清单不符。请运行 python tools/quickstart.py audit 重新校验数据。")
    command("-m", "vision.infer", str(MODELS), str(jpeg), cwd=DEMO)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    commands.add_parser("verify", help="离线核验三地、双厂 R1–R4、配对试验与报告数据，无需下载原图")
    check = commands.add_parser("audit", help="准备原始数据并校验 399 幅图像和网络实验记录")
    predict = commands.add_parser("infer", help=f"用留出模型对 {SAMPLE} 的原图运行一次 CPU 推理")
    for entry in (check, predict):
        entry.add_argument("--archive", type=Path, metavar="ZIP", help="使用本地官方数据 ZIP，离线导入")
    args = parser.parse_args()
    if not args.action:
        parser.print_help()
        return 0
    if sys.version_info < (3, 11):
        parser.exit(2, "此工具需要 Python 3.11 或更高版本。\n")
    try:
        if args.action == "verify":
            verify()
        elif args.action == "audit":
            audit(args.archive)
        else:
            infer(args.archive)
    except subprocess.CalledProcessError as exc:
        print(f"{args.action} 未完成，子命令退出码 {exc.returncode}。", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as exc:
        print(f"{args.action} 未完成：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
