# 实验结果与原始证据

查报告里的数值，可从下表选择问题，再打开相应的逐图预测、现场请求或带时间戳的网络记录。网络性能试验复用固定的折外预测序列，图 8 的岗位试验则在收到 JPEG 时实际运行 CPU 模型。[网络与服务实现](../README.md) · [运行号、输入摘要及指标定义](../publication/sources.json)

| 报告问题 | 实验中观察到的结果 | 可打开的证据 |
| --- | --- | --- |
| 双 WAN 都中断，现场还能控制出库吗？ | 班次 `MVQShow01` 中 B 厂保存原图与人工复核，出库返回 409。仅恢复备线后，CAM02 提供另一幅图，主管授权、边缘执行，随后出库返回 201。退货号 `MVQShow01-RETURN` 可追到该发货单。 | [七个阶段的动作、响应与状态](v3/showcase/MVQShow01/session.json) · [现场与归档 JPEG 摘要](v3/showcase/latest.json) |
| 裂纹预测与官方掩膜一致吗？ | 50 个工件、399 幅视图、383 个不同 JPEG，按工件与重复图像合为 48 个隔离组。三折留出预测为 TP 37、FP 6、FN 15、TN 341。精确率 86.05%，召回率 71.15%。52 幅阳性视图平均 Dice 为 0.430，包含漏检。可在逐图记录查漏检 `kos01/Part5`。 | [分类与分割指标](v3/vision/metrics.json) · [三折划分](v3/vision/splits.json) · [逐图预测、官方参考和掩膜位置](v3/vision/oof.json) · [399 幅 CPU 复算](v3/vision/replay-verification.json) |
| 再次发现缺陷，过期放行单会被执行吗？ | 事务用例中第 3 号放行单收到 `rejected_stale`，重新加抽复核后第 6 号放行单收到 `applied`。退货单 `return-B` 经 `ship-B` 找到 B 厂 `LOT-B`，供应批 `SUP-EXERCISE-1` 又关联 A 厂 `LOT-A`。两厂不同网络命名空间的供应批查询另有独立实测。 | [命令、回执、退货与关联批](v3/operations/return-trace.json) · [逐项事务验收](v3/operations/acceptance.json) · [A、B 工位实测](v3/network/release/supplier.json) |
| 网关接管和主线业务拥塞怎样区分？ | B 厂切断主操作网关，2.724 s 首次同时观察到备用双接口为 Master 且 HTTPS 成功，期间探针持续成功。另一次主线拥塞时，ICMP 为 16.5 ms，业务确认为 530.7 ms，总部本地探针为 5.05 ms，出口约积压 65 KiB。2.53 s 后观察到判定、查询转备线。只暂停总部归档服务时保持原路。 | [VRRP 请求与抓包目录](v3/network/lan-real-1/) · [业务感知策略逐时观察](v3/network/policy-slo-2/observations.json) · [固定分流对照](v3/network/policy-split-2/observations.json) |
| 原岗位可读后，还要多久才能写？ | SAN 单路中断的检测与恢复写入分别计时。服务接管试验从停主起计，质检岗 1.075 s 读回退货，1.498 s 时两岗追溯与取回原图均成功，2.079 s 时主管的新写可由质检岗查见。该次已确认事件丢失数为 0。 | [双路径故障与单次写入](v3/operations/qemu-san-faults.json) · [原岗位查询及写入请求](v3/operations/role-failover/summary.json) · [质检端 TLS 抓包](v3/operations/role-failover/qa-tls.pcap) · [过期快照对账](v3/operations/stale-snapshot-reconciliation.json) |

[表 17 匹配快照单测](v3/operations/qemu-san-recovery.json)记录了 0.2639 s 的读回时间。它与单路路径故障、过期快照和原岗位接管各有独立的故障起点。

## 图 4 的配对补测

[三组逐轮对照、计时说明与复现步骤](v3/paired/README.md) · [有效六轮](v3/paired/monotonic/campaign/summary.json) · [图 4](../publication/written/paired.png)

补测使用种子 401、402、403，每组分别运行隧道探测和业务感知策略。它和下文 MVQ3C 的 16 个用例分开统计。数据目录中的首批采集有系统时钟回拨，保留用于诊断。所有时延分析使用单调时钟重测的六轮。

## 图 7 和表 15 的十个种子

主方案采用业务感知选路、微批确认和新到记录与积压记录 3∶1 调度。每个种子输入 399 条判定，43 条模型阳性携带 JPEG。每轮以双端判定转发表均转向备线 B 的时刻划定窗口，对窗口内前 30 条新入队记录，分别测量从入队到分部首次查见总部数据的时延，取最近秩 P95。既有积压从窗口边界计至最后一条取得持久确认。[登记协议](../trials_v3/protocol.json) · [总汇](v3/campaigns/MVQ3C/summary.json) · [十个种子和机制对照图](v3/campaigns/MVQ3C/recovery.png)

| 种子与单轮结果 | 首见 P95 的组内中位数 | 积压清空的组内中位数 |
| --- | ---: | ---: |
| 设计组　[201](v3/campaigns/MVQ3C/201/block-01/slo/trial.json) · [202](v3/campaigns/MVQ3C/202/block-01/slo/trial.json) · [203](v3/campaigns/MVQ3C/203/block-01/slo/trial.json) · [204](v3/campaigns/MVQ3C/204/block-01/slo/trial.json) · [205](v3/campaigns/MVQ3C/205/block-01/slo/trial.json) | 0.559 s | 1.072 s |
| 留出组　[301](v3/campaigns/MVQ3C/301/block-01/slo/trial.json) · [302](v3/campaigns/MVQ3C/302/block-01/slo/trial.json) · [303](v3/campaigns/MVQ3C/303/block-01/slo/trial.json) · [304](v3/campaigns/MVQ3C/304/block-01/slo/trial.json) · [305](v3/campaigns/MVQ3C/305/block-01/slo/trial.json) | 0.581 s | 1.032 s |

10 轮主方案均达到备线窗口首见 P95 ≤2 s，两组积压清空中位数均≤25 s。种子 304 的备线首见为 0.5745 s，主线回切阶段为 3.0295 s。要复核这一差别，可从同一目录对照输入与哈希、两端转发表、逐键确认与查询时间，以及各阶段结果。[304 的输入清单](v3/campaigns/MVQ3C/304/block-01/slo/manifest.json) · [逐键轨迹](v3/campaigns/MVQ3C/304/block-01/slo/trace.json) · [分阶段结果](v3/campaigns/MVQ3C/304/block-01/slo/result.json)

201 和 205 还各运行三种对照配置，共计 16 个用例。在种子 201 上保持固定分流与 3∶1 调度，逐条长连接清空积压耗时 12.29 s，改用微批后为 0.99 s。这项比较只覆盖两个种子。另存的 20 轮历史参照按官方标注留 52 幅图，适合查原方案在该负载下的取舍。[201 逐条长连](v3/campaigns/MVQ3C/201/block-01/keep/trial.json) · [201 微批](v3/campaigns/MVQ3C/201/block-01/micro/trial.json) · [历史统计](runs/MVQPowerIndexed/paired-record-statistics.json)

[两种取样起点及回切异常复算](../publication/written/README.md)同时列出命令完成与转发表就绪两种窗口。两批记录的业务键不同，不能用分位数相减估算收敛时间。

所有网络和存储观测都来自一台物理宿主内的 WSL 网络命名空间及 QEMU 来宾。上述时延适用于登记的负载与故障条件；物理双控阵列、整站失电和真实产线良品误拦率仍需另行验证。[环境记录](v3/campaigns/MVQ3C/environment.json) · [数据来源与逐图清单](../data/kolektorsdd/manifest.json)
