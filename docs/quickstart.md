# 设计报告的数据核验

[报告正文](report.md) · [三地验证索引](../demo/v4/verification.md) · [三地部署和恢复手册](../demo/v4/manual.md)

## 1. 核验网络记录与容量估算

以下命令使用 Git 和 Python 3.11 或更新版本。已下载仓库时，在仓库根目录运行第三行即可。核验过程只读取本地文件，无需联网、安装额外软件包或启动虚拟机。Linux 和 macOS 中可将 `python` 换成 `python3`。

```shell
git clone https://github.com/ryt200606/dual-site-visual-inspection-network-lab.git
cd dual-site-visual-inspection-network-lab
python -B -X utf8 tools/quickstart.py verify
```

三地检查先核对两组接管、20 轮批次处置、双线联合、存储和快照记录，再独立核对修订后的 16 条总部岗位回读、720 条边缘试验事件和 80 份站点图像副本。默认使用发布清单核对图像长度和摘要，跳过源图读取。运行下文 audit 命令则会校验原图字节，另重演网络分区前已有风险的离线反例。下表沿用双站历史报告的图号和表号，保留旧实验的复算方法。

| 双站历史报告位置 | 脚本和核验内容 |
| --- | --- |
| 表 1、图 8 | [网络核验](../tools/check_network.py)读取岗位访问、双向抓包、转发表与存储接管记录，核对[输入清单](../demo/publication/sources.json)中的 24 项摘要及同一班次的 7 张原始截图。 |
| 图 4 | [配对试验核验](../demo/net_v3/audit_paired.py)检查输入一致性、时钟、队列与归档。首次采集存在时钟回拨，图中仅使用单调时钟重测的结果。 |
| 表 2、图 7、表 15 | [复算程序](../demo/publication/written/reanalyse.py)根据逐件时间戳复核 16 个用例，并按三种留图率复算容量。未下载 JPEG 时按冻结清单复核图片大小。 |

在[图 8 所属的班次记录](../demo/evidence/v3/showcase/MVQShow01/session.json)中，第 3 次采样记录了双线中断后的本地拒绝。第 4 次采样时去回程均已改走备线，原图已归档，批次仍处于隔离状态。[第 7 次采样](../demo/evidence/v3/showcase/MVQShow01/stage-07.png)可核对加抽与解禁回执。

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

缺少原图时，脚本从数据集发布方获取压缩包并核对 SHA-256。已有官方 `KolektorSDD.zip` 时，在 `audit` 后加 `--archive "本地文件路径"` 即可离线导入。脚本逐项检查原图、官方掩膜、三折模型文件和实验记录。预期核验 399 幅图，混淆矩阵为 TP 37、FP 6、FN 15、TN 341。设计组和留出组的 `trials_checked` 分别为 11 和 5，`report_inputs_verified` 为 `true`，`figure_8_frames` 为 7。各指标的含义见[实验证据索引](../demo/evidence/README.md)。

## 3. 用当前 CPU 重新判定一幅原图

Windows 沿用上一步虚拟环境，执行以下两行。Linux 和 macOS 将解释器换成 `.venv/bin/python`。单图实验需要当前 Python 和系统架构有相应 ONNX Runtime CPU 安装包。

```powershell
.\.venv\Scripts\python -m pip install -r demo/vision/requirements.txt
.\.venv\Scripts\python tools/quickstart.py infer
```

工具根据 `kos37/Part0.jpg` 的原始字节和路由清单选择第 3 折模型。预期判定为 `NG`，`source_sha256` 以 `2a029c48` 开头。`latency_ms` 为当前电脑的单次推理耗时。输入准备方式与 `audit` 相同，也可传 `--archive`。折外评价口径见[模型和阈值](../demo/vision/README.md)。

## 遇到问题时

- **归档文件缺失或摘要不符**时，先确认源代码、图像和记录来自同一提交，避免混用不同版本的文件。
- **缺少 PIL、NumPy 或 ONNX Runtime** 时，用同一个虚拟环境解释器执行安装命令和 `quickstart.py`。
- **数据集下载中断**时，从[数据集发布页](https://www.vicos.si/resources/kolektorsdd/)取得原始 ZIP，再传 `--archive`。压缩包及其中 JPEG、BMP 的摘要均可回查。
