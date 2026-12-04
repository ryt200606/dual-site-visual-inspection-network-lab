# 跟随一个裂纹批次看实操

打开 [39 秒连续实操录像](质检处置_连续实操.mp4) 或下载 [单文件交互回放](质检处置_离线实测回放.html)。下表可直接在 GitHub 上打开原始截图。班次为 `MVQShow01`，第一件工件键为 `B/CAM01/MVQShow01-LOT/1`。

| 现场步骤 | 核对什么 |
|---|---|
| [1 · 开始当班检验](../demo/evidence/v3/showcase/MVQShow01/stage-01.png) | 分部工作台尚无该批次记录。 |
| [2 · 双线中断，分部复核](../demo/evidence/v3/showcase/MVQShow01/stage-02.png) | 边缘读取 `kos37/Part0`，原图与复核已保存，批次被隔离，总部尚未确认。 |
| [3 · 尝试出库](../demo/evidence/v3/showcase/MVQShow01/stage-03.png) | 出库请求返回 HTTP 409，现场留下拒绝记录。 |
| [4 · 备线恢复，总部查图](../demo/evidence/v3/showcase/MVQShow01/stage-04.png) | 同一工件在总部可查，两地留存的 JPEG 摘要一致。 |
| [5 · 总部签发加抽](../demo/evidence/v3/showcase/MVQShow01/stage-05.png) | 加抽单 `MVQShow01-EXTRA` 明确站点与批次，由分部领取。 |
| [6 · 分部提交独立样本](../demo/evidence/v3/showcase/MVQShow01/stage-06.png) | 第二幅 JPEG 为 `kos03/Part0`，有单独的推理结果与人工复核。 |
| [7 · 结案并反查退货](../demo/evidence/v3/showcase/MVQShow01/stage-07.png) | 执行解禁后出库返回 201。退货单 `MVQShow01-RETURN` 关联本批次、发货单和两幅图。 |

![隔离期间的 B 厂复检台与模拟出库拒绝记录](../demo/evidence/v3/showcase/MVQShow01/stage-03.png)

录像选用一幅已知折外真阳性和另一幅真阴性展示岗位流程。模型准确性按全部 399 个视图评价。[本次操作与回执 JSON](../demo/evidence/v3/showcase/MVQShow01/session.json) · [完整视觉指标](../demo/evidence/v3/vision/metrics.json)

要在自己电脑上重演，可从[快速开始](../docs/quickstart.md)打开回放，或按[真实岗位实操](../docs/live-lab.md)创建自己的实验批次。
