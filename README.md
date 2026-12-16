# 双基地工业视觉质检网络设计与故障恢复验证

B 厂每秒采集 60 帧。如果把 JPEG 全送到 A 厂，按每帧 0.50 MB 并留两成余量，仅图片就需 **288 Mb/s**，超过主线的 200 Mb/s。让边缘主机在厂内完成判定，高峰只留 5% 的图，判定和图片合计约 **14.69 Mb/s**。这两个数是单站容量估算。

两条外线同时中断时，B 厂还能拒绝已隔离批次的模拟出库。只恢复备线后，两端转发表共同指向备线，总部收到了原图，现场仍等候有效的放行回执。可以对照同一班次的 [3 个网络快照](docs/defense.md#replay) 和 [7 个操作画面](deliverables/README.md)。

**[阅读五章设计报告](docs/report.md)**　·　**[按答辩页码复核实验](docs/defense.md)**　·　[运行四项核验](tools/check_network.py)

[七步实操与录像](deliverables/README.md)　·　[按报告图表查证](demo/publication/written/README.md)　·　[源码导读](demo/README.md)　·　[本机复算](docs/quickstart.md)　·　[搭建实验网](docs/live-lab.md)

## 从相机到总部

![双基地的岗位 VLAN、VRRP、双 WAN 和总部独立存储与备份路径](demo/publication/written/topology.png)

相机原图在本站 VLAN 10 送到边缘，判定和留图从 VLAN 20 发出。两厂的边界路由器通过两家运营商互联。总部归档主机终止 HTTPS，再从两块独立网卡访问同一逻辑卷。图中标注的是生产设计，实验在一台宿主机上用 WSL2、网络命名空间和 QEMU 实现。[设备与缩比条件](docs/reproduction-evidence.md) · [存储接线](demo/publication/written/san.png)

## 从报告查实验

| 报告位置 | 观察结果 | 记录 |
|---|---|---|
| 表 2、图 5　留图与容量 | 折外预测的留图数从 43 增至 64 时，原始 JPEG 字节数增加 49.9%。在生产负载假设下，按 43/399 连续留图 16 h 需预留 225.59 GB。 | [逐图预测](demo/evidence/v3/vision/oof.json) · [事后复算](demo/publication/written/reanalysis.json) |
| 表 5、表 7　岗位与网关 | B 厂备用网关双接口接管且 HTTPS 成功首次同时见于 2.724 s。13 次探测均成功，采样间隔内是否中断仍未知。 | [岗位权限](demo/evidence/runs/MVQPowerIndexed/qa-vip-access.json) · [VRRP 观测](demo/evidence/v3/network/lan-real-1/summary.json) |
| 图 4　业务拥塞与停服 | 仅业务队列受扰时，三组分部首见 P95 的中位数由 11.371 s 降至 2.624 s。仅暂停总部服务时，两种策略均未误切，业务感知组三次首见均略慢。 | [六次配对试验与抓包](demo/evidence/v3/paired/README.md) |
| 图 7、表 15　恢复起点 | 备线恢复命令完成后取前 30 件，十轮首见 P95 为 2.711～3.739 s。双端转发表就绪后重新取样为 0.537～0.752 s。 | [十轮主试验与六次机制对照](demo/evidence/README.md) · [恢复过程图](demo/publication/written/recovery.png) |
| 图 8　批次处置 | 查加抽是否使用另一幅图，再查主管签发的指令是否由边缘执行。 | [七步时间线](demo/evidence/v3/showcase/MVQShow01/session.json) · [退货反查](demo/evidence/v3/operations/return-trace.json) |
| 图 10、表 17　恢复终点 | 匹配快照单测在 0.264 s 读回。另一场原岗位接管中，读回、追溯和新写可见依次用时 1.075、1.498、2.079 s。 | [匹配快照](demo/evidence/v3/operations/qemu-san-recovery.json) · [原岗位接管](demo/evidence/v3/operations/role-failover/summary.json) |

## 用相同输入比较两种选路方式

![种子 401 到 403 的确认与首见时间](demo/publication/written/paired.png)

每组重放相同的判定、图像和入队计划，固定微批确认与新旧 3∶1 调度。只干扰主线业务队列，保留 ICMP 和 BFD 的正常通行。种子 402 中，确认已经超过 450 ms，出口积压却一度降到 2,391 B，低于 4 KiB 的触发值，连续计数清零。该组直到 4.511 s 才首次观测到判定去回程都转入备线。图像仍留在主线，含图积压并未在每组都提前清空。

首次采集遇到系统时钟回拨，整批单独保留。图中列出按相同顺序、相同输入改用单调时钟重测的全部六轮。三组对照仅说明这一负载和故障下的结果。[试验方案](demo/net_v3/paired_protocol.json) · [有效汇总](demo/evidence/v3/paired/monotonic/campaign/summary.json) · [时钟及完整性核对](demo/evidence/v3/paired/verified.json)

## 本机复核

使用 Python 3.11 或更高版本。以下命令只读仓库里的时间戳、抓包与清单，无需启动虚拟机。

```shell
git clone https://github.com/ryt200606/dual-site-visual-inspection-network-lab.git
cd dual-site-visual-inspection-network-lab
python -B -X utf8 tools/check_network.py
python -B -X utf8 demo/net_v3/audit_paired.py
python -B -X utf8 demo/publication/written/reanalyse.py --check
```

第一条命令核验岗位与网关、双向分流、双断恢复及存储接管。第二条核验配对输入、时钟、路由和归档记录。第三条复算 16 个正式用例、阈值变化与生产容量。未下载 JPEG 时，它会明确说明使用的是冻结清单。按[数据准备步骤](docs/quickstart.md)下载原图与掩膜后，运行 `python demo/trials_v3/audit.py --lab-only` 做完整校验。只看实操也可以运行 `python tools/quickstart.py replay`。

## 数据来源与许可

原始 JPEG 与掩膜来自 Kolektor Group 与 ViCoS 的 KolektorSDD，按 CC BY-NC-SA 4.0 分发。数据集作者为 Domen Tabernik、Samo Šela、Jure Skvarč 和 Danijel Skočaj。公开仓库提供三折模型与数据清单，快速开始命令会按需从作者发布处取回原始数据。[数据集与许可](https://www.vicos.si/resources/kolektorsdd/) · [原始研究论文](https://doi.org/10.1007/s10845-019-01476-x) · [逐图来源](demo/data/kolektorsdd/manifest.json)

[完整实验手册](docs/lab-manual.md) · [环境与协议](docs/reproduction-evidence.md) · [网络部署](demo/net_v3/README.md) · [工单与恢复](demo/operations/README.md) · [视觉模型](demo/vision/README.md)
