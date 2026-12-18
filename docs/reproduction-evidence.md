# 复现实验的技术依据与证据索引

这份说明供检查源码、重建环境或复算数字时查阅。先按 [本机快速开始](quickstart.md) 准备原始数据，随后可按下表选择验证深度。归档实验号为 `MVQ3C`，图 8 试验批次为 `MVQShow01`。

| 要回答的问题 | 从哪里入手 | 复核终点 |
|---|---|---|
| 报告的数字是否可复算 | `python demo/trials_v3/audit.py --lab-only` | 核对原图、掩膜、模型、两端路由和逐条时间戳，已封存的 16 轮全部参与 |
| 换一台电脑能否得到同一裂纹判定 | 依 [数据导入器](../demo/data/fetch_kolektorsdd.py) 下载原始 ZIP，再按[单图推理步骤](quickstart.md)运行 CPU 模型 | `kos37/Part0` 对应留出折 3、判定 NG，与现场 JPEG 的 SHA-256 完全相同 |
| 双站业务在什么网络位置运行 | 查 [站内与跨站部署](../demo/net_v3/README.md) 和 [业务状态契约](../demo/operations/README.md) | A、B 操作员分别访问本厂，主管从总部查询两厂；复检记录和原图可由同一键找回 |
| 交换机、阵列等是否为真实测量设备 | 对照下文硬件选型和 [已记录的软件与来宾环境](../demo/evidence/v3/network/environment-lock.json) | 区分生产设计、虚拟设备配置与实际测得的时延、吞吐和恢复行为 |

[报告图表索引](../demo/publication/written/README.md)将正式试验、队列配对补测和离线敏感性分析分开列出，附各自的原始记录和检查命令。

## 1　摄像源、分割模型与工作负载

KolektorSDD 来自表面缺陷检测研究。教学实验保留原始 JPEG 与像素级官方掩膜，官方 ZIP 的 SHA-256 为 `65dc621693418585de9c4467d1340ea7958a6181816f0dc2883a1e8b61f9d4dc`。同一工件或相同 JPEG 哈希产生的样本放在同一隔离组；训练、选阈值、折外测试分别有成员清单。399 个视图身份对应 383 个不同 JPEG、48 个隔离组。折外预测、人工意见与官方标注分栏存储，避免用标注代替现场推理。[ViCoS 数据集及许可](https://www.vicos.si/resources/kolektorsdd/) · [原始论文](https://doi.org/10.1007/s10845-019-01476-x) · [三折清单](../demo/evidence/v3/vision/splits.json)

推理入口对 JPEG 解码、灰度缩放、通过 ONNX Runtime 的 CPU 执行提供程序计算、将预测掩膜还原至原图尺寸。现场按 JPEG 哈希选已登记折外模型。含新 JPEG 的实验必须保存模型版本与输入哈希，单图耗时也需注明线程、是否预热及计时边界。定位指标使用全部阳性图，包括漏检图。正式网络性能试验固定这份预测序列，同种子各配置接收相同输入；图 8 的独立试验在现场 CPU 上执行推理。[ONNX Runtime Python 官方示例](https://onnxruntime.ai/docs/get-started/with-python.html) · [推理源码](../demo/vision/infer.py) · [折外实测](../demo/evidence/v3/vision/metrics.json) · [现场时间线](../demo/evidence/v3/showcase/MVQShow01/session.json)

## 2　站内接入、岗位权限与网关冗余

相机采集、业务上传、只读用户、操作员和归档使用不同网段或服务入口。B 厂操作员的 VLAN 40 经过一对 VRRP 接入网关连接本地边缘服务；跨站出口另由 WAN 边界处理。实际权限由路由与 ACL，以及 HTTPS 服务端身份与操作校验共同确定。故障时应分别观察默认网关、WAN 邻居和岗位请求。VRRP 状态变化需要采样时间，不能把“首次看见新 Master”直接计作业务不可用时长。[VRRP 协议](https://www.rfc-editor.org/rfc/rfc9568.html) · [FRR 8.4 VRRP 实现说明](https://docs.frrouting.org/en/stable-8.4/vrrp.html) · [网关源码](../demo/net_v3/gateway.sh) · [真实岗位矩阵、连续探针和抓包](../demo/evidence/v3/network/lan-real-1)

| 调用方 | 业务入口 | 可核对的动作 |
|---|---|---|
| B 厂操作员 | `10.20.20.10:8447` | 离线复检、隔离、按批次拒绝出库 |
| A 厂操作员 | `10.10.20.10:8447` | 以独立身份提交同供应批的另一个工件 |
| 总部主管 | `10.10.50.13:8446`、`10.10.50.12:8448` | 签发工单、查原图，只有证据齐备时才能授权解禁 |
| 分部只读岗 | `10.10.50.11:8449` | 查新版批次、工单与物流。旧计时端口 8445 供连续性对照 |

部署脚本为本次实验证书、操作员与站点代理分别分发限权凭据。真实双站样本可用供应批 `SupplierABRelease01` 查回，两个工件分别预测 OK、NG，现场和总部核对了原图哈希；错误站点凭据被拒绝。[双站现场回执](../demo/evidence/v3/network/release/supplier.json) · [岗位网页验证](../demo/evidence/v3/showcase/live-workstations.json)

## 3　双 WAN、路由收敛与业务传输

两条 WireGuard 隧道提供独立加密路径；eBGP 交换业务前缀、BFD 观察邻接通断。应用判定、只读查询、工单控制与大图走相应的地址和队列，从业务地址检查正反两端实际转发路径。硬断和应用拥塞要区分：BFD 判邻居可达，归档 ACK 还受到队列与服务端持久化的影响。正反向路由须一起恢复，工件仍须等到总部落盘且被岗位查到，才能计入“首见”。[WireGuard 官方配置说明](https://www.wireguard.com/quickstart/) · [BFD 协议](https://www.rfc-editor.org/rfc/rfc5880.html) · [FRR 8.4 BFD 与路由协议联动](https://docs.frrouting.org/en/stable-8.4/bfd.html) · [策略源码](../demo/wan_policy.py)

在一次针对主线业务队列的故障中，ICMP RTT 约 16.5 ms，而实际业务 ACK 为 530.7 ms，总部本地请求 5.05 ms，主线队列为 66,632 B。连续观测后，判定与查询在注入后 2.530 秒被观察到切至 B。在另一场只暂停总部归档的测试中，健康 WAN 保持原路。根据样本识别故障类别时，需要同时看主备路径质量、总部响应和队列；这两个实验不能推出控制器可以诊断所有存储故障。[逐样本 SLO 决策](../demo/evidence/v3/network/policy-slo-2/observations.json) · [现有分流对照](../demo/evidence/v3/network/policy-split-2/observations.json) · [四类 WAN 注入](../demo/evidence/v3/network/wan-four-verified.json)

传输提供单次连接、持久连接、持久连接微批。取到首条时已有至少 8 条可立即成批；不足时最多等待 20 ms 合并，在一次请求中最多携带 8 条。20 ms 是组批等待，端到端延迟还包含排队、传输、提交与查询。服务器提交后逐键确认，断连接后使用原键重传。相同内容重试只产生一次业务效果，键相同而内容冲突须报错。[传输实现](../demo/quality.py) · [TLS 复用与重传实测](../demo/evidence/v3/network/transport-tls.json)

## 4　指标口径与复算

| 指标 | 起点与终点 | 证据及易混点 |
|---|---|---|
| 分部首见 P95 | 双端 FIB 确认走 B 之后到达的前 30 件；每件从分部入队计至分部只读岗位首次查询到总部记录 | 30 个值排序取第 29 个；断网时本地查询不进入样本。辅助 HQ 查询沿用宿主的旧端点观察口径 |
| 旧积压清空 | 以备线 FIB 恢复为起点，统计此前到达但尚未确认的工件，直到最后一项收到 ACK | 同时看回切 A 时仍待确认的旧件数。要比较备线能力，单列仅 B 窗口内的到达与确认速率 |
| 单向软故障和回切 | 分开记录注入命令、真实接口 qdisc、两端 FIB 与业务首见 | 种子 304 的备线 P95 为 0.574 秒，回切 A 后为 3.030 秒。两个窗口的结果分别披露 |
| 图像吞吐 | 在规定窗口按已确认图像字节数累计，再换算为 Mb/s | 元数据条数不等于原图数。旧版使用标注生成 52 次缺陷留图，新版折外预测产生 43 次 |
| RPO、RTO | RPO 对账故障前已确认事件；读写 RTO 至替代端能够提交新业务且只读岗可以查到 | 检测时间、首次查到工单、成功取图和新写可见各有时间戳，应按目标选择终点 |

输入顺序与图像清单在每轮的 `manifest.json`，逐键时刻、邻居与路由快照在同目录的 `trace.json`。每个新版用例保留 `result.json` 与 `trial.json`。十个种子的主方案全部验证，两个种子另做三项消融。图表可用 `python demo/trials_v3/plot.py demo/evidence/v3/campaigns/MVQ3C` 重建，需要 Matplotlib 及支持中文的字体；表格核验只用标准库。[协议与阈值](../demo/trials_v3/protocol.json) · [例：种子 201 原始数据](../demo/evidence/v3/campaigns/MVQ3C/201/block-01/slo) · [分组统计](../demo/evidence/v3/campaigns/MVQ3C/summary.json)

## 5　工单、存储与恢复

分部能离线隔离，但新签发的总部指令要等站点代理取回。指令、隔离版本和回执在事务中登记。加抽须来自不同样本，服务器校验样本身份、结论和归档条件，再允许解禁。本地保留已保存状态，总部元数据确认和原图归档有各自凭据。供应批关联两个生产基地，退货查回发货单、生产批、检验和处置。[操作规则](../demo/operations/actions.py) · [持久化和写入仲裁](../demo/operations/store.py) · [业务验收](../demo/evidence/v3/operations/acceptance.json)

iSCSI 把 SCSI 命令与数据承载在 TCP/IP 上。本课设用应用来宾充当发起端、存储来宾提供目标 LUN，Linux DM Multipath 按 WWID 识别通向同一设备的路径。双路径保护可达性；要恢复被删除或同时损坏的内容，还需要单独的恢复副本和一致性核对。[iSCSI 规范 RFC 7143](https://www.rfc-editor.org/rfc/rfc7143.html) · [DM Multipath 官方管理文档](https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/9/html/configuring_device_mapper_multipath/multipath-devices_configuring-device-mapper-multipath) · [QEMU 双路径单断证据](../demo/evidence/v3/operations/qemu-san-faults.json)

快照与写者仲裁记录用途不同。SQLite 的备份 API 提供一致的数据库副本；课程系统还检查事件链水位、原图摘要和原实例的写入权。过期快照通过独立增量恢复，并从保留副本补取缺失原图。原 VIP 实验中，QA 在 1.075 秒后查回工单与退货，1.498 秒时主管原图和岗位查询均可用，2.079 秒时新写退货在 QA 岗可见。该故障前已确认事件损失为 0，旧写者在线写入收到 HTTP 503。两台 QEMU 来宾共用物理宿主。[SQLite 备份机制](https://sqlite.org/backup.html) · [SQLite 原子提交](https://sqlite.org/atomiccommit.html) · [快照补账](../demo/evidence/v3/operations/stale-snapshot-reconciliation.json) · [原 VIP 接管与抓包](../demo/evidence/v3/operations/role-failover/summary.json)

## 6　生产选型如何对应实验

单站 4 台相机各按 15.4 W 预留，另计 30% 余量共 80.08 W，低于该配置默认的 370 W。[Cisco 交换机 PoE 预算](https://www.cisco.com/c/en/us/products/collateral/switches/catalyst-9000/nb-06-cat9k-swit-plat-faq-cte-en.html)

生产相机只在本地采集网内通信，使用静态地址且不设网关。[实验脚本](../demo/network.sh)为每站的相机节点配置了 .1 网关，跨网段访问由转发规则限制。现场按 256 GB 可用缓存预留，实验程序的 128 GB 待传图像上限和 128 MiB 磁盘余量保持不变。[容量计算](../demo/publication/written/reanalysis.json) · [队列实现](../demo/quality.py)

[图 9 的生产设计](../demo/publication/written/san.png)用双平面、双控制器，共四条路径。两个控制器同号端口接入同一个交换平面。缩比环境只验证到单个 LIO 目标的两条虚拟路径。

| 设计对象 | 在生产设计中核对什么 | 实验中的对应 |
|---|---|---|
| Basler a2A1920-51gmBAS | 核对分辨率、千兆以太网接口、供电；预算用设定工况 15 帧/s。每站四路 Mono8 原始有效负载为 4 × 1920 × 1200 × 8 × 15 ≈ 1.106 Gb/s | 相机命名空间逐张发送官方 JPEG。此原图回放与原始相机持续带宽的容量预算分别评估。[Basler 型号规格](https://docs.baslerweb.com/a2a1920-51gmbas) |
| Catalyst C9200L-24P-4X 与 x86 边界网关 | 交换机核对 PoE 预算、千兆下联与 10 GbE 上联；边界按 LAN 与双运营商口分别核算 | Linux bridge、802.1Q 子接口、nftables 与独立网络命名空间，隧道加解密由本机实际执行。[Cisco 系列数据表](https://www.cisco.com/c/en/us/products/collateral/switches/catalyst-9200-series-switches/nb-06-cat9200-ser-data-sheet-cte-en.html) · [Protectli 网关规格](https://protectli.com/product/vp4630e/) |
| PowerEdge R760xs | 核对拟配机型支持的网络适配方式，生产方案据此区分采集、业务、存储口 | 边缘 CPU 推理、应用来宾业务与 iSCSI 口隔离。实际 CPU、内存和来宾版本可查看环境清单。[Dell R760xs 手册](https://www.dell.com/support/manuals/en-uk/poweredge-r760xs/r760xs_ism_pub/nic-port-specifications?guid=guid-f6c38588-4b10-49d0-a401-bf43a9709d6c) |
| PowerStore 1200T、S5212F-ON、SFP28 DAC | 存储前端与发起端应经独立交换平面接入；S5212F-ON 有 12 个 SFP28 端口，需另核对适配器、线缆、阵列端口与配对方式 | 两个虚拟数据平面访问同一 LUN，另一 virtio 设备保存独立副本。实测不代表实体阵列的控制器故障能力。[Dell PowerStore 独立 iSCSI 交换机布线说明](https://www.dell.com/support/kbdoc/en-us/000195923/powerstore-appliance-port-pairs-are-connected-to-the-same-data-switch-error-when-multiple-independent-iscsi-switches-are-used) · [Dell S5200 系列端口表](https://i.dell.com/sites/csdocuments/product_docs/en/dell-emc-networking-s5200-series-specsheet.pdf) |

如需精确复原软件包，可在 `demo` 下执行 `python net_v3/environment.py --install-args host --from-lock evidence/v3/network/environment-lock.json` 打印带版本的安装命令。将 `host` 换成 `app` 或 `san` 得到各自角色的命令。镜像版本与完整 SHA-256 固定在部署脚本内；已配置的旧实例应按网络手册的升级入口先备份并迁移。[环境版本](../demo/evidence/v3/network/environment-lock.json) · [QEMU 启动脚本](../demo/storage.sh) · [完整实验手册](lab-manual.md)
