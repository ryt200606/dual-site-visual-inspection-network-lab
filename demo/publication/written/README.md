# 报告图表与实验记录

[项目首页](../../../README.md) · [设计报告](../../../docs/report.md) · [报告 PDF](../../../docs/report.pdf) · [环境与技术依据](../../../docs/reproduction-evidence.md)

报告中的生产接线、按帧率所做的估算和虚拟网络实测各有不同的依据。下表按正文出现的次序列出。设备型号是生产选型，实测均在单台宿主机上完成。

| 正文位置 | 查看内容 | 依据 |
|---|---|---|
| 表 1～3 | R1–R4 建设任务、全传与边缘上报的带宽和缓存 | [容量与阈值复算](reanalysis.json) · [验收协议](../../trials_v3/protocol.json) |
| 图 1、表 4～7 | VLAN、岗位、供电、双网关接管 | [总拓扑](topology.png) · [站内配置](../../network.sh) · [岗位与 VRRP](../../evidence/v3/network/lan-real-1/summary.json) · [设备选型](../../../docs/reproduction-evidence.md) |
| 图 2、3，表 8～10 | 隧道与去回程路由、软切换 | [控制器](../../wan_policy.py) · [四种 WAN 故障](../../evidence/v3/network/wan-four-verified.json) · [一次队列拥塞](../../evidence/v3/network/policy-slo-2/observations.json) |
| 表 11 | 两个种子各自的四种传输与选路组合 | [201](../../evidence/v3/campaigns/MVQ3C/201/block-01/) · [205](../../evidence/v3/campaigns/MVQ3C/205/block-01/) |
| 图 4 | 独立三组配对，故障期间的确认与首见 | [成图](paired.png) · [时钟、队列与抓包](../../evidence/v3/paired/README.md) · [六次汇总](../../evidence/v3/paired/monotonic/campaign/summary.json) |
| 图 5、表 12～13 | 原图、掩膜、三折预测及岗位权限 | [图像清单](../../data/kolektorsdd/manifest.json) · [预测](../../evidence/v3/vision/oof.json) · [岗位事务](../../evidence/v3/operations/acceptance.json) |
| 图 6、表 14 | 边缘待传队列、持久化与写满恢复 | [队列实现](../../quality.py) · [507 后重试](../../evidence/v3/operations/capacity.json) |
| 图 7、表 15 | 双端路由就绪与分部可见时间 | [恢复图](recovery.png) · [正式用例](../../evidence/v3/campaigns/MVQ3C/summary.json) · [304 原始时间戳](../../evidence/v3/campaigns/MVQ3C/304/block-01/slo/trace.json) |
| 图 8 | 加抽复核与解禁 | [双线故障实验录像与路由快照](../../../deliverables/README.md) · [质量台原始画面](../../evidence/v3/showcase/MVQShow01/stage-07.png) · [班次操作](../../evidence/v3/showcase/MVQShow01/session.json) |
| 图 9、表 16、18 | 四条生产路径与两条虚拟路径 | [接线图](san.png) · [虚拟存储](../../storage.sh) |
| 图 10、表 17 | 断开单路、恢复副本及接管后的读写 | [持续写入验收](../../evidence/runs/MVQPowerIndexed/summary.json) · [两条路径分别中断](../../evidence/v3/operations/qemu-san-faults.json) · [匹配快照](../../evidence/v3/operations/qemu-san-recovery.json) · [过期快照](../../evidence/v3/operations/stale-snapshot-reconciliation.json) · [原岗位接管](../../evidence/v3/operations/role-failover/summary.json) |

## 取样时刻为什么影响首见 P95

![两种起点与同一条记录的恢复时刻](recovery.png)

计时从每件工件进入边缘队列开始，到分部质检岗从 8445 首次查见该键为止。每轮分别在备线恢复命令完成、双端转发表就绪两个时刻之后各取最先入队的 30 件，升序取第 29 个值。两个窗口里的工件集合不同。由同一轮的两次观测直接相减，命令完成到观测双端就绪需 1.966～3.143 s，含轮询等待。

图右的第 148 件在备线恢复后、双向路由就绪前入队，因而只进入第一组样本。另看同一种子回切主线时的第 293 件。以该件入队为零点，3.006 s 读超时，3.030 s 分部已经查到它，3.159 s 边缘重试，3.285 s 收到确认。这说明读超时不能证明总部未写入，重传必须沿用原业务键。

## 生产容量与阈值敏感性

单站每秒 60 帧，每帧产生 512 B 判定，留图均值按 500,000 B 估计。留图比例为 r 时，未加余量的每秒字节数为 `60 × (512 + r × 500000)`。乘以 1.2 后，按 8 bit/B 和 57,600 s 分别换算带宽和 16 h 缓存。这里的 43/399 只用于施压。

另用各折预测分数降低阈值 0.0005，直接累加入选 JPEG 的实际字节数。漏检由 15 降至 9，误报由 6 增至 21，合计从 11,034,406 B 增至 16,539,240 B。这项分析没有重训或测量网络性能。与上面的固定图长预算分开复核。

## 复算与重绘

从仓库根目录运行。前两项只用 Python 标准库，第三项在按[说明](../../../docs/quickstart.md)准备原始数据后再运行。

```shell
python -B -X utf8 demo/net_v3/audit_paired.py
python -B -X utf8 demo/publication/written/reanalyse.py --check
python -B -X utf8 demo/trials_v3/audit.py --lab-only
```

未取回原图时，第二项只校验清单指纹与冻结记录。指定 `--jpeg-root demo/data/kolektorsdd` 可强制校验全部 JPEG。

## 印刷图与数据来源

[报告图源](../../../docs/figures/)中的 SVG 对应图 1、2、3、4、6、7、9、10。图 5 使用数据集中的原图、模型输出及原标注，图 8 使用实验工作台截图，二者保留原始像素。归档绘图程序可用 Pillow 生成校对图，默认使用本机中文字体，输出到独立文件以保留报告插图。

图 4 中的确认和首见分别从每件入队计到收到持久化确认、分部查询首次成功，包含排队。表 9 相邻正文中的 450 ms 门槛则以单次上传请求从发送到确认的用时计。同一微批最多含 8 条判定，只贡献一次请求观测。

表 3 的 20 秒归档写入目标按[持续写入测试](../../acceptance.py#L300-L326)核验。断开 SAN-A 和 SAN-B 后，从断路至降级后新入队判定获确认分别为 14.028 s、13.732 s。图 10 的独立测试分别计量检测降级和随后单次写入的时间，无法从这两个时长推算连续停写时间。
