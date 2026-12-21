# 三地验证工程

[部署与恢复](v4/manual.md) · [批次操作](v4/edge_notes.md) · [总部写权](v4/hq_notes.md) · [实验索引](v4/verification.md)

以下内容记录最初的双站试验。三地服务另按上述手册运行。

# 双基地网络与岗位服务实现

B 厂的检查记录 `B/CAM01/MVQShow01-LOT/1` 来自换向器图像 `kos37/Part0`。当时两条广域链路都已断开。沿这条记录可以看到三个不同的决定：模型认为哪里有裂纹、操作员如何处置生产批，以及总部何时有足够依据授权放行。试验记录保留了各次请求、响应和两端状态。[七阶段现场记录](evidence/v3/showcase/MVQShow01/session.json) · [实验结果索引](evidence/README.md)

## 批次状态与原图归档

| 环节 | 从哪个实现读起 | 可核对的行为 |
| --- | --- | --- |
| 现场输入与推理 | [工作站代理](workstations/console.py) · [CPU 推理](vision/infer.py) | 操作台把 JPEG 送到本厂服务。业务端调用 `RoutedPredictor`，按图像摘要为已知样本选择留出折模型。ONNX 输出经阈值处理，得到模型版本、判定、原图坐标框和原图摘要。 |
| 本地复核与拦截 | [业务动作](operations/actions.py) · [事务与状态](operations/store.py) | `inspection()` 保存预测和原图，`review()` 另记人工意见。模型或人工判 NG 都能使批次进入 `held`。断网时 `shipment()` 仍将出库拒绝写入本地数据库，并返回 HTTP 409。 |
| 总部工单与边缘回执 | [HTTPS 接口、控制与图像同步](operations/service.py) · [工单签发与执行](operations/actions.py) | `sync_control()` 同步事件、指令和回执，`sync_images()` 另行确认原图。总部用 `issue()` 签发指令，边缘用 `apply_command()` 核对当前风险。相同指令重试复用既有结果，同键改内容返回冲突。 |
| 发货与退货 | [发货、退货登记和追溯](operations/actions.py) | 成功发货后，`return_shipment()` 将退货单关联到已发货记录。`trace()` 给出直接关联的生产批，再按供应批找出两厂可能受影响的其他生产批。 |

**独立加抽通过后，批次仍处于隔离。** 边缘收到加抽单先回 `awaiting_sample`。另一条检查须绑定该工单，沿用同一 JPEG 会返回 409。图 8 班次的两次采集来自不同工件 `kos37` 和 `kos03`。接口按同站、同批、工单关联及原图摘要检验加抽输入；现场的实体工件身份还需岗位核对。操作员复核通过且风险记录仍匹配，才产生 `sample_ok`。总部随后签发放行，边缘再次核对，执行后返回 `applied`，此时批次才恢复为 `open`。若分部离线期间又发现缺陷，边缘会返回 `rejected_stale`，继续拦截出库。[状态计算](operations/store.py) · [实际回执与退货反查](evidence/v3/operations/return-trace.json)

## 网络、传输和存储模块

| 报告中的设计 | 代码入口 |
| --- | --- |
| 双站局域网、岗位权限和双 WAN | [网络拓扑搭建](network.sh) 配置网络命名空间、VLAN、按业务划分的地址与双 WireGuard；[B 厂接入网关](net_v3/gateway.sh) 配置 VRRP。[选路控制器](wan_policy.py) 的 `Policy.quality_decision()` 决定路径，`business_fibs()` 从两端转发表核对业务的去回程。 |
| 恢复后及时传递判定并清理积压 | [传输实现](quality.py) 的 `MetadataScheduler`、`MetadataConnection` 与 `metadata_worker()` 分别负责调度、连接与判定上传。性能试验固定同一种子的预测负载，[运行器](trials_v3/campaign.py) 调用 [故障与岗位观察程序](verify_split.py) 记录入队、确认和首次查见。 |
| 双路径存储与单写者接管 | [iSCSI 存储搭建](storage.sh) 建立双路径的实验卷。[事务存储](operations/store.py) 中的 `snapshot()` 核验备份，`freeze_writer()` 撤销原写入权，`promote()` 提升接管方。[恢复对账](operations/reconcile.py) 补齐过期快照缺少的事件和原图。 |

## 如何运行

已有实验环境时，在 WSL 的 `demo` 目录依次运行下列命令。首次部署的依赖、数据下载、虚拟存储初始化和停止方法见[复现实验手册](../docs/lab-manual.md)。`up` 会启动 A、B 厂复检台、总部质量台和网络观测台，并打印四个本地地址。[启动入口](v3.sh)

```sh
bash v3.sh doctor
sudo bash v3.sh up
sudo bash v3.sh status
```

只阅读实验结论时，可直接打开[结果和原始证据](evidence/README.md)。如需在本机复核已有文件，从仓库根目录运行 `python demo/data/fetch_kolektorsdd.py` 取得官方 JPEG 与掩膜，再执行 `python demo/trials_v3/audit.py --lab-only`。后者读取归档文件并重算指标，无须启动网络实验。[数据获取脚本](data/fetch_kolektorsdd.py) · [离线核验脚本](trials_v3/audit.py)
