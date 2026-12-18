# 图 8　双线中断、备线恢复与批次追溯

[报告第四章](../docs/report.md) · [实验录像 MP4，2 分 22 秒](../docs/figures/MVQShow01.mp4) · [班次原始记录](../demo/evidence/v3/showcase/MVQShow01/session.json) · [原图与截图校验值](../demo/evidence/v3/showcase/latest.json)

**试验对象**　B 厂工件 `B/CAM01/MVQShow01-LOT/1`。两条虚拟线路均在两个方向注入 100% 丢包，随后仅恢复备线。下表按同一班次的网络快照核对操作网到总部处置服务的连通性。去程由边缘上传口到 `10.10.50.13/32`，回程到 `10.20.20.13/32`。

| 采样 | 主线应答 | 备线应答 | 去程 / 回程 | 处置状态 |
|---|---:|---:|---|---|
| 1　初始 | 5/5 | 5/5 | 主线 / 主线 | 两线均健康 |
| 3　双线中断 | 0/5 | 0/5 | 两端均无对应路由 | 本地出库返回 409，总部尚未归档 |
| 4　仅备线恢复 | 0/5 | 5/5 | 备线 / 备线 | 总部已收到原图，现场仍处于隔离 |

![图 8　加抽复核与解禁回执](../demo/evidence/v3/showcase/MVQShow01/stage-07.png)

## 录像与操作记录

录像由本班次的实际操作片段剪辑而成。约 00:45 可见现场拒绝出库，00:55 可核对备线恢复后的原图，01:12 起记录加抽、解禁和新出库申请，01:40 起核对退货追溯。以上为片内位置。判定时延和路由收敛时间按原始试验时间戳计算。

| 原始采样 | 可核验的操作和结果 |
|---|---|
| [1 · 开始当班检验](../demo/evidence/v3/showcase/MVQShow01/stage-01.png) | 分部工作台尚无该批次记录。 |
| [2 · 双线中断，分部复核](../demo/evidence/v3/showcase/MVQShow01/stage-02.png) | 边缘读取 `kos37/Part0`，原图与复核已保存，批次被隔离，总部尚未确认。 |
| [3 · 尝试出库](../demo/evidence/v3/showcase/MVQShow01/stage-03.png) | 出库请求返回 HTTP 409，现场留下拒绝记录。 |
| [4 · 备线恢复，总部查图](../demo/evidence/v3/showcase/MVQShow01/stage-04.png) | 同一工件在总部可查，两地留存的 JPEG 摘要一致。 |
| [5 · 总部签发加抽](../demo/evidence/v3/showcase/MVQShow01/stage-05.png) | 加抽单 `MVQShow01-EXTRA` 明确站点与批次，由分部领取。 |
| [6 · 分部提交独立样本](../demo/evidence/v3/showcase/MVQShow01/stage-06.png) | 第二幅 JPEG 为 `kos03/Part0`，有单独的推理结果与人工复核。 |
| [7 · 结案并反查退货](../demo/evidence/v3/showcase/MVQShow01/stage-07.png) | 执行解禁后出库返回 201。退货单 `MVQShow01-RETURN` 关联本批次、发货单和两幅图。 |

现场检查采用一幅已知折外真阳性和另一幅真阴性，分别核验原检与独立加抽，两幅原图均归档。模型统计取自[全部 399 幅视图](../demo/evidence/v3/vision/metrics.json)。故障恢复的十轮取样使用[独立性能试验](../demo/evidence/v3/campaigns/MVQ3C/summary.json)。

[按同一配置复测](../docs/live-lab.md) · [原始记录核验程序](../tools/check_network.py)
