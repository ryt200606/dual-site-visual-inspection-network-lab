# 双基地工业视觉质检网络设计与故障恢复验证

**[课程设计报告 PDF](docs/report.pdf)　·　[在线阅读](docs/report.md)　·　[图表与实验证据](demo/publication/written/README.md)**

A、B 两厂的工业相机在厂内连续成像，边缘主机完成判定。B 厂跨站上传判定和保留的原图，A 厂总部集中归档。双线中断时，现场仍能复核并隔离异常批次，恢复后再核对总部归档记录与现场回执。

![图 1　双基地生产网络及总部存储接线](demo/publication/written/topology.png)

## 设计与验证

| 报告章节 | 设计选择 | 核验依据 |
|---|---|---|
| 一　设计背景和建设任务 | 按单站 60 帧/秒、JPEG 均值 0.50 MB 估算，全传图片需 288 Mb/s。厂内判定并留图 5% 时需 14.69 Mb/s。两种估算均留 20% 余量。 | 表 1～3　[容量复算](demo/publication/written/reanalysis.json) |
| 二　局域网设计 | 采集和上传接口不桥接。B 厂采用两组 VRRP 虚拟地址，分别保护操作网去程和中转网回程。 | 图 1、表 4～7　[网关接管](demo/evidence/v3/network/lan-real-1/summary.json) |
| 三　广域网设计 | 两条 WireGuard 隧道用 eBGP 交换授权前缀。BFD 检出失联，业务确认及出口队列识别拥塞，切换后核对两端转发表。 | 图 2～4、表 8～11　[三组拥塞配对试验](demo/evidence/v3/paired/README.md) |
| 四　服务器系统设计 | 按业务键确认和重试。十轮主试验每轮归档 399 条判定和 43 张留图。双向备线路由就绪后，前 30 条新判定的分部首见 P95 为 0.537～0.752 秒。 | 图 5～8、表 12～15　[十轮结果及对照](demo/evidence/v3/campaigns/MVQ3C/summary.json) · [图 8 实验录像及原始记录](deliverables/README.md) |
| 五　存储网络设计 | 生产规划采用双平面四路径。缩比环境中两条虚拟路径访问同一逻辑卷，另用独立卷检验副本接管。 | 图 9～10、表 16～17　[单路写入](demo/evidence/runs/MVQPowerIndexed/summary.json) · [岗位接管](demo/evidence/v3/operations/role-failover/summary.json) |

报告末尾附局域网与广域网技术路线比较、存储网络五个组成元素及实例（表 18）。

## 实验条件与复算

网络和存储实验在单台宿主机的 WSL2 网络命名空间和 QEMU 虚拟机中完成。规划主备带宽为 200/50 Mb/s，实验为 20/5 Mb/s。生产设备选型、连续采集负载和整站容灾需另行验收。图 8 记录独立班次 MVQShow01 的业务状态，性能统计取自各表指定的试验。

在仓库根目录使用 Python 3.11 或更高版本，可离线核对路由、业务记录、图像清单、配对输入与恢复时延。

```shell
python -B -X utf8 tools/quickstart.py verify
```

[数据核验与原图准备](docs/quickstart.md) · [实验网络复现](docs/lab-manual.md) · [设备及协议依据](docs/reproduction-evidence.md) · [实现与试验记录](demo/README.md)

## 数据来源与许可

原始 JPEG 与掩膜来自 Kolektor Group 与 ViCoS 的 KolektorSDD，按 CC BY-NC-SA 4.0 分发。数据集作者为 Domen Tabernik、Samo Šela、Jure Skvarč 和 Danijel Skočaj。公开仓库提供三折模型与数据清单，快速开始命令会按需从作者发布处取回原始数据。[数据集与许可](https://www.vicos.si/resources/kolektorsdd/) · [原始研究论文](https://doi.org/10.1007/s10845-019-01476-x) · [逐图来源](demo/data/kolektorsdd/manifest.json)
