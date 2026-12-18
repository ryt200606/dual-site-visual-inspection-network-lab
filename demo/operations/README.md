# 双基地批次处置服务

每个生产基地保留自己的 SQLite 数据库，接收原始 JPEG、调用本地模型、保存人工复核并执行批次放行。总部独立保存两地上报和处置指令。分厂主动发起 HTTPS 同步，生产网不需要向总部开放入站连接。图 8 的出库、退货和样品采集使用模拟业务单据，操作结果和拒绝记录均写入数据库。

## 在两个端口启动一套本地系统

在本目录执行下列命令。示例使用本机回环 HTTP。跨命名空间或跨机运行时给每个服务传 `--cert` 和 `--key`，给同步端传 `--ca`，校验证书内的 DNS 名或 IP。Python 标准库负责传输和数据库；分厂的实际预测环境还须安装视觉子系统的 NumPy、Pillow 和 ONNX Runtime。

```text
python service.py init-keys --keys run/full.json
python service.py export-keys --keys run/full.json --out run/hq-verify.json --server --identity hq --identity qa --identity edge:A --identity edge:B
python service.py export-keys --keys run/full.json --out run/edge-b-verify.json --server --identity operator:B --identity qa
python service.py export-keys --keys run/full.json --out run/agent-b.json --identity edge:B
python service.py export-keys --keys run/full.json --out run/operator-b.json --identity operator:B
python service.py fence-init --db run/hq.sqlite --fence run/authority.sqlite --writer primary
python service.py serve --role hq --db run/hq.sqlite --fence run/authority.sqlite --writer primary --keys run/hq-verify.json --port 9446
```

另开两个终端分别启动 B 厂服务和上报进程。

```text
python service.py serve --role edge --site B --db run/branch-b.sqlite --keys run/edge-b-verify.json --port 9447 --model-dir ../evidence/v3/vision
python service.py sync --site B --edge-db run/branch-b.sqlite --keys run/agent-b.json --hq-url http://127.0.0.1:9446 --watch
```

A 厂使用 `A`、独立数据库、监听端口、令牌和验证文件。每个现场角色只分发自己的密钥，服务端分发验证摘要。全量密钥文件保存在初始化端。工作站后端代理添加 Bearer 凭证。更换凭证时离线生成新令牌集，按角色导出新的私有文件，按维护窗口更新服务和代理并复测拒绝旧凭证。局域网实装将总部服务按 `--plane control`、`--plane image`、`--plane readonly` 启三个监听，共用总部库与写权限文件。同步端以 `--image-url` 和 `--image-source` 选择图像链路，以 `--source` 绑定控制源地址。

## 业务 API

JSON 写接口使用业务 `id` 作为幂等键。已提交同键重传返回原结果；修改原 JPEG、产线批次、供应批号、来源或加抽绑定会得到 409。使用命名图库样本时，服务用本地 `manifest.json` 校验文件 SHA-256；现场上传可省略 `source_id`，按实际字节提取摘要。已知图像按 JPEG 摘要使用留出折模型，未知图像使用固定默认模型。独立协议复测可显式选 `--predictor-fixture`，结果会记录 `fixture-only`。

| 位置与接口 | 角色 | 请求或结果 |
|---|---|---|
| 分厂 `POST /v3/inspection` | 本厂操作员 | `id` 为旧格式 `站点/相机/采集批/序号`；`lot` 为生产批，`supplier_lot` 为供应批，`image_b64` 为原 JPEG；可给 `source_id` 或 `sample_for`。返回模型版本、判定、分值、原图坐标框和摘要。 |
| 分厂 `POST /v3/reviews` | 本厂操作员 | `id,record_id,verdict,note`。人工结果独立保存。模型 NG 或人工 NG 会就地隔离；人工把原检 NG 改判 OK 后保持隔离，等待独立加抽与总部解除指令。 |
| 总部 `POST /v3/commands` | 总部质管 | `id,site,lot,action,note`。动作 `hold/sample/maintain/release`；按站点和生产批排序。总部已收到独立加抽 OK 复核且无未完成指令，才能签发解禁。分厂收到后仍核对当地最新风险事件，发生新 NG 时回复 `rejected_stale`。 |
| 分厂 `POST /v3/shipments` | 本厂操作员 | `id,lot,destination`。隔离批 HTTP 409，并保存 `shipment_blocked`。解禁后另建新出库单；原拒绝留档。 |
| 总部 `POST /v3/returns` | 总部质管 | `id,shipment_id,note`；相同出库号跨厂时再给 `site`。仅接受已真实写入的出库记录。 |
| 两地 `GET /v3/state?site=B` | 质检只读、相应业务角色 | 返回生产批、检查、复核、处置、回执、发货、退货和事件。每条检查显示 `local_saved`、`hq_confirmed`、`image_archived`、`image_available` 和 `review_verdict`。 |
| 两地 `GET /v3/trace?id=...` | 同上 | 按生产批、原记录、命令、发货、退货或供应批查。总部不加站点过滤可见同供应批的多个基地。`root_lots` 表示从查询号直接定位的生产批，相关批次仅表示共同供应来源。 |
| `GET /v3/image?id=原记录键` | 经授权的查看角色 | 返回原始 JPEG，缺图返回 404。在总部分平面部署时使用图像监听端口。 |

总部以 `--legacy-db 旧数据库` 挂接历史档案，通过只读 SQLite 连接返回旧记录和摘要。原格式没有供应或发货关系时，结果标记 `historical_not_registered`。新服务使用单独文件，旧版寄存数据格式可继续用于冻结版对照。

## 离线动作、备份与接管

分部在同一事务内记录批次状态变化和回执；总部收到事务提交后才应答。网断时可本地隔离、拒绝发货、保存已经送达的加抽指令结果。总部在断网期间签发的命令，要等下一次成功拉取才在分厂生效。每个设备令牌只能复制自己的站点。同步比较本地序号和哈希链，以免把另一个历史分支当续传；提交成功但应答丢失时，从总部已提交位置续传。图像上传另行确认。

相机可先把原请求存到独立相机发件箱，再投递到边缘节点。507、临时网络故障等会保留原始内容，采用有上限的退避；相机程序重启后仍可投递，永久无效请求标为拒绝。

```text
python camera_outbox.py enqueue --db run/camera.sqlite --payload original-request.json
python camera_outbox.py deliver --db run/camera.sqlite --edge-url http://127.0.0.1:9447 --keys run/operator-b.json --site B
python service.py backup --db run/hq.sqlite --fence run/authority.sqlite --writer primary --out backup/checkpoint-01.sqlite
python service.py sync --site B --edge-db run/branch-b.sqlite --keys run/agent-b.json --hq-url http://127.0.0.1:9446
python service.py prune --db run/branch-b.sqlite --limit 20
```

备份使用 SQLite 在线备份接口，独立文件完成一致性检查、事件哈希链复算、已确认图片存在性和 SHA 核验，再发布备份水位。分厂持有该水位和总部图片回执才可释放对应原图。请保留该水位对应的独立备份。目标文件必须为新名。

接管需要事先准备好的独立数据库副本和所有总部实例可访问的同一份写权限数据库。复制核验过的快照到新服务的独立路径，在该路径执行下列命令。每次头部变更都与写权限文件在 SQLite 回滚日志事务内提交。旧主每次读写均会检查当前身份，过期实例回复 503；过时快照不满足当前水位时拒绝切换，等待找回较新的数据。这套实验围绕同宿主独立卷、同一仲裁文件，跨主机时需另行验证仲裁可达性和底层锁语义。

```text
python service.py promote --db recovery/hq.sqlite --fence run/authority.sqlite --expected primary --writer standby
python service.py serve --role hq --db recovery/hq.sqlite --fence run/authority.sqlite --writer standby --keys run/hq-verify.json --port 9446
```

### 从落后的快照追到故障前最后一次确认

新版首次初始化时会把每一笔已提交事件和分厂复制检查点同步保存在独立仲裁卷；事件包含总部独有的指令及退货单。仲裁日志记录图像摘要，图像字节保留在归档、已验证快照或对应分厂。归档服务确认写入时，主库与仲裁日志已经一起提交。生产部署须把仲裁文件放在能独立存续的卷上，保留能够按摘要恢复的原图。每条读取数据的超时和 TLS 验证均由入口服务执行；一次图像上传占用独立线程，监控模式下仍可处理新的处置和确认。

```text
python service.py fence-writer --fence recovery/authority.sqlite --expected primary
python service.py reconcile --snapshot backup/old.sqlite --out recovery/rebuilt.sqlite --fence recovery/authority.sqlite --expected fenced:2 --site-url B=https://branch-b.example:9447 --qa-keys run/qa.json --ca run/ca.crt
python service.py promote --db recovery/rebuilt.sqlite --fence recovery/authority.sqlite --expected fenced:2 --writer standby
```

`fence-writer` 返回的实际代号取代示例中的 `fenced:2`。分厂需要可从认可的恢复端经授权通道访问。也可以重复传 `--image-db 已存续的快照或边缘库`，由恢复程序逐幅验证原图。重建始终输出新文件；只要缺少独有指令、原图、有效检查点或与当前写水位一致的事件链，就会保留旧快照并拒绝产生可提升的新库。成功后分厂按持久游标补送断网期间已执行的回执。每条回执仍绑定原指令，重复送达不会产生第二次放行。

**旧库迁移。** 停止旧版本写入者并暂停站点同步，在当前主库可读时，执行 `service.py enable-recovery --db ... --fence ... --writer primary`。程序先验证主库、已归档图片和当前写权，再复制已提交事件与检查点。同一命令可重新执行。若更旧站点有非零历史游标却没有站点链，使用 `service.py adopt-stream --db ... --fence ... --writer primary --site B --edge-copy 分厂可信SQLite在线快照`。它对比已确认区间内的每个原始事件、总部指令镜像与两侧业务键集合，只建立能由双方证明的哈希边界。未迁移的旧见证文件继续支持按等水位快照接管；原主盘已损失且缺少增量的旧数据不能据此恢复。

## 验收与证据

默认业务验收生成临时 TLS 凭据，用同一原端口启动恢复后的新进程，断言首个正式查询和后续写入均成功。容量试验在全新私有挂载中填满 8 MiB 的内核受限卷。QEMU 试验只在指定归档卷和备份卷生成本轮的临时数据库。涉及共享 SAN 切路时，需由一次验证独占链路。

```text
python verify_operations.py --out ../evidence/v3/operations
sudo unshare -m --propagation private python3 verify_capacity.py --out ../evidence/v3/operations/capacity.json
sudo python3 verify_san.py host --out ../evidence/v3/operations/qemu-san-recovery.json
sudo python3 verify_san.py host --cut-paths --out ../evidence/v3/operations/qemu-san-faults.json
python verify_reconcile.py --out ../evidence/v3/operations/stale-snapshot-reconciliation.json
sudo python3 verify_role_takeover.py host --out ../evidence/v3/operations/role-failover
```

第一条需使用包含视觉运行依赖的 Python。容量、QEMU 和岗位实网命令在 WSL/Linux 中执行。QEMU 试验要求课程 SAN 已启动且 A、B 两路健康。岗位验收需要单独的维护窗口，会暂时替换三个既有 VIP 的监听，使用独立测试库和测试凭证，结束时恢复正式服务的原启动参数、密钥和同步进程，复核正式账本。运行输出分别记录原盘与备份卷设备、服务新旧代号、最后提交水位、恢复点距原水位的事件数及可见退货记录的耗时。

| 已运行场景 | 本轮观测 | 原始记录 |
|---|---|---|
| 双基地本地模型、HTTPS 与独立恢复进程 | 39 项检查通过。机器 NG 被人工改判 OK 后批次仍保持隔离；图像通道暂停时新处置仍有持久回执。 | [业务验收](../evidence/v3/operations/acceptance.json) · [两地退货追溯事件](../evidence/v3/operations/return-trace.json) |
| 受限边缘卷和相机重启 | 内核卷剩余 49,152 B 时，260,263 B 原图返回 507；释放空间后重启发送进程，唯一记录成功入库。 | [容量验证](../evidence/v3/operations/capacity.json) |
| QEMU 两条 SAN 路径逐一断开 | 驱动分别于 9.804 s、9.223 s 观察到退化；之后经剩余路径分别用 0.137 s、0.128 s 完成新的退货事务。两路均恢复。 | [故障时的真实路径与写入](../evidence/v3/operations/qemu-san-faults.json) |
| 旧快照、总部独有决策与分厂离线回执 | 快照 3 事件/1 图追到 7 事件/2 图，缺失原图经分厂 HTTPS 校验取回。恢复服务读到退货和原图用时 1.516 s，离线回执在 1.746 s 追平，重试两次仍只有一次执行。 | [补账、拒绝与旧版本迁移](../evidence/v3/operations/stale-snapshot-reconciliation.json) |
| 实际主管、只读岗位经原 VIP 接管 | 撤销旧写权后，QA 在 1.075 s 查回工单与退货；主管和 QA 均可查且主管取回原 JPEG 用时 1.498 s。主管新退货在 2.079 s 已对 QA 可见。已确认事件损失 0 条，正式库原有 18 个事件和两个同步进程恢复。 | [岗位验证](../evidence/v3/operations/role-failover/summary.json) · [主管抓包](../evidence/v3/operations/role-failover/hq-tls.pcap) · [QA 抓包](../evidence/v3/operations/role-failover/qa-tls.pcap) |

以上恢复耗时是单次受控演练。岗位演练运行在实际课设网和原证书下，使用独立测试数据库与测试身份。硬件设备、异地仲裁和跨宿主故障域仍需单独测量。
