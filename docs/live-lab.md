# 在 Windows 上操作双基地质检工作台

一次课堂演示用两张换向器 JPEG。先切断分部双线，在 B 厂看图、复核并验证隔离能拦住出库；只恢复备线，总部收图、要求加抽，分部执行后再解禁和登记退货。四个网页均由本机提供，链路、岗位权限和归档服务由 WSL 中的实验环境执行。

## 首次启动

在 Windows 的 PowerShell 中运行 `wsl -l -v`，确认有 **Ubuntu-24.04** 且 VERSION 为 **2**。尚未安装时，从管理员 PowerShell 执行 `wsl --install -d Ubuntu-24.04`，按 Windows 提示完成重启及 Ubuntu 首次初始化。首次取源码可在 PowerShell 执行 `git clone https://github.com/ryt200606/dual-site-visual-inspection-network-lab.git`，再进入克隆目录；已有完整教学包可进入解压的工程目录。

```powershell
Set-Location .\demo
wsl -d Ubuntu-24.04 -u root --exec bash
```

现在位于 **WSL 的 Bash**，`pwd` 应指向仓库的 `demo` 目录，`ls v3.sh` 可见脚本。首次准备运行依赖和图像。

```bash
apt-get update
apt-get install -y python3 python3-venv openssl curl iproute2 iputils-ping nftables \
  wireguard-tools frr tcpdump tshark qemu-system-x86 qemu-utils cloud-image-utils \
  ovmf openssh-client util-linux
python3 -m venv /var/cache/mvq-v3-vision
/var/cache/mvq-v3-vision/bin/python -m pip install -r vision/requirements-linux.lock
/var/cache/mvq-v3-vision/bin/python data/fetch_kolektorsdd.py
```

公开克隆包含三折模型和数据清单。最后一条命令下载并校验官方数据，生成 `data/kolektorsdd/kos*/` 中的原 JPEG 和参考掩膜；完整教学包已有数据时，它校验已有文件。浏览器只需选择两张 JPEG。页面中的橙色区域由工作站用同版本模型复算。

```bash
bash v3.sh doctor
bash v3.sh up Class42
bash v3.sh status
```

首次启动还会联网获取并校验 Ubuntu 来宾镜像，安装来宾的 iSCSI 软件。等 `up` 给出四个网址、`status` 列出四个岗位后，在 **Windows 浏览器** 打开下表。再次演示时保留安装与数据，每次更换运行号和下文所有编号中的 `Class42`。

| 岗位 | 本机页面 | 本次用途 |
|---|---|---|
| B 厂复检台 | [8871](http://127.0.0.1:8871/) | 本地采集、看图、登记复核和出库 |
| 总部质量台 | [8872](http://127.0.0.1:8872/) | 顶部选 B 站，核图、签发工单、登记退货 |
| 网络观测台 | [8873](http://127.0.0.1:8873/) | 只读，看路径、总部归档状态和 SHA-256 |
| A 厂复检台 | [8874](http://127.0.0.1:8874/) | 独立的 A 厂工位。若要扩展双站追溯，可另录 A 厂工件并沿用同一供应批 |

## 跟一个批次走完六步

下文生产批统一填 **`Class42-LOT`**，供应批填 **`Class42-SUP`**。首次操作建议先打开四个标签页。每次核对状态时点“刷新数据”，选中本次生产批；处置理由、复核依据与出库去向按页面要求填写。

1. **切断两条 WAN。** 在刚才的 WSL Bash 依次执行下面三条命令。刷新观测台，等判定路径出现“无可用路径”（JSON 中 `business_paths.metadata` 为 `none`），再采图。

   ```bash
   bash network.sh wan a down
   bash network.sh wan b down
   bash network.sh policy-json
   ```

2. **分部留图并拦截出库。** 在 8871 展开“采集工件影像”，工件键填 `B/CAM01/Class42-LOT/1`、原始视图填 `kos37/Part0`。从 Windows 仓库选择 `demo/data/kolektorsdd/kos37/Part0.jpg`，提交后点工件看原图、模型 NG 和预测区域。在“登记人工复核”填 `Class42-R1`，选“确认缺陷并隔离”。此时分部显示“总部待确认”，8872 的 B 站尚查不到该键。“尝试出库”填发货单 `Class42-BLOCK`、去向“实验客户”，提交后在本地事件中找“拒绝出库”。浏览器开发者工具的“网络”面板中，`POST /v3/shipments` 为 **409**。

3. **只恢复 B，等总部收齐图。** 在 WSL 执行 `bash network.sh wan b up`，保持 A 断开。等 8873 的判定和图像路径均为 **B**，再刷新 8872 的 B 站，等同一工件显示“原图已归档”并能点开。记录抵达和原图抵达是两个时刻。8873 的 SHA-256 应与下列命令第一张图相等；第二张图稍后同样核验。

   ```bash
   sha256sum data/kolektorsdd/{kos37,kos03}/Part0.jpg
   ```

4. **总部加抽，分部用另一张图答复。** 8872 的“签发处置单”填 `Class42-EXTRA`、动作“要求加抽”。等 8871 该单显示“已领取，待加抽”。再在同批录入 `B/CAM02/Class42-LOT/2`，原始视图 `kos03/Part0`，选择 `demo/data/kolektorsdd/kos03/Part0.jpg`，关联加抽工单填 `Class42-EXTRA`。模型应给出 OK。用 `Class42-R2` 对第二个工件登记“未见缺陷”。

5. **等回执再解禁，换新单号出库。** 刷新 8872，等 `Class42-EXTRA` 显示“加抽复核通过”。演示时，主管再打开归档的第二张原图，核对样本身份。签发 `Class42-REL`，动作为“授权解禁”。等 8871 显示该单“已执行”后，再用 **新单号** `Class42-SHIP` 尝试出库，应返回 **201**。原 `Class42-BLOCK` 保留第一次拒绝的结果，重复提交该编号仍会返回 409。

6. **从退货反查。** 待 8872 的 B 站查到 `Class42-SHIP`，在“登记退货”填 `Class42-RET`、原发货单 `Class42-SHIP` 和原因。在“业务追溯”查询 `Class42-RET`，应找到退货、发货、生产批及两次检验。点检验编号可回看相应 JPEG。已完成示例的逐步回执见[现场记录](../demo/evidence/v3/showcase/MVQShow01/session.json)。

## 恢复或关停

演示结束或中途退出时，**先恢复两路**。在 WSL 中执行以下命令，用网络状态核查 A、B 两条 BFD 邻接均为 `up`；刷新 8873，等判定和图像按正常策略回主线 A。

```bash
bash network.sh wan a up
bash network.sh wan b up
bash network.sh status
bash network.sh policy-json
```

要留给下一组，保持服务运行即可。要关停实验，执行 `bash v3.sh down`，然后用 `exit` 返回 PowerShell。更多部署与排查见[详细实验手册](lab-manual.md)和[实测依据](reproduction-evidence.md)。
