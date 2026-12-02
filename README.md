# 面向双基地制造的视觉质检、批次处置与网络故障恢复设计

这是计算机网络课程设计的实验源码与实测证据。一个分厂发现裂纹并隔离该批产品，两条广域网都中断时仍能复检和拒绝出库。备线恢复后，总部收图、要求加抽、核对第二幅图和执行回执，再授权解禁。实验在一台 Windows 电脑的 WSL2 网络命名空间和两台 QEMU 来宾上完成。

## 老师从哪里开始读

| 阅读路线 | 源码和实测材料 | 值得核对的问题 |
|---|---|---|
| 先看结案的工件 | [39 秒连续实操录像](deliverables/质检处置_连续实操.mp4) · [同次操作的七步数据](demo/evidence/v3/showcase/MVQShow01/session.json) | 记录 `B/CAM01/MVQShow01-LOT/1` 何时只能在分部查询？何时总部才有原图？ |
| 阅读一次本地判定 | [CPU 推理](demo/vision/infer.py) · [折外预测与指标](demo/evidence/v3/vision/metrics.json) | 原图如何选模型？模型漏掉裂纹时，人工意见单独保存在哪里？ |
| 跟随业务写入 | [业务状态与出库规则](demo/operations/actions.py) · [权限与 HTTPS 接口](demo/operations/service.py) · [事务和写入权](demo/operations/store.py) | 分部离线时谁能隔离？同一工单重传为什么只执行一次？ |
| 沿着数据包看网络 | [VLAN、ACL 与双 WAN](demo/network.sh) · [VRRP 接入网关](demo/net_v3/gateway.sh) · [选路控制器](demo/wan_policy.py) · [岗位与故障专项](demo/net_v3/README.md) | BFD 正常时，如何区分主线业务队列积压和总部归档变慢？ |
| 核对恢复时延 | [传输与逐键确认](demo/quality.py) · [到达计划和观测](demo/verify_split.py) · [登记协议](demo/trials_v3/protocol.json) · [逐轮结果](demo/evidence/v3/campaigns/MVQ3C/summary.json) | 首见 P95、备线确认速率、旧件清空各用哪个时刻？ |
| 检查灾备接管 | [存储建模](demo/storage.sh) · [快照对账](demo/operations/reconcile.py) · [SAN 单断记录](demo/evidence/v3/operations/qemu-san-faults.json) · [过期快照实测](demo/evidence/v3/operations/stale-snapshot-reconciliation.json) | 缺失的已确认事件、原图、执行回执是否能找回？旧主恢复还能写吗？ |

GitHub 可以直接浏览源码和 JSON。要使用交互回放，可克隆仓库或下载 ZIP，在本机浏览器打开 [离线实测回放](deliverables/质检处置_离线实测回放.html)。回放使用录制现场保存的状态，实际操作需要启动岗位服务。

## 已取得的结果

- **视觉**。399 幅视图、50 个工件目录、383 个不同 JPEG，按工件或重复 JPEG 合并为 48 个隔离组。三折测试的合计为 TP 37、FP 6、FN 15、TN 341，NG 召回率 71.15%、精确率 86.05%、平均精确率 AP 0.660。52 幅阳性视图的平均 Dice 0.430，包含漏检。首次 CPU 测量 P50/P95 为 15.83/26.58 ms。已知演示样本使用对应的折外模型。
- **岗位与故障**。分部离线时可以保存图像、复核与隔离；隔离状态的模拟出库请求返回 409，恢复后再由总部分配工单。岗位 ACL 的允许与拒绝、VRRP 切换、SLO 选路和仅总部归档变慢的对照都有独立观测记录。[LAN 实测](demo/evidence/v3/network/lan-real-1/summary.json) · [SLO 故障轨迹](demo/evidence/v3/network/policy-slo-2/observations.json)
- **存储**。在 iSCSI 两条路径分别单断的实验中，业务在确认单路径降级后仍能提交。从原岗位入口测得 QA 读回工单和退货需要 1.075 秒，总部查回原图和两端查询均恢复需要 1.498 秒，新写退货在 QA 可见需要 2.079 秒。快照补齐至故障前已确认的 6 个事件，RPO 为 0 个事件。独立恢复卷接管、过期快照补账和空间不足重试分别测量。RTO 必须结合相应 JSON 的计时终点解读。物理宿主故障、真实产线良率与真实物流时延超出本次实验范围。
- **历史对照**。旧版五组记录直接从冻结包复用。旧判定由官方标注生成，每轮 52 项 NG。新版固定折外预测产生 43 项 NG。两次实验环境和留图负载不同，不能把两版数值相减当作单一机制的收益。[冻结版统计](demo/evidence/runs/MVQPowerIndexed/paired-record-statistics.json)

| 新版主方案 | 有效种子 | 各轮首见 P95 的中位数 | 最慢一轮 P95 | 旧件清空中位数 | 达到登记目标 |
|---|---:|---:|---:|---:|---|
| 设计组 201–205 | 5/5 | 0.559 s | 0.752 s | 1.072 s | 达到 |
| 留出组 301–305 | 5/5 | 0.581 s | 0.665 s | 1.032 s | 达到 |

![十个种子的备线和回切首见 P95，以及两种子不同传输策略清空旧件的实测时间](demo/evidence/v3/campaigns/MVQ3C/recovery.png)

种子 304 的备线 P95 为 0.574 秒，主线回切后为 3.030 秒。两阶段各自取最早到达的 30 件，登记的 2 秒目标适用于备线窗口。右图每个柱取相同种子的一次运行；两个种子的消融用于解释机制。

## 复现依据与检查入口

[复现实验的技术依据与证据索引](docs/reproduction-evidence.md) 按六个主题整理公开协议与厂商资料、对应源码、原始记录和测量边界。只看课堂演示可直接打开录像；要解释或复算具体数字，按索引查对应证据。

## 复现一　无需启动虚机，复核已交付的数字

要求 Python 3.11 或更高版本。下面命令以 Windows PowerShell 为例，从仓库根目录执行。数据集由原作者独立分发，导入器先核对官方压缩包 SHA-256，再按原始字节导入 JPEG 和掩膜。已有下载可给导入器传 `--archive 本地ZIP路径`。软件包和原始数据只需准备一次。

~~~powershell
git clone https://github.com/ryt200606/dual-site-visual-inspection-network-lab.git
cd dual-site-visual-inspection-network-lab
python -m venv .venv
.\.venv\Scripts\python -m pip install Pillow
.\.venv\Scripts\python demo/data/fetch_kolektorsdd.py
.\.venv\Scripts\python demo/trials_v3/audit.py --lab-only
~~~

核验器只读原图、掩膜、模型、归档摘要、两个查询端的时间戳、录像和回放。它重算每个选入轮次的 P95 与旧件清空，再与汇总表交叉核对。要单独对一张原图运行真实 CPU 推理，可在已准备的环境内执行以下命令。

~~~powershell
.\.venv\Scripts\python -m pip install -r demo/vision/requirements.txt
cd demo
..\.venv\Scripts\python -m vision.infer evidence/v3/vision data/kolektorsdd/kos37/Part0.jpg
~~~

三折模型已包含在仓库。训练集、验证集、阈值选择方法、可选的重训命令和误判样例见 [视觉说明](demo/vision/README.md)。训练、构建虚机或重跑历史长测都不是查验已发表结果的前置条件。

## 复现二　启动网络并操作岗位

1. 在 Windows 启用 WSL2 并准备 Ubuntu 24.04。从仓库的 `demo` 目录进入 WSL。首次安装 QEMU、FRR、网络工具与 Linux CPU 推理依赖的命令见 [复现实验手册](deliverables/复现实验手册.md)。Windows 的 venv 和 WSL 的 venv 分开。
2. 在 PowerShell 的 `demo` 目录依次执行 `wsl -d Ubuntu-24.04 -u root --exec bash v3.sh doctor` 和 `wsl -d Ubuntu-24.04 -u root --exec bash v3.sh up TeacherDemo`。首次启动校验固定的 Ubuntu 云镜像，创建应用与存储来宾；后续复用本机缓存。
3. 打开 B 厂复检台 `http://127.0.0.1:8871/`、总部质量台 `http://127.0.0.1:8872/`、网络观测台 `http://127.0.0.1:8873/` 或 A 厂复检台 `http://127.0.0.1:8874/`。浏览器在本机，访问业务服务的流量从相应岗位命名空间发出，其能读写的对象由服务端角色和网络 ACL 决定。
4. 按手册第三节使用一个新批号进行断网采集、隔离、拒绝出库、恢复备线、加抽和结案。原图、模型输出、复核、回执和退货单均有独立键。观察分厂已保存、总部已确认、原图已归档的三个时刻。
5. 结束后用 `bash v3.sh down` 关闭该实验。控制器、备份恢复与故障注入的验收命令分别在 [网络说明](demo/net_v3/README.md) 和 [业务说明](demo/operations/README.md)。故障注入只作用于课程拓扑，一次由一个执行器控制。

## 复现三　修改了机制以后怎么测

冻结的实验协议区分设计种子 201–205 与留出种子 301–305。相同种子固定图像顺序、预测、故障时间表和输入哈希。主方案测十个种子，机制消融只在 201、205 加跑。进入备线后的分部首见取前 30 件，采用最近秩 P95；旧件清空记录最后 ACK，并披露回切到主线时的积压。逐秒电源/负载记录用于识别实验有效窗口。新运行需换 `run_id`，具体命令在手册第四节。课堂演示只需运行一个班次。

每个新版性能用例都随附 `manifest.json`（输入）、`trace.json`（逐键事件和观测）、`result.json`（分阶段指标）及 `trial.json`（运行状态）。[统一实测清单](demo/publication/sources.json) 可从运行号找到原始记录；查出版物给出的工件时，优先核对工件键、时间戳和 SHA-256。

## 数据、许可与实验边界

原始图像和官方掩膜来自 Kolektor Group 与 ViCoS 的 **Kolektor Surface-Defect Dataset**。作者为 Domen Tabernik、Samo Šela、Jure Skvarč、Danijel Skočaj。原始数据按 CC BY-NC-SA 4.0 分发；公开仓库保留数据清单、派生教学样例的署名以及原始发布渠道。模拟站点、班次、物流和实验故障由本课设设定。所有网络、存储与推理实测来自同一物理主机；原图没有经过二次编码。[数据集与许可](https://www.vicos.si/resources/kolektorsdd/) · [原始研究论文](https://doi.org/10.1007/s10845-019-01476-x) · [逐图来源清单](demo/data/kolektorsdd/manifest.json)

