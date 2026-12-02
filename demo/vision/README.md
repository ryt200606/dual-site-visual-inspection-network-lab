# 换向器裂纹 CPU 推理

边缘输入为 JPEG 字节。推理进程只加载 ONNX 模型、配套阈值和无标注的模型路由表。官方掩膜、数据集标签、批次处置和人工复核分别由评估端和业务端管理。模型将原图灰度缩放到 192×480，用两层 U-Net 生成像素概率图，取最高 32 个像素概率的均值作为图像分数。每折验证集锁定图像和像素阈值。输出掩膜还原到原始尺寸，预测框采用左上包含、右下不包含的原图像素坐标。图像级判定为 OK 时输出空掩膜。

### 运行

在项目 `demo` 目录执行。Python 3.13 为本次训练环境。业务端安装 `vision/requirements.txt`，重训时用 `vision/requirements-train.txt`。Windows 可在独立 venv 运行下列命令。

```text
python -m pip install -r vision/requirements.txt
python -m vision.infer evidence/v3/vision data/kolektorsdd/kos01/Part5.jpg --mask sample-prediction.png
python -m vision.verify
```

批次回放和新 JPEG 的统一 Python 入口如下。已知源按 JPEG 哈希选择没有看过它的模型，未知图像使用预先固定的第一折模型。API 无需知道工件号和官方标注，应用应复用已加载的会话。

```python
from pathlib import Path
from vision.infer import RoutedPredictor

engine = RoutedPredictor(Path("evidence/v3/vision"), threads=2)
prediction, mask_image = engine.predict_with_mask(Path("sample.jpg").read_bytes())
```

### 训练与复核

```text
python -m pip install -r vision/requirements-train.txt
python -m vision.train --threads 2 --steps 450 --out evidence/runs/vision-repeat
python -m vision.verify --out evidence/runs/vision-repeat
```

按工件目录和 JPEG 哈希的传递关系得到 48 个隔离组。三折测试集各有 136、136、127 幅视图，包含 17、17、18 幅可见裂纹。每折另从剩余工件组选出七组、56 幅视图用于选检查点和阈值。种子为 42432。训练用 80×80 裁块，正样本裁块仅从训练折参考掩膜定位，验证和测试始终对整张图像预测。每个候选检查点在验证集计算图像平均精确率，择优导出 ONNX。训练脚本要求新的输出目录以保护已归档模型。

| 文件 | 用途 |
| --- | --- |
| `splits.json`、`model-routing.json` | 训练/验证/测试成员，及不含标签的 JPEG 哈希选模表 |
| `fold-{1,2,3}/model.onnx`、`model.json` | CPU 模型、哈希、预处理尺寸、阈值、检查点日志和导出一致性记录 |
| `predictions.json` | 全部 399 条纯预测，用于固定预测负载的网络策略对照 |
| `oof.json`、`masks/` | 对每条留出记录保存预测、官方参考、错误类别、图像哈希、原尺寸预测掩膜及其哈希 |
| `metrics.json` | 图像级混淆矩阵、平均精确率、NG 召回、精确率、阳性图 Dice/IoU、误报漏报清单及 CPU 耗时 |

正式定位指标针对全部 52 幅可见缺陷视图，包含被预测为 OK 的漏检视图。399 个业务身份对应 383 个不同 JPEG；相同 JPEG 对应不同掩膜的两个 NG 组保留各自官方参考，另计按唯一 JPEG 的图像分类指标。数据集的 50 个工件目录全部有缺陷视图，不能从本数据集推出良品工件误拦率、真实批次良率或真实退货率。CPU 耗时包含解码、预处理、ONNX、掩膜还原和输入哈希，不含磁盘、HTTP 和数据库开销。图像分数用来排序和阈值判断，不作为经校准的缺陷发生概率。

数据由 Kolektor Group 提供，使用时保留发布页署名、论文引用及 CC BY-NC-SA 4.0 说明。[ViCoS 原始数据与论文](https://www.vicos.si/resources/kolektorsdd/)

