# 双基地工业视觉质检网络 · 三地容灾验证索引

本次验证分开处理网络路径、总部唯一写权和批次出库。表中报告页码按带封面的课程提交稿，公开报告用同名章节定位。答辩与讲稿共用同一页码。一个编号可以包含数个不同层次的对照，不能把独立场次拼成同一条实测时间线。

## 验证方法

从仓库根目录运行。Python 3.11 以上即可读取三地存档。无需管理员权限或联网。

```shell
python -B -X utf8 demo/v4/audit.py --manifest-only
```

完整模式需要 KolektorSDD 原始数据。先按项目说明准备数据，再执行以下命令。第一条按原图字节、记录编号、日志顺序、摘要、抓包和时序复算。第二条重演相反的风险时间顺序。第三条检查已有双厂基线。

```shell
python -B -X utf8 demo/v4/audit.py
python -B -X utf8 demo/v4/pre_cut.py
python -B -X utf8 tools/quickstart.py verify
```

[部署、复测与恢复手册](manual.md) · [总部控制与交接](hq_notes.md) · [边缘服务](edge_notes.md) · [三地证据](../evidence/v4/) · [备线回放](../evidence/v3/campaigns/MVQ3C/) · [双线拥塞对照](../evidence/v3/paired/README.md)

## 20 组故障与边界

| 编号 | 操作与关键观测 | 报告页 | PPT / 讲稿页 | 原始数据或复核入口 |
|---|---|---|---|---|
| 01 | B 落后 1 条，A 与 C 已确认。停 A 总部并隔离，B 先补齐旧单再写新单，10 轮成功 | 11 | 33、38 | [lag_off](../evidence/v4/hq/AB10/trials.jsonl) |
| 02 | A 已读写权，暂停提交。B 接管后重放旧事务，10 轮均拒绝。迟到解禁单另作边缘测试 | 10–11 | 23、34、39 | [old_live](../evidence/v4/hq/AB10/trials.jsonl)、[过期指令](edge_unit_results.json) |
| 03 | 先有风险再断网的应用模型，两方向各 10 轮，60 次均拦截。实际三地试验先断网再出现风险，另测两方向各 10 轮 | 10 | 25–27 | [离线反例](pre_cut.json)、[实跑一](edge_campaign_results.json)、[实跑二](edge_extended_results.json) |
| 04 | 主线黑洞，双站与三地联合各 10 轮，新写确认 P95 分别为 1.093 s、1.192 s | 6 | 10、32 | [单调钟](../evidence/v4/modules/Mono01/summary.json)、[联合](../evidence/v4/joint/Joint05/) |
| 05 | 注入单向延迟、队列拥塞及归档暂停。三组双站配对首见 P95 中位由 11.371 降至 2.624 s，暂停归档时不误切 | 6–8 | 11–15 | [方向](../evidence/v4/modules/V4Field1/wan.json)、[拥塞](../evidence/v4/modules/V4Field1/slo/summary.json)、[配对](../evidence/v3/paired/monotonic/campaign/summary.json) |
| 06 | A–B 直连断开，A 能续租时 B 不抢占。C 不转发岗位流量 | 6、11 | 22–24 | [extra.ab](../evidence/v4/hq/AB10/trials.jsonl)、[路由与隔离](../evidence/v4/infra/states.jsonl) |
| 07 | A 逻辑隔离且总部停服，B、C 形成多数。旧单可查后新单首见中位 3.374 s，最大 6.745 s | 11 | 33、38 | [按轮观测](../evidence/v4/hq/AB10/observer.jsonl)、[计时约定](../evidence/v4/hq/AB10/protocol.json) |
| 08 | B 单独隔离，A 继续写。B 侧 10 班共 90 条现场记录追平 | 11、14 | 24、35 | [独立故障](edge_faults_results.json) |
| 09 | C 隔离，A 与 B 写入并读回两张必要图，10 班通过。恢复后 C 追到位置 951 | 11、14 | 24、26、35 | [副本和日志](edge_snapshot.json) |
| 10 | 三站互断，停止总部写，保留现场记录。恢复后 5 班首次遇到 503，按原号重试，净增 90 条 | 11、14 | 24、35 | [三地互断](edge_faults_results.json) |
| 11 | A 仍在线但站间通道全断。旧入口返回 503，B 写新单并查回，10 轮最大 3.770 s | 11 | 34 | [两组时间分布](../evidence/v4/hq/AB10/summary.json) |
| 12 | 独占批限于有效分配、本地合格、未用授权。共享、未知、错厂或事后补办均需拦截 | 10 | 25–27 | [归属核验](edge_precheck_results.json)、[申请统计](edge_summary.json) |
| 13 | 本地保存未上报、已提交但回执未达、已确认后三种状态分别对照，原编号去重 | 8–11 | 18–21 | [回执丢失](../evidence/v4/modules/V4Field1/tls.json)、[账本回查](../evidence/v4/hq/AB10/client-readback.json) |
| 14 | 图像缺少、损坏或单站有效时拒绝解禁。两地读回后核对来源、字节数与摘要 | 10、13 | 21、26、39 | [负向用例](edge_test.py)、[双站图像](edge_audit.py) |
| 15 | 200 次申请中 140 被拒，40 笔新发运、20 次重放。重复申请不能再消耗授权 | 10 | 27、39 | [决策及拒绝原因](edge_summary.json) |
| 16 | 持续写入分别断两路径，9.345、9.366 s 获新确认。双路短断 2.002 s 未见成功，修复后读回一致 | 12、14 | 28–29 | [持续写](../evidence/v4/modules/Mono01/)、[双路短断](../evidence/v4/san-blackout/) |
| 17 | 本地容量不足、待传积压、过期快照分开验证。另从 C 快照恢复，1,493 个日志键值逐一相同，图像独立核验 | 8、13–14 | 17–20、31、34 | [卷与快照](../evidence/v4/modules/V4Field1/recovery.json)、[C 副本](../evidence/v4/infra/Final01/comparison.json) |
| 18 | A 重连后保持副本。核验缺失或提交位置不符时拒绝移交 | 11 | 34、36 | [检查条件](hq.py)、[重复隔离与重连](../evidence/v4/hq/AB10/trials.jsonl) |
| 19 | 阻断交接通路 10 次均未提前交权。满足核验条件后两组共 20 次成功回切 | 11 | 34、36 | [总部审计](hq_audit.py) |
| 20 | 8 项岗位访问矩阵正确。VRRP 两组接管并探测成功首次见于 3.148 s，不能推断中断为零 | 4–5 | 6–9 | [岗位及网关](../evidence/v4/modules/V4Field1/lan/summary.json) |

## 统计口径与反例

- 双站基线为既有 4 组归档、16 个性能用例及独立拥塞对照。三地运行另计。备线就绪后每轮前 30 条的 P95 取第 29 项，跨 10 次故障的最近秩 P95 为最大值。每次独立隔离附带的 10 个班次只算一次故障。
- [V4Field1](../evidence/v4/modules/V4Field1/progress) 两项初测的墙上时钟与单调钟偏移范围为 7335.5 和 5225.6 ms，超过 30 ms 限制。两份计时结果无效。改用 Mono01，以同一单调时钟从故障注入计至源端观察到新确认。SAN 探针在多路径模块检出故障后才发起。
- Joint01 重复插接后的探测失败，未进入取样。Joint02 预热时 A 返回 503，B 已获权。Joint03 交接被拒，A 的一致读曾超时，未进入取样。核对两端记录后以 A 为总部、C 为共识协调者继续。Joint04 的 B 端反复发送 SYN，网关到点对点 /32 接口的邻居解析为 FAILED，未完成首轮。保留[调试包头](../evidence/v4/joint/Joint04-net/)和[回切检查](../evidence/v4/joint/handoff.txt)。不能由这些记录单独认定全部先导异常的根因相同。
- [Joint05](../evidence/v4/joint/Joint05-net/) 给实验 veth 直连端点绑定邻居项。B 用边缘身份写，质检身份读，10 轮每轮含 1 条预热、1 条首写及 30 条串行探针，共 320 条。[原始岗位回查](../evidence/v4/joint/Joint05-readback.json)按编号核对。各轮稳定时首见 P95 最高 0.289 s，不含推理及排队，不能替代 399 幅图的双站积压回放。
- 模型口径和实际动作分开统计。20 轮交互试验为固定样本和脚本复核，存在同时发生、尚未上传的现场风险。实物出库仍须停批联锁。生产分段归档、配额告警、跨机房物理断电和长时间存储失效都需另行验收。

