# 本机快速开始

这条路线在普通电脑上验证已有成果。回放读取七个实录画面，审计读取逐件数据，推理会在当前 CPU 上运行一次 ONNX 模型。需要操作在线岗位时，转到[真实岗位实操](live-lab.md)。

## 1. 下载仓库并打开回放

Git 和 Python 3.11+ 可用时，在终端中执行下列命令。后面的命令都在这个仓库根目录执行。Linux 或 macOS 若使用 `python3` 命令，请用它执行下面第三行。

```shell
git clone https://github.com/ryt200606/dual-site-visual-inspection-network-lab.git
cd dual-site-visual-inspection-network-lab
python tools/quickstart.py replay
```

预期显示 `MVQShow01`、7 个阶段和以 `4fda8e63` 开头的 SHA-256，然后打开本机浏览器。在第三步看 B 厂出库被拒，在第七步从退货单查回发货和原图。远程终端可运行 `python tools/quickstart.py replay --no-open`；没有 Python 时，直接双击解压后的 [HTML 文件](../deliverables/质检处置_离线实测回放.html)。

## 2. 复核报告中的模型及网络结果

Windows PowerShell 可直接指定虚拟环境的解释器。以下命令仅在克隆目录中安装依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install "Pillow>=10.4,<13"
.\.venv\Scripts\python tools/quickstart.py audit
```

Linux 或 macOS 使用对应的虚拟环境路径。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install 'Pillow>=10.4,<13'
.venv/bin/python tools/quickstart.py audit
```

首次运行会获取作者分发的数据压缩包并核对 SHA-256。数据就绪后可断网复核。已有官方 `KolektorSDD.zip` 时，在 `audit` 后加 `--archive "本地文件路径"` 即可读本地包。预期输出包括 `views: 399`，混淆矩阵 TP 37、FP 6、FN 15、TN 341，设计组与留出组的 `trials_checked` 分别为 11、5，最后 `delivery_files_verified` 为 `true`。审计读取封存输入和逐件时间戳，具体口径见[实验证据索引](../demo/evidence/README.md)。

## 3. 用当前 CPU 重新判定一幅原图

Windows 延用上一步虚拟环境，执行以下两行。Linux 和 macOS 将解释器换成 `.venv/bin/python`。单图实验需要当前 Python 和系统架构有相应 ONNX Runtime CPU 安装包。

```powershell
.\.venv\Scripts\python -m pip install -r demo/vision/requirements.txt
.\.venv\Scripts\python tools/quickstart.py infer
```

工具使用 `kos37/Part0.jpg` 的原始字节和路由清单选择第 3 折模型。预期输出 `predicted_verdict: "NG"`，`source_sha256` 以 `2a029c48` 开头；`latency_ms` 为当前电脑的单次耗时。输入准备方式与 `audit` 相同，也可传 `--archive`。模型判定、人工复检与出库权限各有自己的记录。[模型和阈值](../demo/vision/README.md) · [原始班次](../deliverables/README.md)

## 遇到问题时

- **网页显示 HTML 源码**：GitHub 文件页用于阅读代码，下载后用本机浏览器打开，或运行 `replay`。
- **提示缺少 PIL、NumPy 或 ONNX Runtime**：用同一个虚拟环境解释器执行安装命令和 `quickstart.py`。只回放无需安装第三方包。
- **下载中断或 SHA-256 不符**：从[数据集发布页](https://www.vicos.si/resources/kolektorsdd/)取得原始 ZIP，再传 `--archive`。压缩包及其中 JPEG、BMP 的摘要均可回查。
