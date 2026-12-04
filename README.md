# 面向双基地制造的视觉质检、批次处置与网络故障恢复设计

B 厂发现一件疑似裂纹工件时，两条广域网同时中断。操作员仍能在本地查原图、复核并隔离整批产品。备线恢复后，A 厂总部收到原图，要求抽检另一件工件，核对回执后才能放行。仓库用实操班次 `MVQShow01` 中的同一批产品 展示从离线拦货到客户退货反查的全过程。

| 想先做什么 | 从这里开始 | 可以看到什么 |
|---|---|---|
| **直接看演示** | [39 秒连续录像与七个现场画面](deliverables/README.md) | 比较断网时出库返回的 409 与放行后的 201，从退货单追回两幅原图。浏览网页即可看各步截图。 |
| **读架构和源码** | [沿一件工件读六个模块](demo/README.md) | 从分部图像推理读到工单事务，再沿双 WAN 到总部归档和双平面 SAN。 |
| **亲手复算或推理** | [本机快速开始](docs/quickstart.md) | 打开离线回放、复算正式实验，或让 CPU 对一张原图重新判定。可在 Windows、Linux 或 macOS 的相应 Python 环境操作。 |
| **搭建双基地实验网** | [真实岗位实操](docs/live-lab.md) | 在 Windows / WSL2 / QEMU 上断开双线，从分部和总部的工作台实际完成隔离、加抽和放行。 |
| **对照报告查数字** | [实验结果与原始记录](demo/evidence/README.md) | 按问题找到模型指标、逐轮时间戳、抓包、工单记录和存储接管终点。 |

## 一件工件怎样穿过这张网

![两个厂的岗位 VLAN、双 WAN、总部归档主机，以及独立的 SAN 和备份路径](docs/assets/topology.png)

相机原图先在本厂 VLAN 10 送到边缘。B 厂操作员在 VLAN 40 复检，且能在断网时扣货。跨站的工单、判定和原图走各自的业务地址；总部 HTTPS 服务接收数据后，再经独立 iSCSI 网络写入阵列。软硬件选型、缩比拓扑和计时口径见[复现实验的技术依据](docs/reproduction-evidence.md)。

## 从仓库根目录开始

```shell
git clone https://github.com/ryt200606/dual-site-visual-inspection-network-lab.git
cd dual-site-visual-inspection-network-lab
python tools/quickstart.py replay
```

以上三行只需 Git、Python 3.11+ 和浏览器。Linux 或 macOS 若使用 `python3`，将第三行的 `python` 换为 `python3`。工具校验回放摘要后打开七个现场画面。也可下载仓库 ZIP，解压后双击 [离线实测回放.html](deliverables/质检处置_离线实测回放.html)。准备好数据与依赖后，在同一目录用 `audit` 复核记录，用 `infer` 做单图推理。[依赖安装与预期输出](docs/quickstart.md)

## 如何核对主要结果

| 验收问题 | 这次实验观察到什么 | 证据 |
|---|---|---|
| 模型能否单独决定放行？ | 399 幅折外视图中，52 幅实际有缺陷，检出 37 幅、漏检 15 幅，另有 6 幅误报。已隔离批次还须独立加抽与复核。 | [视觉原始指标](demo/evidence/v3/vision/metrics.json) |
| 备线接管后新件等多久？ | 下表先对每个种子的前 30 条新件求分部首见 P95，再按组汇总。两组各 5 个种子。 | [逐轮结果与测量口径](demo/evidence/README.md) |
| 总部何时真正恢复可用？ | 同一次原入口接管中，1.498 s 时岗位可以追溯并取回原图；2.079 s 时主管的新写入可由质检岗读到。已确认事件损失为 0。 | [原岗位接管记录](demo/evidence/v3/operations/role-failover/summary.json) |

| 主方案分组 | 有效种子 | 各轮首见 P95 的中位数 | 最慢一轮 P95 | 旧件清空中位数 | 达到登记目标 |
|---|---:|---:|---:|---:|---|
| 设计组 201–205 | 5/5 | 0.559 s | 0.752 s | 1.072 s | 达到 |
| 留出组 301–305 | 5/5 | 0.581 s | 0.665 s | 1.032 s | 达到 |

站点、物流和故障为教学场景。网络报文、CPU 推理和存储事务在一台 Windows 宿主的缩比系统上实测。原始 JPEG 与掩膜来自 Kolektor Group 与 ViCoS 的 KolektorSDD，按 CC BY-NC-SA 4.0 分发。数据集作者为 Domen Tabernik、Samo Šela、Jure Skvarč 和 Danijel Skočaj。公开仓库提供三折模型与数据清单，快速开始命令会按需从作者发布处取回原始数据。[数据集与许可](https://www.vicos.si/resources/kolektorsdd/) · [原始研究论文](https://doi.org/10.1007/s10845-019-01476-x) · [逐图来源](demo/data/kolektorsdd/manifest.json)

## 目录

| 目录 | 内容 |
|---|---|
| [deliverables/](deliverables/README.md) | 录像、离线回放、逐步截图导览 |
| [demo/](demo/README.md) | 运行源码、模型入口、网络与存储脚本 |
| [demo/evidence/](demo/evidence/README.md) | 归档实验；正式网络批次 `MVQ3C` 与现场班次 `MVQShow01` 可分别复查 |
| [tools/](tools/) | 在仓库根目录调用回放、审计、单图推理的入口 |
| [docs/](docs/README.md) | 本机快速开始、真实组网、完整实验手册与技术依据 |
