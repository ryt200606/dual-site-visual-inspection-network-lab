# 双基地质检工程复现实验手册

[GitHub 实验源码、教师阅读路线与复现说明](https://github.com/ryt200606/dual-site-visual-inspection-network-lab)

[复现实验的技术依据与证据索引](https://github.com/ryt200606/dual-site-visual-inspection-network-lab/blob/main/docs/reproduction-evidence.md) 按协议、设备、源码和测量口径提供复核入口。

## 1　五分钟看懂一次班次

交付目录里的《质检处置_连续实操.mp4》是从同一个浏览器连续录制的现场操作。《质检处置_离线实测回放.html》可双击查看七个时刻，断开互联网也可播放。打开回放第二步和第四步，对照工件 `B/CAM01/MVQShow01-LOT/1` 在分部与总部的可见状态。录像选择已知折外真阳性和另一张真阴性演示处置，模型总体精度使用全部 399 幅视图另行评价。

在联网工作站中，岗位通过自己的 VLAN 及 HTTPS 访问系统。浏览器连接的四个本机端口分别代理岗位身份，A、B 复检台共用相同页面和各厂独立身份。复检台看本厂持久化的原图和复核意见，总部质量台签发加抽与解禁，观测台以只读身份查看总部记录与本机路由观测。手机尺寸的网页和单文件回放适合屏幕投影。实际客户、货物和工厂均由带编号的教学记录代表。

| 岗位 | 本机入口 | 对应路径与职责 |
|---|---|---|
| B 厂复检 | http://127.0.0.1:8871/ | `mvq-operator`，VLAN 40 → B 厂服务 `10.20.20.10:8447`，断 WAN 后仍可读原图、复核与尝试出库 |
| A 厂复检 | http://127.0.0.1:8874/ | `mvq-operator-a`，总部侧 VLAN 40 → A 厂独立边缘 `10.10.20.10:8447`。可登记与 B 厂相同供应批，工件键以 A 开头 |
| 总部主管 | http://127.0.0.1:8872/ | `mvq-supervisor`，VLAN 30 → 总部控制 `10.10.50.13:8446`、归档图像 `10.10.50.12:8448` |
| 网络观测 | http://127.0.0.1:8873/ | `mvq-qa` → 总部只读 `10.10.50.11:8449`。管理面提供双向业务选路、BFD 与独立队列观测 |

## 2　启动已有本机环境

在已克隆或解压的工程 **demo** 目录打开 PowerShell。Windows 使用 WSL2 Ubuntu-24.04，网络和来宾运行在该发行版。若已有环境，只查询当前岗位可直接执行 `status`。首次启动先完成下节依赖准备，再按下列顺序操作。初次重建需联网下载镜像和安装系统包，已保留缓存的机器直接复用。

~~~powershell
wsl -d Ubuntu-24.04 -u root --exec bash v3.sh doctor
wsl -d Ubuntu-24.04 -u root --exec bash v3.sh up LiveDemo
wsl -d Ubuntu-24.04 -u root --exec bash v3.sh status
~~~

本机源码和数据集位于 Windows 工作区；WSL 内的角色数据库、证书和 PID 由启动脚本生成在 `/var/tmp/mvq-course-demo/`。全量角色凭据只用于部署，各岗位使用独立凭据；浏览器端不持有服务令牌。QEMU 云镜像、应用来宾、SAN 来宾及备份卷位于 `/var/cache/mvq-san/`。运行 `bash storage.sh status` 可查实际多路径。访问已有工作台后点“刷新数据”，复现时使用新的工件键、批号与运行号。需要停机时在 demo 下执行 `wsl -d Ubuntu-24.04 -u root --exec bash v3.sh down`。关停期间岗位不可访问。

### 干净机器的依赖

安装前可从[软件与环境版本清单](../demo/evidence/v3/network/environment-lock.json)检查 Windows、WSL 与两台来宾的直接依赖。在 demo 下执行 `python net_v3/environment.py --install-args host --from-lock evidence/v3/network/environment-lock.json` 可打印带准确版本的包安装命令；`app` 和 `san` 分别对应两台来宾。公开克隆仅附原图清单，下面的数据命令使用已装 Pillow 的视觉虚拟环境下载并校验原 JPEG 和官方掩膜；完整教学包可用同一命令校验已有文件。

在 Ubuntu 24.04 的 demo 目录执行下列命令。WSL 内核需要 veth、802.1Q、bridge、VRRP macvlan、WireGuard、HTB、NetEm；虚机优先使用 KVM，TCG 可用于功能检查，时延应重新标明环境。镜像脚本锁定 Noble 20261017，完整 SHA-256 为 `04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94`。脚本检查下载内容后才建立来宾盘。两台来宾分别提供 target 和 initiator，后者的另一个 virtio 卷用于恢复。CPU 推理只需安装运行依赖；重放交付录像或查验纸面结论无需安装训练环境。

~~~bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv openssl curl iproute2 iputils-ping nftables wireguard-tools frr tcpdump tshark qemu-system-x86 qemu-utils cloud-image-utils ovmf openssh-client
sudo python3 -m venv /var/cache/mvq-v3-vision
sudo /var/cache/mvq-v3-vision/bin/python -m pip install -r vision/requirements-linux.lock
/var/cache/mvq-v3-vision/bin/python data/fetch_kolektorsdd.py
sudo bash v3.sh doctor
sudo bash v3.sh up ClassDemo
sudo bash v3.sh status
~~~

两种分发都附三折模型与逐图结果。从 Windows 浏览器选原图时，打开当前仓库的 `demo/data/kolektorsdd`；网页只传 JPEG，预测叠加由工作站复算。若自建 Python 环境，可在 WSL root 会话中将 `MVQ_EDGE_PYTHON` 指向其 Python 的绝对路径，`MVQ_MODEL_DIR` 指向包含三折模型和 `model-routing.json` 的目录。工程内的[网络部署说明](../demo/net_v3/README.md)、[视觉说明](../demo/vision/README.md)、[处置 API](../demo/operations/README.md)给出独立运行入口。

## 3　用一个新批次现场验证

下表以运行号 `Lab42` 为例。工件键中的站点、相机、采集批、序号确定一条记录；生产批和供应批是独立字段。重新演示时将表中所有 `Lab42` 换成新的标识。先打开各岗位。命令以在 WSL 的 demo 目录执行为例，各条只操作课程网络。

| 步骤 | 岗位和动作 | 当场核对 |
|---|---|---|
| 1. 切断双线 | 依次执行 `bash network.sh wan a down`、`bash network.sh wan b down`。在观测台刷新或执行 `bash network.sh policy-json` | 两端到目标业务前缀已无可用路径后再采图 |
| 2. 分部发现 | 复检台“采集工件影像”。工件键 `B/CAM01/Lab42-LOT/1`，生产批 `Lab42-LOT`，供应批 `Lab42-SUP`，来源 `kos37/Part0`，选 `demo/data/kolektorsdd/kos37/Part0.jpg`。在“登记人工复核”填写 `Lab42-R1`、确认缺陷与观察依据 | 页面调出原 JPEG 和预测区域，显示模型分数、耗时与版本；分部批次已隔离，总部记录尚缺 |
| 3. 拒绝出库 | 分部提交 `Lab42-BLOCK`、同批次和模拟去向 | 请求收到 409，拒绝事件留在本地，同一批次可继续检验 |
| 4. 总部接手 | 只执行 `bash network.sh wan b up`，保持 A 断开。等判定和图像路径为 B，在总部选 B 基地，刷新至同一工件原图已归档并能打开，再签发加抽 `Lab42-EXTRA` | 总部已确认与原图已归档分别变化。核对原图摘要；等分部工单显示“已领取，待加抽”再拍第二件 |
| 5. 分部加抽 | 对同生产批采集 `B/CAM02/Lab42-LOT/2`，上传独立的 `kos03/Part0.jpg`，来源 `kos03/Part0`，关联工单 `Lab42-EXTRA`。登记 `Lab42-R2` 为复核 OK | 第二幅图实际推理，回执和原图回到总部。若使用其他样本，应按实际结论维持隔离或继续加抽 |
| 6. 结案 | 总部等加抽单显示“加抽复核通过”且第二张原图已归档，签发 `Lab42-REL` 授权解禁。分部该单显示“已执行”后，用新单号 `Lab42-SHIP` 出库；总部查到发货单后再登记退货 | 此次新出库返回 201；重复提交曾被拦截的 `Lab42-BLOCK` 仍返回原拒绝结果 409 |
| 7. 退货反查 | 总部登记 `Lab42-RET`，关联 `Lab42-SHIP`。在业务追溯查询该退货编号或供应批号 | 找回发货、生产批、工件、复核与处置；点击相应批次下的工件查看原图。如需双基地追溯，在 A 厂复检台另采一条 A 厂工件，登记同一供应批，到总部按供应批查两厂；主管顶部可切换基地。最后执行 `bash network.sh wan a up` 和 `bash network.sh wan b up` |

在 [双基地实测 SupplierABRelease01](../demo/evidence/v3/network/release/supplier.json) 中，A、B 岗位对同一供应批的两个现场样本分别给出 OK、NG，总部能查回两厂各自的原 JPEG。

在故障前已保存的本地工单可离线继续执行，总部断线期间新发工单列为待送达。配送失败可以原键重试；同一键更换内容会被拒绝。历史物流关系缺失时按未登记展示。更多边界和证据位置见业务验收清单。

结束或中途退出时，在 WSL 的 demo 目录先执行 `bash network.sh wan a up`、`bash network.sh wan b up`，再用 `bash network.sh status` 核对两个隧道、用 `bash network.sh policy-json` 核对业务路径。需要关停时执行 `bash v3.sh down`。

## 4　复算网络与视觉结果

直接打开 [本轮协议](../demo/trials_v3/protocol.json) 和 [本轮汇总](../demo/evidence/v3/campaigns/MVQ3C/summary.json)。旧版 20 轮长测沿用冻结证据 `demo/evidence/runs/MVQPowerIndexed/`。新旧数据跨日期且缺陷留图数有差异，不能将两份中位数相减作为因果收益。

新版每个种子重放 399 幅原 JPEG、固定折外预测和到达计划，43 条模型预测 NG。每个比较块核对同种子的输入 SHA。主方案覆盖 201–205 和留出 301–305。只在 201、205 插入三个新版传输或调度消融，即共 16 个用例。最近秩 P95 取双端 FIB 收敛后最早到达的 30 个工件，在分部岗位首次读到总部记录的延迟；本地离线读单列。辅助 HQ 计时沿用宿主端旧查询观察者；新版主管操作和权限另从总部真实岗位命名空间验证。旧件清空指进入该窗口之前未 ACK 工件的最后确认，还须核对切回主线时剩余的旧件数。响应未达、路径异常、供电窗口缺失和性能超标应随批次披露。

在 WSL 的 demo 目录执行 `python3 trials_v3/campaign.py summary MVQ3C` 可从所封存的 trial 表重算分组。有需要时，在工程根运行 `python -X utf8 demo/trials_v3/audit.py --lab-only`，可从逐条 trace 再计算并比对。每个样本的 `manifest.json` 含输入，`trace.json` 含边缘、两个查询端、队列与路由采样，`result.json` 保存阶段结果。机制和路径专项的 PCAP、逐接口 qdisc、TLS 探针与失败诊断都在 `demo/evidence/v3/network/`。

今后若改动传输、策略或到达调度，才启动相应长测。在 Windows 的 demo 目录，一终端运行 `python trials_v3/host.py evidence/v3/campaigns/NewV3`，另一终端运行以下命令。只测特定种子可追加 `--seed 201`。同一实验网络同一时刻只运行一套故障注入。结束后在 Windows 创建 `evidence/v3/campaigns/NewV3/host/finish` 停止供电采样。保持原始目录可以逐轮追溯。

~~~powershell
wsl -d Ubuntu-24.04 -u root --exec python3 trials_v3/campaign.py run NewV3
~~~

独立推理采用 `python -m vision.infer evidence/v3/vision data/kolektorsdd/kos37/Part0.jpg`。已知 JPEG 通过无标签的哈希表选择留出模型，未知图使用登记的第一折。指标含 399 个身份、383 个不同 JPEG；52 个官方阳性视图参与定位评价，漏检视图也计入。推理后再与原标注比对，人工复核有独立字段。本次网络长测固定预测，现场实操另行记录在线推理和网络同时工作。重训参数和防泄漏成员见视觉说明。

## 5　故障、回滚与证据检查

- VRRP 专项覆盖分部操作员 VLAN 40 与其上联。站内接入故障用 `bash lab.sh gateway failover`，恢复用 `bash lab.sh gateway restore`。用 `gateway status` 检查两个 VRRP 实例，再核对 WAN 邻居。按持续岗位请求判断实际中断，VRRP 角色首次被观测到的时间另列。
- 隧道或出口故障退出后恢复 A、B 两路，同时核对实际 qdisc、双向 FIB 与 BFD。要回到旧传输，执行 `bash lab.sh transport legacy`；固定分流使用 `bash lab.sh policy split`；新传输可选 `persistent` 或 `batch`，新选路为 `slo`。正式长测期间保持配置由唯一执行器控制。
- 归档慢或空间满时先看总部本地探针与边缘待确认队列。切 WAN 后若远端归档仍不持久，数据继续排队。受限卷实测见 [容量记录](../demo/evidence/v3/operations/capacity.json)。
- 恢复服务前先核对快照和授权水位。旧快照必须从独立事件日志补齐，同时用摘要核实缺失图。成功提升后，旧主再次写入应被拒绝；复用原服务入口查返回单、工件、图像，再提交新记录。缺事件或缺图时保留隔离。RPO 用故障前已确认而接管时实际缺少的记录数表示，RTO 应写明计时终点是读恢复还是读写均恢复。证据见 [真实独立卷](../demo/evidence/v3/operations/qemu-san-faults.json) 和 [过期快照补账](../demo/evidence/v3/operations/stale-snapshot-reconciliation.json)。实际岗位也经同一套服务入口检查了实验恢复库。QA 在 1.075 秒后读回工单和退货，主管原图及岗位查询在 1.498 秒后齐备，新写退货在 QA 可见用时 2.079 秒（本轮读写 RTO）；已确认 RPO 为 0 个事件。两台 QEMU 来宾仍共享物理宿主。
- [课程材料证据清单](../demo/publication/sources.json) 将各项指标与原始记录对应起来。按报告问题查阅时，可直接打开[实验证据索引](../demo/evidence/README.md)。
