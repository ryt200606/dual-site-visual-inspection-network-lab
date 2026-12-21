# 双基地工业视觉质检网络设计——双线选路与三地容灾验证

**[五章技术报告](docs/report.md)　·　[报告 PDF](docs/report.pdf)　·　[复现与验证](docs/quickstart.md)**

**一批零件分送两厂。A 厂报出裂纹，B 厂样品合格，却查不到 A 的最新记录。B 能否出库？**

B 先暂扣共享批。断线使信息不完整，重连后还可能存在未补传的隔离记录。项目沿一条质检记录，分四层验收网络。各层使用不同场次验证，单独做双线与三地服务联合试验。

| 设计环节 | 需要回答的问题 | 验证方法 |
|---|---|---|
| 厂内采集 | 相机、操作员与质检岗能访问哪些服务？ | 核算端口和供电，检查 VLAN 隔离、岗位访问矩阵和双向网关 |
| 跨厂传送 | 主线能 Ping 通，但判定迟迟查不到时怎么办？ | 对比探测、应用确认及出口积压，检查去回程路由和带载荷的帧 |
| 总部确认 | A 厂失联，谁能签发工单？ | B 与异地 C 形成多数，待旧写权失效、追平并获权后 B 自动接管。A 恢复后受控交回 |
| 证据恢复 | 链路恢复以后，哪张单仍能执行？ | 试验存储断路和副本读回，按原编号核对提交内容、任期、风险版本与必要的两张图 |

![两厂双运营商互联、C 站独立通道与存储网络](demo/v4/report/topology_v4.png)

## 从业务问题找到实测依据

[原始图像](https://www.vicos.si/resources/kolektorsdd/)只提供视面标注。399 幅中 52 幅可见缺陷，检出 37 幅，图像级召回率约 71.2%。其余 347 幅未见缺陷的视面不能证明整件合格。供应批、复核和发运均由脚本模拟。

| 关键问题 | 实验结果 | 证据 |
|---|---|---|
| 网关升主后，转发路径是否改变 | 原试验隔离前已走网关 2，3.148 s 只能说明观测到双组主状态和 HTTPS 成功。独立补测用两次新连接核实，双向转发先经网关 1、后经网关 2 | [原始抓包分析](demo/v4/lan_trace.md) · [补测抓包](demo/evidence/v4/lan-retest/) |
| 主线中断后何时恢复确认 | 三地试验中，A–B 隧道经模拟双线整体换路，10 轮首次新写确认 P95 为 1.192 s。备线双向就绪后每轮 30 条串行请求，首见 P95 最高 0.289 s | [Joint05](demo/evidence/v4/joint/Joint05/) |
| A 失联且 B 落后一条怎么办 | B 和 C 形成多数，追平后 B 接管。故障注入至另一岗位查到新单的中位数为 3.374 s，最大 6.745 s | [AB10](demo/evidence/v4/hq/AB10/summary.json) |
| 旧主恢复后能否写入 | 10 次暂停事务重放均被拒绝。两组共 20 次受控回切完成，另从 B 经 A 查回全部 64 条核验事件 | [逐轮记录](demo/evidence/v4/hq/AB10/trials.jsonl) |
| 失联时哪些货能发 | 仅允许符合本地例外条件的独占批。正反向共 20 轮、200 次申请，140 次拒绝、40 笔模拟发运、20 次仅返回旧回执 | [边缘结果](demo/v4/edge_summary.json) |
| 单条存储路径中断怎么办 | 依次中断 A、B 路，含故障检出和新增探针确认分别为 9.345、9.366 s。C 快照单独恢复 1,493 条日志，图像另验 | [Mono01](demo/evidence/v4/modules/Mono01/summary.json) · [Final01](demo/evidence/v4/infra/Final01/comparison.json) |

**修订后另做复测**　[ReviewHQ](demo/evidence/v4/hq/ReviewHQ/) 对两类接管各测 2 轮，另做一组对照，16 条确认记录全部查回。[ReviewEdge](demo/evidence/v4/ReviewEdge.json) 固定样本、两厂各发起 10 轮风险，200 次申请的分布与原试验一致。另核对 720 条事件与 80 份站点图像副本。这些记录未并入上表。

[20 组故障与报告、答辩页码](demo/v4/verification.md) · [部署和恢复手册](demo/v4/manual.md) · [边缘操作](demo/v4/edge_notes.md) · [接管与回切](demo/v4/hq_notes.md)

所有数据来自单宿主机 WSL2 网络命名空间和 QEMU。主备带宽生产规划为 200/50 Mb/s，实验为 20/5 Mb/s，三地联合试验开始前指定 C 协调共识、A 担任总部。0.289 s 来自 /24 路由下的串行读写。双站按 /32 分流、拥塞及积压回放分别统计。单站失效时，总部已确认关键记录以 RPO = 0 为设计目标。未同步的现场事实、物理机房断电、持续高负荷及实体出库联锁仍需单独验证。

## 复算与数据许可

在仓库根目录使用 Python 3.11 或更新版本。命令核对三地实测、原有双厂基线和图像清单，不联网，不启动服务。

```shell
python -B -X utf8 tools/quickstart.py verify
```

按原始字节复核需先安装 Pillow，并用 `python -B tools/quickstart.py audit` 准备官方数据。已持有原始 ZIP 时可追加 `--archive` 和本地文件路径。[复核说明](docs/quickstart.md)列出了数据、模型和部署条件。

原始图与掩膜属于 Kolektor Group 和 ViCoS 的 [KolektorSDD](https://www.vicos.si/resources/kolektorsdd/)，许可为 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)。作者为 Domen Tabernik、Samo Šela、Jure Skvarč 和 Danijel Skočaj。[论文](https://doi.org/10.1007/s10845-019-01476-x) · [来源清单](demo/data/kolektorsdd/manifest.json)。仓库不分发个人提交表、原始图片或运行凭据。旧版双厂材料保留为对照证据。
