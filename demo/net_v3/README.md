# 双基地网络与传输复现

本工程在 WSL 2 的 Linux 网络命名空间内搭建两个基地，iSCSI 目标和总部应用各运行在一台 QEMU 来宾。原始地址、流量与 SAN 布局见[网络配置与排查](../网络拓扑与排查.md)。以下命令在 WSL Ubuntu 24.04 的工程 `demo` 目录用 root 执行。首次 `lab.sh up` 下载并校验 621,284,352 字节的固定镜像，来宾从 Ubuntu 软件源安装 iSCSI 组件。

## 工作站与网络

| 工作站 | 网络身份 | 允许访问 |
| --- | --- | --- |
| 总部主管 | `mvq-supervisor`，总部 VLAN 30，10.10.30.10 | 10.10.50.13:8446 管控，10.10.50.12:8448 原图，以及原有查询 |
| 分部操作员 | `mvq-operator`，分部 VLAN 40，10.20.40.10 | 10.20.20.10:8447 本站业务 |
| 分部复检 | `mvq-qa`，分部 VLAN 30，10.20.30.10 | 10.10.50.11:8449 工单只读，8445 旧查询 |
| 分部边缘同步 | `mvq-edge`，分部 VLAN 20 | 10.20.20.13 → 10.10.50.13:8446 拉取工单、上传回执；10.20.20.12 → 10.10.50.12:8448 上传原图 |
| 总部基地 A 的产线操作员 | `mvq-operator-a`，总部 VLAN 40，10.10.40.10 | 10.10.20.10:8447 本站边缘。A 站点凭据和边缘数据库单独生成 |
| A 厂边缘同步 | `mvq-hqedge`，总部 VLAN 20，10.10.20.10 | 本地经总部路由器到 10.10.50.13:8446 传事件与回执，到 10.10.50.12:8448 传原图 |

在具有 WSL 依赖、三折 ONNX 文件和视觉 Python 环境的机器上，统一入口为 `bash v3.sh doctor`、`bash v3.sh up`、`bash v3.sh status`。初次启动依次建立网络与存储、岗位网关、总部与双厂服务、四个浏览器岗位。已有较早版本服务正在运行时，健康检查只确认端口可用；升级代码请在维护窗口执行以下分步命令。两站首次开通与已有总部数据库迁移均有现场回执。本次发布后只读复核了软件及源码，没有再次关闭全套环境做空盘重装。

```bash
bash lab.sh up
bash lab.sh gateway up
MVQ_EDGE_PYTHON=/var/cache/mvq-v3-vision/bin/python \
MVQ_MODEL_DIR="$PWD/evidence/v3/vision" bash lab.sh operations up
bash lab.sh operations status
bash net_v3/site_a.sh up
bash net_v3/site_a.sh status
```

总部控制、只读和图片进程使用应用来宾真实归档挂载上的同一数据库。独立备份卷保存授权状态与备份。两个物理位置的实际机房故障域仍需线下验证。主机上的 `/var/tmp/mvq-course-demo/operations-v3` 为实验私有运行目录，角色凭据在部署时生成。浏览器只连接工作站代理。站点同步进程持有自己的凭据，从边缘发起双向业务需要的 HTTPS。

分部生产 VLAN 的默认网关为 10.20.40.1。两台接入路由器各有生产与上联端口，FRR 的 VRRPv3 分别管理生产段与上联段的两个虚拟地址。运行 `bash lab.sh gateway failover` 会同时断开主路由器的两条接入线；`restore` 恢复这两条线。读取 `gateway status` 并从工作站做 HTTPS 请求可以分别确认控制平面和转发。查看采集在操作员网卡上的数据包能核对目的虚拟 MAC。具体实现依据见 [FRRouting VRRP 手册](https://docs.frrouting.org/en/stable-8.4/vrrp.html)。

A 操作员代理从 `/var/tmp/mvq-course-demo/operations-v3/site-a/operator.json` 取得单站凭据，使用同目录 `edge.crt` 验证 A 的 HTTPS 服务。A 的同步进程以 `edge:A` 身份向总部提交事件；总部与分部 B 的相同供应批通过 `/v3/trace?id=<供应批>` 检索。两个操作员站点各自点开本地边缘服务，主管在总部查看两条现场采集及归档原图。

### HQ 版本部署

`lab.sh operations up` 先将服务、对账和存储模块上传至隔离目录并逐文件核验，再停掉现场同步和旧版写入者。部署脚本检查原主库、独立盘授权数据库的谱系、提交序号和摘要，复核已有站点游标，保存升级前源码及两个 SQLite 在线备份，然后启用增量恢复日志。新版本通过原子替换服务目录链接生效。需要审核时读取主机 `operations-v3/last-deploy.json`，其中记录旧版本、备份位置、升级前后提交点和新版本。原历史质检数据通过 `--legacy-db` 只读连接。已失去写入资格的旧主会在迁移前被拒绝。近期备份与封锁/接管步骤由工单服务的恢复工具负责。

## 业务选路与传输

| 开关 | 行为 |
| --- | --- |
| `bash lab.sh policy static\|adaptive\|split\|slo` | 原三种模式继续作为对照。`slo` 要求两条 BGP/BFD 正常、备线质量正常，结合三个不同的已确认请求、总部本地 HTTPS 和主线队列字节数识别业务拥塞。指标过期后保留已有路径决策，硬断仍由 FRR 收敛。 |
| `bash lab.sh transport legacy\|persistent\|batch` | 分部单次 TLS、复用 HTTP/1.1 连接、同连接微批。微批最多 8 条，未满时最多等待 20 ms 组批。传输、远端持久化、重试及队列等待另行计时。 |
| `bash network.sh wan a upstream-delay\|downstream-delay\|bandwidth\|jitter\|up` | 单方向 160 ms、2 Mb/s 或延迟抖动。每次注入交替使用新 qdisc handle，确保上一场景的带宽参数被清除。 |

微批归档在一个 SQLite 事务内校验、写入并提交，随后返回逐键确认。边缘核对所有返回键，再在本地事务记录确认。连接中断后按原业务键重传。服务端明确返回未实现的批处理接口时，客户端在 60 秒回退窗口内沿用旧上传。原图保持独立通道，控制面和图片口各自执行角色与请求类型校验。

## 重现实验

本次部署的软件与硬件版本见[环境锁](../evidence/v3/network/environment-lock.json)，包含 18 个 WSL 宿主直接依赖、10 个应用来宾依赖、6 个 SAN 来宾依赖、两个客体的加速方式及推理栈。两台来宾均使用 KVM，每台 2 vCPU、1,536 MiB。基础镜像的固定摘要由首次引导记录确认。锁中列出的 apt 包仍需对应版本的仓库或软件包副本。正式实验期间可从 Windows 的 `demo` 目录只读核验已部署环境。

~~~powershell
python net_v3/environment.py --check-lock evidence/v3/network/environment-lock.json
python net_v3/environment.py --install-args app --from-lock evidence/v3/network/environment-lock.json
python net_v3/environment.py --check-lock evidence/v3/network/release/environment-release.json --require-source-match
~~~

第二条命令打印对应角色的精确安装参数。视觉依赖的实装版本为 NumPy 2.5.5、Pillow 12.3.0、ONNX Runtime 1.23.2。锁中另有 WSL 的 FRR 和 SQLite 版本以及两个来宾内核版本。

最后一条以双站发布后的运行环境和 15 个工程源码文件为基准核验。接管试验恢复后，总部应用来宾当前部署的五个业务模块与本地发布源码逐文件一致，`v3.sh doctor` 同时验证了模型文件、ONNX Runtime、虚拟化与网络工具。[双站发布清单](../evidence/v3/network/release/environment-release.json) · [来宾源码与启动检查](../evidence/v3/network/release/deployed-code.json)

单次只让一个执行器注入链路或 SAN 故障。每次复测选择新的批次和目录，保存本轮的环境与运行号。以下试验使用独立样本，上述两个工作站、总部应用和分部边缘均须在线。

~~~bash
python3 net_v3/check_transport.py --out evidence/v3/network/repeat-tls.json
python3 net_v3/check_lan.py --out evidence/v3/network/repeat-lan
python3 net_v3/check_business_policy.py --mode slo --batch RepeatSlo --out evidence/v3/network/repeat-slo
python3 net_v3/check_business_policy.py --mode split --batch RepeatSplit --out evidence/v3/network/repeat-split
python3 net_v3/check_wan.py --out evidence/v3/network/repeat-wan.json
python3 net_v3/prove_oof.py --batch RepeatOOF --out evidence/v3/network/repeat-oof.json
python3 net_v3/prove_supplier.py --tag RepeatSupplier --out evidence/v3/network/repeat-supplier.json
~~~

## 本轮证据

| 验证 | 结果 | 文件 |
| --- | --- | --- |
| 冻结源码独立重建 | 两个站点归档 32/32 条、8 张原图均通过哈希。双 WAN 中断时重启保留 20 条，两个提交后丢 ACK 用例通过。单个 iSCSI 路径掉线时的归档恢复分别为 13.4793 s、13.7071 s，独立卷还原 20 条。 | [旧版冒烟](../evidence/v3/network/baseline/smoke.log) · [恢复与备份](../evidence/v3/network/baseline/LegacyRecoveryV3/summary.json) |
| 分部接入冗余和角色 | 8 项允许/拒绝符合矩阵。停主后 2.724 s 首次同时观察到备用两个接口均为 Master 且 HTTPS 成功，本轮持续探测均返回 200。 | [岗位矩阵、逐次请求和双路由状态](../evidence/v3/network/lan-real-1/summary.json) |
| 真实业务拥塞 | 主线 ICMP RTT 16.5 ms、BFD 正常；一个决策样本里业务 ACK 530.7 ms、总部本地 5.05 ms、主线队列 66,632 B。故障起点后 2.530 s 观测到 `slo` 将判定与查询切至 B；原 `split` 在对应阶段保持 A。单独暂停总部归档时，两臂均保持 A。两臂为故障机理验证，主效应以正式配对试验为准。 | [SLO 逐样本](../evidence/v3/network/policy-slo-2/observations.json) · [原分流对照](../evidence/v3/network/policy-split-2/observations.json) |
| 四种链路故障 | 记录两个 ISP 出口实际参数、真实 RTT、双 BFD 与 FIB。恢复时再次核对两个方向均为 8 ms，无残留限速与抖动。此处 2 Mb/s 表示限速参数。 | [复核后有效轮次](../evidence/v3/network/wan-four-verified.json) |
| TLS 与幂等 | 两次单条与一次八条上传共用一条 TLS 连接；注入提交后丢 ACK，重连后 11 个键仍各一份。测试使用真实本机 TLS 和独立 SQLite。 | [传输测试](../evidence/v3/network/transport-tls.json) |
| 模型预测进入现场链路 | 两基地发送 `kos01/Part5` 和 `kos05/Part1` 两个预测与标注相反的样本。4/4 条归档判定符合折外预测，只留两张预测缺陷图，两图哈希通过。 | [双站模型接入](../evidence/v3/network/oof-live.json) |
| 旧主升级 | 纪元 1、旧账本 14 条、分部确认游标 11 的账本经核验后迁移。旧源、旧主库和授权库保存在备份卷。迁移前后同一账本摘要，增量恢复日志已启用。 | [现场迁移回执](../evidence/v3/network/release/deploy.json) |
| 两站同供应批 | A、B 两个独立操作员工作站用真实 ONNX 分别处理一张工件图，得到 A 站 OK 和 B 站 NG。总部按 `SupplierABRelease01` 关联两个厂内批次，两张归档原图通过哈希复核，分部凭据在 A 端返回 401。 | [两站供应批追溯](../evidence/v3/network/release/supplier.json) |

`policy-*-1` 的第一次运行在切换队列类型时被内核拒绝。首次 `wan-four.json` 的抖动阶段继承了上一阶段的限速。接入 A 的首轮出现 HQ 网桥自动更换 MAC 导致原岗位缓存陈旧，后续固定了网桥地址并刷新实验终端的网关邻居项。这些记录保留供排查，有效比较使用表中链接。用于局部输送的合成负载、折外标签轨迹与实时 ONNX 工序分别标识。
