# 双基地工业视觉质检网络 · 三地容灾设计与验证

**[五章技术报告](docs/report.md)　·　[报告 PDF](docs/report.pdf)　·　[复现与验证](docs/quickstart.md)**

A 厂兼作总部，B 厂具备自动接管能力，异地 C 站保存关键事件和必要证据。工厂现场可以先扣货，跨厂解禁则要核对唯一写权、风险版本和证据。恢复 A 厂时先补齐记录，再由管理员审核交接。

![两厂双运营商互联、C 站独立通道与存储网络](demo/v4/report/topology_v4.png)

## 从业务问题找到实测依据

| 关键问题 | 实验结果 | 证据 |
|---|---|---|
| 主线中断后何时恢复确认 | 三地关键事件经双运营商网络传输，10 轮首次新写确认 P95 为 1.192 s。备线双向就绪后每轮 30 条串行请求，首见 P95 最高 0.289 s | [Joint05](demo/evidence/v4/joint/Joint05/) |
| A 失联且 B 落后一条怎么办 | B 和 C 形成多数，追平后 B 接管。故障注入至另一岗位查到新单的中位数为 3.374 s，最大 6.745 s | [AB10](demo/evidence/v4/hq/AB10/summary.json) |
| 旧主恢复后能否写入 | 10 次暂停事务重放均被拒绝。两组共 20 次受控回切完成，另从 B 经 A 查回全部 64 条核验事件 | [逐轮记录](demo/evidence/v4/hq/AB10/trials.jsonl) |
| 失联时哪些货能发 | 仅允许符合本地例外条件的独占批。正反向共 20 轮、200 次申请，140 次拒绝、40 笔模拟发运、20 次仅返回旧回执 | [边缘结果](demo/v4/edge_summary.json) |
| 单条存储路径中断怎么办 | 依次中断 A、B 路，含故障检出和新增探针确认分别为 9.345、9.366 s。C 快照单独恢复 1,493 条日志，图像另验 | [Mono01](demo/evidence/v4/modules/Mono01/summary.json) · [Final01](demo/evidence/v4/infra/Final01/comparison.json) |

[20 组故障与报告、答辩页码](demo/v4/verification.md) · [部署和恢复手册](demo/v4/manual.md) · [边缘操作](demo/v4/edge_notes.md) · [接管与回切](demo/v4/hq_notes.md)

所有数据来自单宿主机 WSL2 网络命名空间和 QEMU。主备带宽生产规划为 200/50 Mb/s，实验为 20/5 Mb/s，三地联合试验由 C 协调共识、A 担任总部。0.289 s 来自串行读写，双站积压回放另计。单站失效时，总部已确认关键记录以 RPO = 0 为设计目标。未同步的现场事实、物理机房断电、持续高负荷及实体出库联锁仍需单独验证。

## 复算与数据许可

在仓库根目录使用 Python 3.11 或更新版本。命令核对三地实测、原有双厂基线和图像清单，不联网，不启动服务。

```shell
python -B -X utf8 tools/quickstart.py verify
```

按原始字节复核需先安装 Pillow，并用 `python -B tools/quickstart.py audit` 准备官方数据。已持有原始 ZIP 时可追加 `--archive` 和本地文件路径。[复核说明](docs/quickstart.md)列出了数据、模型和部署条件。

原始图与掩膜属于 Kolektor Group 和 ViCoS 的 [KolektorSDD](https://www.vicos.si/resources/kolektorsdd/)，许可为 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)。作者为 Domen Tabernik、Samo Šela、Jure Skvarč 和 Danijel Skočaj。[论文](https://doi.org/10.1007/s10845-019-01476-x) · [来源清单](demo/data/kolektorsdd/manifest.json)。仓库不分发个人提交表、原始图片或运行凭据。旧版双厂材料保留为对照证据。
