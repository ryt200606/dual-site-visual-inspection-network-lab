"""按报告表 1 的 R1–R4 核验网络设计及实验记录。仅使用 Python 标准库离线读取归档文件。"""

import argparse
import hashlib
import json
import math
import socket
import struct
import sys
from collections import Counter
from pathlib import Path
from statistics import median


def check(condition, label):
    if not condition:
        raise ValueError(label)


def load(path):
    return json.loads(path.read_bytes())


def frames(path, link):
    """这些抓包均为小端、微秒精度的经典 PCAP。1 为以太网，101 为裸 IP。"""
    raw = path.read_bytes()
    magic, _, _, _, _, _, kind = struct.unpack_from("<IHHIIII", raw)
    check((magic, kind) == (0xA1B2C3D4, link), f"{path} 格式不匹配")
    pos = 24
    while pos < len(raw):
        sec, usec, size, original = struct.unpack_from("<4I", raw, pos)
        pos += 16
        check(0 < size <= original and pos + size <= len(raw), f"{path} 帧截断")
        yield sec + usec / 1e6, raw[pos:pos + size]
        pos += size


def capacity(demo):
    fps, jpeg, record = 4 * 15, 500_000, 512
    full = fps * jpeg * 8 * 1.2 / 1e6
    edge = fps * (record + jpeg * 0.05) * 8 * 1.2 / 1e6
    rows = load(demo / "publication/written/reanalysis.json")["capacity"]["design_scenarios"]
    check(any(r["fraction"] == 0.05 and math.isclose(r["WAN_Mbps_margin20"], edge)
              for r in rows), "5% 留图带宽与报告不符")
    print(f"生产估算（含 20% 余量）  全传 JPEG {full:.0f} Mb/s，判定加 5% 留图 {edge:.2f} Mb/s")


def lan(base):
    path = base / "network/lan-real-1"
    d = load(path / "summary.json")
    matrix = d["matrix"]
    check(len(matrix) == 8 and all(r["pass"] for r in matrix.values()), "岗位矩阵")
    for key, addr, code in [("operator.local", "10.20.20.10:8447", 200),
                            ("qa.read", "10.10.50.11:8449", 200),
                            ("qa.cannot_write", "10.10.50.11:8449", 403)]:
        row = matrix[key]
        check((row["destination"], row["code"]) == (addr, code), key)
    for key in ("qa.control_denied", "operator.uplink_denied", "operator.camera_denied"):
        row = matrix[key]
        check(row["code"] == 0 and row["after"] == row["before"] + 1, key)

    # VRRP 通告来自不同网关，操作员始终把请求交给同一虚拟 MAC。
    sources, targets = [], set()
    for _, frame in frames(path / "mvq-operator-eth0.pcap", 1):
        if frame[12:14] != b"\x08\x00":
            continue
        ip = frame[14:]
        payload = ip[(ip[0] & 15) * 4:]
        if ip[9] == 112 and payload[1] == 40:
            check(socket.inet_ntoa(payload[8:12]) == "10.20.40.1", "VRRP 虚地址")
            src = socket.inet_ntoa(ip[12:16])
            if not sources or sources[-1] != src:
                sources.append(src)
        if ip[9] == 6 and int.from_bytes(payload[2:4], "big") == 8447:
            targets.add(frame[:6].hex(":"))
    check(sources == ["10.20.40.2", "10.20.40.3", "10.20.40.2"]
          and targets == {"00:00:5e:00:01:28"}, "VRRP 通告或 8447 目的 MAC")
    for phase, state in [("before", "Backup"), ("after_primary_failure", "Master"), ("restored", "Backup")]:
        check(d[phase]["mvq-gw2"] == [state, state], f"备用网关双接口 {phase}")
    check([p["code"] for p in d["probes"]] == [200] * 13, "HTTPS 探测")
    check(d["first_success_with_secondary_master_s"] == d["probes"][-1]["after_s"] == 2.724, "接管时间")
    print("R1  岗位 8/8，8449 读 200、写 403，8446 越权被拦截")
    print("    VRRP 通告", " → ".join(sources), "  双接口接管且 HTTPS 成功首次见于 2.724 s，探测 13/13")


# 各项为分部源地址、总部服务地址、服务端口。仅统计有 TCP 载荷的帧。
FLOWS = {
    "metadata": ("10.20.20.11", "10.10.50.11", 8443),
    "query": ("10.20.30.10", "10.10.50.11", 8445),
    "image": ("10.20.20.12", "10.10.50.12", 8444),
}


def count_payload(path, start=0, end=math.inf):
    counts = Counter()
    for at, ip in frames(path, 101):
        if not start <= at < end or ip[0] >> 4 != 4 or ip[9] != 6:
            continue
        h = (ip[0] & 15) * 4
        if int.from_bytes(ip[2:4], "big") <= h + (ip[h + 12] >> 4) * 4:
            continue
        src, dst = socket.inet_ntoa(ip[12:16]), socket.inet_ntoa(ip[16:20])
        sp, dp = struct.unpack_from(">HH", ip, h)
        for name, flow in FLOWS.items():
            if (src, dst, dp) == flow:
                counts[name, "out"] += 1
            if (dst, src, sp) == flow:
                counts[name, "back"] += 1
    return {name: (counts[name, "out"], counts[name, "back"]) for name in FLOWS}


def routing(base):
    path = base / "campaigns/MVQ3C/201/block-01/micro"
    window = load(path / "packets.json")
    expected = {"a": [(0, 0), (0, 0), (567, 29)], "b": [(106, 106), (192, 145), (0, 0)]}
    print("R2  201 微批对照，主线高时延，稳定分流窗口的 TCP 载荷帧（去/回）")
    for link in "ab":
        counts = count_payload(path / f"wg-{link}.pcap", window["start"], window["end"])
        saved = window["tunnels"][link]
        pairs = [(saved[k]["out"]["frames"], saved[k]["back"]["frames"]) for k in FLOWS]
        check(list(counts.values()) == pairs == expected[link], f"201 隧道 {link} 双向帧数")
        labels = ("判定", "查询", "图像")
        print(f"    {link.upper()}  ", "  ".join(f"{k} {a}/{b}" for k, (a, b) in zip(labels, pairs)))

    # 配对组只用单调时钟复测。PCAP 按整段文件统计，不混用内核时间与单调时间。
    campaign = base / "paired/monotonic/campaign"
    summary = {(r["seed"], r["mode"]): r for r in load(campaign / "summary.json")}
    times = {"split": [], "slo": []}
    for seed in (401, 402, 403):
        hashes = set()
        for mode in times:
            folder = campaign / f"{seed}-{mode}"
            trace = load(folder / "queue/trace.json")
            hashes.add(trace["input_hash"])
            lookups = trace["fibs"]["fault"]["lookups"]
            for name in FLOWS:
                target = "b" if mode == "slo" and name != "image" else "a"
                for way in ("out", "back"):
                    hop = lookups[name][way]
                    check(hop["path"] == target and hop["route"]["dev"] == f"wg-{target}", folder)
            if seed == 401:
                counts = count_payload(folder / "queue/wg-b.pcap")
                pairs = [(156, 158), (324, 242), (0, 0)] if mode == "slo" else [(0, 0)] * 3
                check(list(counts.values()) == pairs, f"401 {mode} 整段备线载荷")
            marks = trace["marks"]
            probes = [s["policy"]["paths"]["a"] for s in trace["samples"]
                      if marks["on"] <= s["at"] < marks["recovery"]]
            check(probes and all(p["loss_pct"] == 0 and p["bfd"] == "up" for p in probes), folder)
            waits = sorted(trace["found"][r["id"]]["at"] - r["created"] for r in trace["edge"]
                           if marks["on"] <= r["created"] < marks["recovery"])
            row = summary[seed, mode]
            check(len(waits) == 78 and waits[0] >= 0, folder)
            p95 = round(waits[math.ceil(0.95 * len(waits)) - 1], 6)
            check(p95 == row["queue"]["branch_p95_s"] and row["pause"]["false_switches"] == 0, folder)
            times[mode].append(p95)
        check(len(hashes) == 1, f"配对 {seed} 输入不同")
    print("    401 业务拥塞，主线探测丢包率 0%，备线判定帧从对照组的 0/0 变为 156/158")
    values = [round(median(v), 3) for v in times.values()]
    check(values == [11.371, 2.624], "配对首见 P95")
    print(f"    401–403 业务拥塞，三对首见 P95 中位数 {values[0]} → {values[1]} s，停服对照均未误切")


def recovery(base):
    """只用每轮已记录的 FIB 就绪时刻取样。独立判定 FIB 的算法另见 reanalyse.py。"""
    cases = load(base.parents[1] / "publication/written/reanalysis.json")["cases"]
    p95s, clear, inputs = {}, {}, {}
    for case in cases:
        seed, arm = case["seed"], case["arm"]
        if arm not in ("slo", "keep", "micro"):
            continue
        folder = base / "campaigns/MVQ3C" / str(seed) / "block-01" / arm
        raw = load(folder / "trace.json")
        windows = load(folder / "result.json")["windows"]
        start, = [w["fib_at"] for w in windows if w["phase"] == "backup"]
        stop, = [w["start"] for w in raw["phases"] if w["name"] == "returned"]
        rows = sorted(raw["edge"], key=lambda r: r["created"])
        found = raw["observer"]["branch"]["found"]
        check(len(rows) == 399 and sum(bool(r["image_ack"]) for r in rows) == 43, folder)
        check(inputs.setdefault(seed, raw["input_hash"]) == raw["input_hash"], f"{seed} 输入不同")
        backlog = [r["metadata_ack"] - start for r in rows if r["created"] <= start < r["metadata_ack"]]
        check(backlog and max(backlog) == case["old_clear_s"], f"{seed}-{arm} 旧件清空")
        clear[seed, arm] = round(max(backlog), 2)
        if arm != "slo":
            continue
        new = [r for r in rows if start <= r["created"] < stop][:30]
        waits = sorted(found[r["id"]]["at"] - r["created"] for r in new)
        check(len(waits) == 30 and 0 <= waits[0] <= waits[28] <= 2, f"{seed} 新件首见")
        check(waits[28] == case["after_fib"]["branch_p95_s"], f"{seed} P95 与报告不符")
        p95s[seed] = round(waits[28], 3)
        if seed == 304:
            key = "B/CAM01/MVQ3C-304-1-slo/293"
            item, = [r for r in rows if r["id"] == key]
            events = [d for d in raw["dispatch"] if d.get("id") == key]
            timeout, = [d["at"] for d in events if d["kind"] == "retry" and "timed out" in d["detail"]]
            _, resend = [d["at"] for d in events if d["kind"] == "metadata_dispatch"]
            # 边缘记录的 metadata_ack 是回包时刻，不能使用稍后落日志的 dispatch.at。
            times = [timeout, found[key]["at"], resend, item["metadata_ack"]]
            check([round(t - item["created"], 3) for t in times] == [3.006, 3.030, 3.159, 3.285],
                  "304 回切第 293 件事件顺序")
    check(sorted(p95s) == list(range(201, 206)) + list(range(301, 306)), "主试验轮次")
    check((min(p95s.values()), max(p95s.values())) == (0.537, 0.752), "十轮首见范围")
    print("R3  十轮主试验，各 399 条判定、43 张图，双端备线就绪后首见 P95 为 0.537–0.752 s")
    for seed, expected in [(201, (12.29, 0.99)), (205, (11.82, 0.86))]:
        pair = clear[seed, "keep"], clear[seed, "micro"]
        check(pair == expected, f"{seed} 逐条与微批")
        print(f"    {seed} 逐条发送改为微批，旧件清空 {pair[0]} → {pair[1]} s")
    print("    304 回切第 293 件  3.006 s 读超时，3.030 s 可查，3.159 s 重发，3.285 s 收到确认")




def report_session(base):
    """Match every report input to its digest, including Figure 8 and its preceding observations."""
    root = base.parents[2]
    index = load(root / "demo/publication/sources.json")
    inputs = index["inputs"]
    check(len(inputs) == 24, "报告输入清单缺项")
    for item in inputs.values():
        path = root / item["path"]
        with path.open("rb") as stream:
            check(hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"], item["path"])
    check(inputs["showcase"]["path"] == "demo/evidence/v3/showcase/latest.json", "图 8 索引")
    key = load(base / "showcase/latest.json")
    archived = index["runs"]["showcase"]
    for field in ("run_id", "session", "session_sha256", "source_id", "source_sha256", "hq_sha256", "checks"):
        check(key[field] == archived[field], f"图 8 班次字段 {field}")
    path = root / key["session"]
    check(path == base / "showcase/MVQShow01/session.json", "图 8 班次文件")
    raw = path.read_bytes()
    check(hashlib.sha256(raw).hexdigest() == key["session_sha256"], "图 8 班次摘要")
    session = json.loads(raw)
    check(session["mode"] == "network" and session["run_id"] == key["run_id"] == "MVQShow01",
          "图 8 网络试验批次")
    check(session["completed"] and not session.get("error") and session["checks"] == key["checks"]
          and all(session["checks"].values()), "图 8 试验状态")
    frames = session["frames"]
    check(len(frames) == key["stages"] == len(key["image_sha256"]) == 7, "图 8 采样次数")
    check(all(a["at"] < b["at"] for a, b in zip(frames, frames[1:])), "图 8 采样顺序")
    for i, frame in enumerate(frames, 1):
        name = f"stage-{i:02d}.png"
        check(frame["image"] == name, f"图 8 第 {i} 幅截图")
        check(hashlib.sha256((path.parent / name).read_bytes()).hexdigest() == key["image_sha256"][name], name)
    inspections = frames[-1]["state"]["inspections"]
    check(len(inspections) == len(archived["input_jpegs"]) == 2, "图 8 检测与加抽记录")
    for record, expected in zip(inspections, archived["input_jpegs"]):
        check(record["id"] == expected["record_id"] and record["source_id"] == expected["source_id"]
              and record["image_archived"] and record["source_sha256"] == expected["source_sha256"],
              "工件编号、图像归档与来源")
    return session, key


def showcase(base):
    session, key = report_session(base)
    frames = session["frames"]
    print("    24 项输入摘要与图 8 关联的 7 幅原始截图校验通过")
    print("R3  MVQShow01  同一班次，主线与备线各取最近五次探测")
    for number, path, received in [(1, "a", [5, 5]), (3, None, [0, 0]), (4, "b", [0, 5])]:
        state = frames[number - 1]["telemetry"]["state"]
        for link, n in zip("ab", received):
            probe = state["paths"][link]
            check((probe["samples"], probe["received"], probe["loss_pct"]) == (5, n, 100 - n * 20),
                  f"第 {number} 帧 {link} 探测")
            check(state["bfd"][link] == ("up" if n else "down"), f"第 {number} 帧 BFD")
        fib = state["service_fib"]
        for suffix in (11, 12, 13):
            check(fib["mvq-br"][f"10.10.50.{suffix}/32"] == path ==
                  fib["mvq-hq"][f"10.20.20.{suffix}/32"], f"第 {number} 帧 .{suffix} 去回程")
        print(f"    第 {number} 帧  A {received[0]}/5，B {received[1]}/5，双向路由 {(path or '不可达').upper()}")
    check(key["source_sha256"] == key["hq_sha256"], "原图摘要")
    for i, confirmed in [(2, False), (3, True)]:
        record = frames[i]["state"]["inspections"][0]
        check(record["id"] == key["original_record"] and record["source_sha256"] == key["source_sha256"],
              "工件键与原图摘要")
        check(record["local_saved"] and record["hq_confirmed"] == record["image_archived"] == confirmed,
              "总部确认与原图归档")
        check(frames[i]["state"]["lots"][0]["status"] == "held", "备线恢复后应保持隔离")
    check([r["status"] for r in session["actions"] if r["action"] == "尝试出库"] == [409, 201], "出库响应")
    check([r["status"] for r in frames[-1]["state"]["receipts"]] ==
          ["awaiting_sample", "sample_ok", "applied"], "加抽与放行回执")
    end = frames[-1]["state"]
    blocked, shipped = end["shipments"]
    returned, = end["returns"]
    check(blocked["status"] == "blocked" and shipped["status"] == "shipped", "两次出库结果")
    check(returned["shipment_id"] == shipped["id"] and returned["lot"] == shipped["lot"] == blocked["lot"],
          "退货单必须关联同批次成功出库单")
    print("    本地拒绝 409，备线恢复后原图一致，加抽与放行回执齐全，新出库单 201")


def storage(base):
    # 表 3 的计时从断路开始，终点为降级后新入队判定的持久化确认。
    run = load(base.parent / "runs/MVQPowerIndexed/summary.json")
    san = run["recovery"]["tests"]["san"]
    for side, expected in (("a", 14.0282), ("b", 13.7319)):
        row = san["paths"][side]
        check(row["seconds"] == san[side + "_s"] == expected <= 20, f"SAN-{side} 判定写入时限")
        check(row["archived"] == 88 and row["images"] == row["hash_ok"] == 17,
              f"SAN-{side} 判定与原图")
    print("R4  持续写入试验，断路至降级后新判定获确认 %.3f s / %.3f s" % (san["a_s"], san["b_s"]))

    # 图 10 另测降级检测、随后一笔退货写入，二者不能代表连续停写时间。
    path = base / "operations"
    trials = load(path / "qemu-san-faults.json")["paths_exercised"]
    check([r["path"] for r in trials] == ["a", "b"], "SAN 测试路径")
    for r, expected in zip(trials, [(9.8037, 0.13682), (9.2233, 0.12802)]):
        link = r["path"]
        for k in "ab":
            check(r["paths"][k]["up"] == (k != link) and r["recovered"][k]["up"], f"SAN {link} 状态")
        detect, write = r["detection_s"], r["guest_api_write_s"]
        check((detect, write) == expected and r["new_return"] == f"RET-{link}", f"SAN {link} 续写")
        print(f"R4  SAN-{link.upper()} 断路，{detect:.2f} s 检出降级，随后新写确认用时 {write:.3f} s")
    d = load(path / "role-failover/summary.json")
    check(d["old_writer"]["stage"] == "fenced" and d["rpo_confirmed_events"] == 0, "岗位接管")
    check(d["takeover"]["baseline"] == d["takeover"]["rebuilt"]["reconciled"], "接管账本")
    req = d["requests"]
    check([r["status"] for r in req[3:]] == [503, 200, 200, 200, 200, 200]
          and req[-1]["role"] == "qa" and req[-1]["route"].endswith("ROLE-RET-SUCCESSOR"), "岗位读写")
    times = (d["rto_qa_trace_s"], d["rto_hq_and_qa_trace_and_original_s"], d["time_to_new_write_visible_at_qa_s"])
    check(times == (1.0753, 1.4981, 2.0792), "接管时间")
    print("    另测岗位接管，旧主拒写 503，读回 %.3f s，核图 %.3f s，新写可见 %.3f s" % times)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="仓库根目录")
    demo = parser.parse_args().root / "demo"
    base = demo / "evidence/v3"
    for fn, path in [(capacity, demo), (lan, base), (routing, base),
                     (recovery, base), (showcase, base), (storage, base)]:
        try:
            fn(path)
        except (OSError, ValueError, TypeError, KeyError, IndexError, struct.error) as exc:
            print(f"核验失败 [{fn.__name__}] {exc}", file=sys.stderr)
            return 1
    print("四组归档证据核验通过。完整试验复算请见 README。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
