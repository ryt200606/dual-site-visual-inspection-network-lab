"""Offline, read-only audit for the shipped V4 observations (stdlib, Python >= 3.10).

Recalculate intervals only within the same clock domain. Python -B disables
bytecode. Sub-audits receive no capture, snapshot or output arguments.
"""
import ast
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import statistics
import struct
import subprocess
from archived_images import image_ref
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "evidence" / "v4"
FIELD = ROOT / "modules" / "V4Field1"
MONO = ROOT / "modules" / "Mono01"
JOINT = ROOT / "joint" / "Joint05"
NET = ROOT / "joint" / "Joint05-net"
FINAL = ROOT / "infra" / "Final01"


def need(value, reason):
    if not value:
        raise ValueError(reason)


def text(file):
    return file.read_text(encoding="utf-8-sig")


def unique(pairs):
    obj = dict(pairs)
    need(len(obj) == len(pairs), "JSON 中出现重复字段")
    return obj


def load(file):
    return json.loads(text(file), object_pairs_hook=unique)


def hash_json(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def p95(values):
    return sorted(values)[math.ceil(len(values)*.95)-1]


def subaudit(script, *args):
    options=["--manifest-only"] if MANIFEST and script in ("edge_audit.py","review_audit.py") else []
    env = {k:v for k,v in os.environ.items() if k != "MVQ_DEMO"}
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run([sys.executable,"-B",str(HERE/script),*args,*options], env=env, cwd=HERE,
                          timeout=70, capture_output=True, encoding="utf8")
    need(proc.returncode == 0, f"{script} 未通过\n{proc.stderr[-700:]}")
    return json.loads(proc.stdout)


def hq_and_edge():
    base = ROOT / "hq" / "AB10"
    plan = load(base/"protocol.json")
    need(plan["only"]=="all" and plan["rounds"]==10 and plan["run"]=="AB10", "总部试验计划")
    hq = subaudit("hq_audit.py")
    need(hq["checked"]==21 and not hq["failed"] and
         hq["acknowledged_in_passed_trials"]==hq["client_readback"]==64, "总部试验或读回数量")
    rows = [json.loads(line) for line in text(base/"trials.jsonl").splitlines()]
    maxima = []
    for name in ("lag_off", "old_live"):
        times = [r["new_seen_s"] for r in rows if r["type"]==name]
        need(len(times)==10 and 0<min(times)<=max(times)<=plan["timeout_s"], name)
        maxima.append(max(times))
    print(f"总部接管  两组各 10 轮，首次查见新单最慢 {maxima[0]:.3f} / {maxima[1]:.3f} s，读回 64 条")
    edge = subaudit("edge_audit.py")
    need(edge == load(HERE/"edge_summary.json"), "边缘复算与摘要不一致")
    stats = edge["risk_trials"]["decisions"]
    print(f"边缘出库  {stats['requests']} 次申请，拒绝 {stats['denied']}，模拟发运 "
          f"{stats['new_movements']}，同号重试 {stats['replayed']}。已核对 {edge['records']} 条记录")
    print(f"断网补传  三站恢复后有 {edge['separate_faults']['all']['post_heal_503']} 个班次遇 503，"
          f"原号重试后补齐。两厂核验覆盖 {edge['verified_site_blobs']} 份分站图像")


def baseline():
    parts = re.split(r"(?m)^>>> ", text(ROOT/"baseline.txt"))
    expected = ["demo/trials_v3/audit.py","tools/check_network.py",
                "demo/net_v3/audit_paired.py","demo/publication/written/reanalyse.py"]
    need(not parts[0].strip() and len(parts)==5, "旧基线命令数量")
    for part, command in zip(parts[1:], expected):
        lines = part.strip().splitlines()
        need(lines[0]==command and lines[-1]=="exit 0" and
             sum(line.startswith("exit ") for line in lines)==1, "旧基线退出码 "+command)
    data = json.loads("\n".join(parts[1].strip().splitlines()[1:-1]))
    need(data["run_id"]=="MVQ3C" and data["delivery_files_verified"] and data["views"]==399 and
         data["confusion"]==dict(tn=341,fn=15,tp=37,fp=6), "旧基线识别数据")
    counts = sum(g["trials_checked"] for g in data["groups"].values())
    need(counts==16 and all(g["targets_met"] and g["all_blocks"] for g in data["groups"].values())
         and "16 cases checked" in parts[-1] and "Included (monotonic)" in parts[3], "旧基线结果")
    print(f"旧基线  归档中 4 条命令退出码均为 0，MVQ3C 共 {counts} 例。本次只核验归档")


def camera(path, batch, count):
    rows = [json.loads(line) for line in text(path).splitlines()]
    need(len(rows)==count, path.name+" 采集条数")
    for i,r in enumerate(rows):
        expected = f"B/CAM{i%4+1:02d}/{batch}/{i+1}"
        need(r["id"]==expected and r["queued"] is True and r["kind"]=="camera_sent" and
             math.isfinite(r["at"]), path.name+" 入队异常 "+expected)
    return rows[0]["id"]


def multipath(paths, failed=None):
    need(set(paths)==set("ab") and len({x["device"] for x in paths.values()})==2, "存储路径缺失")
    for s,target in [("a","10.110.10.20"),("b","10.110.20.20")]:
        p=paths[s]
        need(p["target"]==target and p["up"] is (s!=failed) and
             p["state"]==("failed faulty running" if s==failed else "active ready running"),
             "存储路径状态错误 "+s)


def secondary(status):
    a,b = (status["paths"][s] for s in "ab")
    need(status["active_path"]=="b" and a["physical_up"] and a["provider_state"]=="down" and
         a["bfd"]=="down" and a["bgp"]!="Established" and b["physical_up"] and
         b["provider_state"]=="up" and b["bfd"]=="up" and b["bgp"]=="Established","备线接管条件不全")


def clocks():
    progress=text(FIELD/"progress")
    names=["lan","tls","wan","outage","san","images","split","slo"]
    results=re.findall(r"(?m)^(\w+) result=(\d+) ",progress)
    need(progress.rstrip().endswith("finished") and
         results==[(k,"1" if k in ("outage","san") else "0") for k in names],"模块运行退出码")
    drift=[]
    for trial,file in (("outage","wan"),("san","san")):
        info=load(FIELD/(file+"-result.json"))
        log=text(FIELD/(trial+".log"))
        need(info["pass"] is True and info["timestamp_consistent"] is False and
             info["clock_range_ms"]>=30 and "timestamp_consistent" in log and
             log.rstrip().endswith("AssertionError"),"旧计时失效原因 "+trial)
        drift.append(info["clock_range_ms"])
    trials=load(FIELD/"wan-trials.json")
    need(len(trials)==10,"旧断网试验留档不全")
    for i,trial in enumerate(trials,1):
        need(trial["trial"]==i,"旧断网编号")
        secondary(trial["status_on_b"])
        camera(FIELD/f"camera-wan{i}.jsonl",f"V4Field1-wan{i}",33)
    for side in "ab":
        multipath(load(FIELD/f"san-{side}-degraded.json")["multipath"]["paths"],side)
        camera(FIELD/f"camera-san-{side}.jsonl","V4Field1-san"+side,88)
    print(f"排除旧计时  outage、san 的时钟偏差范围为 {drift[0]:.1f} / {drift[1]:.1f} ms，"
          "均超 30 ms。以下改用 Mono01 单调时钟")
    summary=load(MONO/"summary.json")
    keys=[str(n) for n in range(1,11)]+["a","b"]
    need(set(summary)==set(keys),"Mono01 试验项")
    last=0
    values=[]
    for k in keys:
        tag="Mono01"+k
        san=k in ("a","b")
        r=load(MONO/(tag+".json"))
        probe=camera(MONO/(tag+".jsonl"),tag,1)
        camera(MONO/(tag+"flow.jsonl"),tag+"flow",88 if san else 33)
        need(probe==r["id"] and last<r["t_start"]<=r["t_probe"]<r["t_obs"],"测量顺序 "+tag)
        last=r["t_obs"]
        elapsed=round(last-r["t_start"],6)
        need(0<elapsed<=(20 if san else 5) and r["pass"] and r["seconds"]==elapsed and
             summary[k]==[elapsed,True], "单调时钟重算 "+tag)
        values.append(elapsed)
        if san:
            multipath(r["multipath"]["paths"],k)
            need(r["counts"]==dict(complete=88,images=17,hash_ok=17),"存储队列或图片 "+tag)
        else:
            secondary(r["wan"])
    print(f"双站黑洞  10 轮注入到新确认 P95 为 {p95(values[:10]):.3f} s。"
          f"单断 SAN-A/B 到新确认 {values[10]:.3f} / {values[11]:.3f} s，均含退化检测")


def field_modules():
    lan=load(FIELD/"lan/summary.json")
    access={
        "hq.control":("supervisor",8446,200),"hq.image_health":("supervisor",8448,200),
        "operator.local":("operator",8447,200),"qa.read":("qa",8449,200),
        "qa.cannot_write":("qa",8449,403),"qa.control_denied":("qa",8446,0),
        "operator.uplink_denied":("operator",8446,0),"operator.camera_denied":("operator",8090,0)}
    need(lan["pass"] and set(access)==set(lan["matrix"]),"岗位矩阵缺失")
    for name,(role,port,code) in access.items():
        m=lan["matrix"][name]
        need(m["namespace"]=="mvq-"+role and m["code"]==code==m["expected_http"] and m["pass"]
             and m["destination"].endswith(":"+str(port)),name)
        if code:
            need(m["curl_exit"]==0,name+" HTTP 失败")
        else:
            need(m["curl_exit"]==28 and m["counter"] and m["after"]>m["before"],name+" 无拒绝计数")
    probes=lan["probes"]
    need(lan["before"]==lan["restored"]=={"mvq-gw1":["Master"]*2,"mvq-gw2":["Backup"]*2} and
         lan["after_primary_failure"]["mvq-gw2"]==["Master"]*2 and len(probes)==15 and
         all(p["code"]==200 and p["curl_exit"]==0 for p in probes) and
         probes[-1]["after_s"]==lan["first_success_with_secondary_master_s"],"网关与 HTTPS 探测")
    tls=load(FIELD/"tls.json")
    need(tls["pass"] and tls["stored_unique"]==11 and tls["lost_ack_replayed_once"] and
         tls["first_two_single_and_one_eight_record_batch_connections"]==1 and
         tls["connections_including_reconnect"]==2 and
         tls["fallback"]==dict(unsupported_batch_requests=1,v1_durable_acks=3),"TLS 回退及丢响应重试")
    wan=load(FIELD/"wan.json")
    need(wan["pass"] and [r["fault"] for r in wan["trials"]]==
         ["upstream-delay","downstream-delay","bandwidth","jitter"],"广域网故障项")
    for i,r in enumerate(wan["trials"]):
        opt=[r["egress"][d][0]["options"] for d in ("to-hq","to-br")]
        need(r["pass"] and len(r["observations"])==6 and "6 packets transmitted, 6 received" in r["probe"],
             r["fault"])
        if i<2:
            need(opt[i]["delay"]["delay"]==.16 and opt[1-i]["delay"]["delay"]==.008 and
                 any(o["paths"]["a"]["rtt_ms"]>120 for o in r["observations"]),"单方向时延")
        if i==2:
            need(all(o["rate"]["rate"]==250000 for o in opt),"带宽配置")
        if i==3:
            need(all(o["delay"]["jitter"]==.025 for o in opt),"时延抖动")
    need(all(o["options"]["delay"]["delay"]==.008 for o in wan["post_restore"].values()),"恢复主线")
    switched=Counter()
    for mode in ["split","slo"]:
        d=FIELD/mode
        report=load(d/"summary.json")
        series=load(d/"observations.json")
        need(report["batch"]=="V4Field1"+mode and report["mode"]==mode and report["pass"] and
             len(report["checks"])==4 and all(report["checks"].values()),"分流摘要 "+mode)
        camera(d/"producer.jsonl",report["batch"],130)
        camera(d/"hq-producer.jsonl",report["batch"]+"H",36)
        for stage,n in [("baseline",10),("class_impairment",72),("hq_archive_stall",24)]:
            need(len(series[stage])==n,mode+" "+stage)
            for s in series[stage]:
                route=s["business_paths"]["metadata"]
                need(s["mode"]==mode and not s["error"] and s["bfd"]["a"]=="up" and
                     s["paths"]["a"]["loss_pct"]==0 and route in "ab" and
                     s["business_paths"]==dict(metadata=route,image="a",query=route),mode+" 业务选路")
                for ns,pfx in (("mvq-br","10.10.50."),("mvq-hq","10.20.20.")):
                    need([s["service_fib"][ns][pfx+x+"/32"] for x in ("11","12","13")]==[route,"a",route],
                         "分流与转发表不符 "+mode)
                if route=="b":
                    need(mode=="slo" and stage=="class_impairment" and
                         s["reason"]=="business_queue_congestion","错误切换 "+stage)
                    switched[mode]+=1
    need(switched["slo"]>0 and not switched["split"],"业务分流未生效")
    print(f"网络模块  岗位 8/8、网关探测 {len(probes)}/{len(probes)}。拥塞期间两组各 72 次观测，"
          f"判定改走备线分别 {switched['split']} / {switched['slo']} 次，归档停顿时均未误切")


def storage():
    r=load(FIELD/"recovery.json")
    a,b=r["storage"],r["independent_backup_and_replacement"]
    need(r["passed"] and r["database_mounts_distinct"] and
         a["source"].startswith("/dev/mapper/") and a["maj:min"]!=b["maj:min"] and
         b["target"]!=a["target"] and b["source"]!=a["source"],"独立备份盘")
    jpeg=HERE.parent/"data/kolektorsdd/kos01/Part0.jpg"
    need(image_ref("kos01/Part0",MANIFEST)[0]==r["retained_source_jpeg_sha256"],"留图来源")
    need([x["path"] for x in r["paths_exercised"]]==["a","b"],"退化路径覆盖")
    for x in r["paths_exercised"]:
        multipath(x["paths"],x["path"])
        multipath(x["recovered"])
        need(x["new_return"]=="RET-"+x["path"] and x["status"]=="down","退化写入")
    snapshot=r["snapshot"]
    need(snapshot==r["replacement_at_first_read"] and snapshot["events"]==6 and snapshot["images"]==1
         and r["rpo_events"]==0 and r["old_writer_http"]==503 and r["stale_snapshot_refused"]
         and r["verified_return"]=="RET-RECOVER" and r["successor_write"]=="RET-AFTER","归档恢复与拒写")
    files=list((ROOT/"san-blackout").glob("*.json"))
    need(len(files)==1,"短时双断只应有一次验收记录")
    d=load(files[0])
    source=(HERE/"san_blackout.py").read_bytes().replace(b"\r\n",b"\n")
    need(hashlib.sha256(source).hexdigest()==d["source_sha256"],"双断脚本版本")
    multipath(d["initial"])
    multipath(d["final_paths"])
    base=d["baseline"]
    need(d["passed"] and base["mount"]==a and base["bytes"]==4096 and d["watchdog_exit"]==0,
         "双断挂载或测试长度")
    for side in ("mvq-tgta","mvq-tgtb"):
        states=[d[k][side] for k in ("before","down","before_restore","after")]
        need(len({s["index"] for s in states})==1 and
             [s["admin_up"] for s in states]==[True,False,False,True] and
             [s["operstate"] for s in states]==["UP","DOWN","DOWN","UP"],"双断现场状态 "+side)
    need(d["early_response"] is None and d["issued"]["phase"]=="before_fsync" and
         0<d["dual_down_s"]<d["issued_s"]<d["issued_s"]+d["wait_s"]<=d["restore_start_s"]<
         d["restore_end_s"]<d["ack_seen_s"] and d["wait_s"]>=d["hold_s"]==2 and
         d["ack"]["phase"]=="ack" and d["readback"]["equal"] and
         d["readback"]["digest"]==base["digest"],"双断期间提前确认、时序异常或回读不符")
    print(f"存储恢复  独立盘核对 6 个事件和 1 张图。短时双断 {d['wait_s']:.3f} s 内未见应答，"
          f"从注入起 {d['ack_seen_s']:.3f} s 收到应答，4 KiB 回读一致")


def packets(file, expected):
    """Classic pcap, raw IP. Compare both directions and application ports, never infer roles from TLS."""
    data=file.read_bytes()
    need(data[:4]==b"\xd4\xc3\xb2\xa1" and struct.unpack_from("<I",data,20)[0]==101,file.name+" 格式")
    start=24
    frames=Counter()
    while start<len(data):
        _,_,size,wire=struct.unpack_from("<IIII",data,start)
        start+=16
        pkt=data[start:start+size]
        start+=size
        need(len(pkt)==size and 24<=size<=wire and pkt[0]>>4==4,file.name+" 包不完整")
        src,dst=socket.inet_ntoa(pkt[12:16]),socket.inet_ntoa(pkt[16:20])
        left,right=struct.unpack_from("!HH",pkt,(pkt[0]&15)*4)
        frames[(pkt[9],src,dst,min(left,right))]+=1
    log=text(file.with_suffix(".log"))
    need(set(frames)==expected and f"{sum(frames.values())} packets captured" in log and
         "0 packets dropped by kernel" in log,file.name+" 双向或端口核对")


def joint():
    auth={}
    for line in text(NET/"authority.txt").splitlines():
        site,code,raw=line.split(" ",2)
        need(code=="200" and site not in auth,"联合试验身份回执")
        auth[site]=json.loads(raw)
    need(set(auth)==set("ab") and all(auth[s]["owner"]=="a" and auth[s]["site"]==s
         and auth[s]["ready"] is (s=="a") for s in "ab") and all(auth["a"][f]==auth["b"][f]
         for f in ("head","epoch","digest")), "主备角色与日志不一致")
    epoch=auth["a"]["epoch"]
    previous=dict(n=auth["a"]["head"],hash=auth["a"]["digest"])
    # Role names are explicit in the collector. Encrypted packets alone cannot establish them.
    tree=ast.parse(text(HERE/"joint.py"))
    calls=[c for c in ast.walk(tree) if isinstance(c,ast.Call) and ast.unparse(c.func)=="hq.request"]
    roles={(ast.literal_eval(c.args[0]),ast.literal_eval(c.args[1]),ast.literal_eval(c.args[2]),
            ast.literal_eval(c.args[3].left if isinstance(c.args[3],ast.BinOp) else c.args[3]))
           for c in calls}
    need(roles=={("b","a","edge","/event"),("b","a","qa","/event?id=")}, "采集脚本提交和查询岗位")
    outer={"10.10.50.21","10.20.20.21"}
    inner={"10.41.0.1","10.42.0.1"}
    for link in "ab":
        packets(NET/f"wg-{link}.pcap",{(17,x,y,51101) for x in outer for y in outer if x!=y})
    packets(NET/"wgab.pcap",{(6,x,y,p) for x in inner for y in inner if x!=y for p in (8446,8449)})
    reread=load(JOINT.parent/"Joint05-readback.json")
    events=reread["events"]
    need(reread["epoch"]==epoch and reread["site"]=="a" and len(events)==320,"联合试验读回")
    summary=load(JOINT/"summary.json")
    logged=text(NET/"times.txt").splitlines()
    need(len(summary)==len(logged)==10 and
         sorted(x.name for x in JOINT.glob("[0-9]*.json"))==[f"{i:02}.json" for i in range(1,11)],
         "联合试验轮次")
    ids=set()
    last=0
    recoveries=[]
    quantiles=[]
    for i in range(1,11):
        r=load(JOINT/f"{i:02}.json")
        prefix=f"Joint05_{i}_"
        need(r["round"]==i and len(r["samples"])==30,prefix+" 样本数")
        for label,dev in [("before","a"),("backup","b"),("after","b"),("restored","a")]:
            routes=r[label]
            need(len(routes)==2 and all(path.startswith(dst+" via ") and " dev wg-"+dev+" " in path
                 for path,dst in zip(routes,("10.10.50.21","10.20.20.21"))),prefix+" 双向路由 "+label)
        need(r["warm"]["t_seen"]<=r["inject"]<r["first"]["t_start"] and
             r["first"]["t_seen"]<=r["ready"]<=r["samples"][0]["t_start"],prefix+" 故障时序")
        rows=[r["warm"],r["first"]]+r["samples"]
        durations=[]
        for k,row in enumerate(rows):
            ident=prefix+(("warm","first")[k] if k<2 else str(k-2))
            need(row["id"]==ident and ident not in ids and row["rev"]==previous["n"]+1 and
                 row["epoch"]==epoch and row["codes"][-1] in (200,201) and
                 all(code==503 for code in row["codes"][:-1]),ident+" 编号、位置或任期")
            item=events[len(ids)]
            intent=dict(id=ident,kind="edge_fact",body=dict(test="synthetic-link-probe",sample=ident))
            need(item==dict(intent,site="a",epoch=epoch,intent=hash_json(intent),risk=0),ident+" 内容不符")
            ids.add(ident)
            previous=dict(n=row["rev"],hash=hash_json([previous,item]))
            need(last<row["t_start"]<row["t_ack"]<row["t_seen"],ident+" 非单调时序")
            last=row["t_seen"]
            dt=round(last-row["t_start"],6)
            need(dt==row["dt"],ident+" 查询用时")
            if k>=2:
                durations.append(dt)
        elapsed=round(r["first"]["t_ack"]-r["inject"],6)
        latency=p95(durations)
        stats=dict(round=i,recovery_s=elapsed,p95_s=latency)
        need(elapsed==r["recovery_s"] and latency==r["p95_s"] and stats==summary[i-1] and
             [float(x) for x in logged[i-1].split()]==[i,elapsed,latency],prefix+" 计时汇总")
        recoveries.append(elapsed)
        quantiles.append(latency)
    print(f"联合试验  10 轮共 {len(ids)} 条唯一事件，320 条读回一致。恢复中位数 "
          f"{statistics.median(recoveries):.3f} s，最大 {max(recoveries):.3f} s。"
          f"各轮 30 条稳态请求首见 P95 为 {min(quantiles):.3f}–{max(quantiles):.3f} s")
    return previous


def restored(head):
    comparison=load(FINAL/"comparison.json")
    snap=load(FINAL/"snapshot.json")
    need(comparison["positions"]==head["n"]==1493 and comparison["same_head"] is True and
         comparison["keys_and_bytes_equal"] is True and comparison["images_included"] is False and
         re.fullmatch("[0-9a-f]{64}",comparison["log_sha256"]),"快照恢复比较")
    members=set()
    terms=set()
    for i,s in enumerate("abc",1):
        need(load(FINAL/(s+"-head.txt"))==head and (FINAL/(s+".alarms")).read_bytes()==b"",
             s.upper()+" 站链尾或告警")
        item,=load(FINAL/(s+".json"))
        status=item["Status"]
        header=status["header"]
        need(item["Endpoint"]==f"https://10.4{i}.0.1:2379" and status["raftAppliedIndex"]==status["raftIndex"]
             and status["raftTerm"]==header["raft_term"] and not status.get("errors"),s.upper()+" 站状态")
        members.add(header["member_id"])
        terms.add((header["cluster_id"],status["leader"],status["raftTerm"]))
    need(len(terms)==1 and len(members)==3 and next(iter(terms))[1] in members and
         snap["totalKey"]>=head["n"] and snap["totalSize"]>0 and snap["revision"]>0,"集群身份或快照元数据")
    print(f"原场次核对  按 320 条事件续算到位置 {head['n']}，与三站末尾摘要相同，告警为空。"
          "快照恢复对照记录显示键和值一致，未包含图像")


def review():
    hq = subaudit("hq_audit.py",str(ROOT/"hq"/"ReviewHQ"))
    need(hq["run"]=="ReviewHQ" and hq["checked"]==5 and not hq["failed"] and
         not hq["trace_only"] and hq["acknowledged_in_passed_trials"]==hq["client_readback"]==16,
         "修订后总部复测不全")
    edge = subaudit("review_audit.py")
    need(edge["events"]==720 and edge["verified_copies"]==80 and
         edge["interval"]==[1510,2229] and edge["directions"]=={"a->b":10,"b->a":10},
         "修订后边缘复测不全")
    print("独立复测  两类接管各 2 轮及一组附加对照，16 条读回。另 20 班复核 720 条事件、80 份图像副本。")


def gateway_proof():
    prev=subaudit("lan_trace.py")
    need(prev["user_8447_frames"]==[289,0,289] and
         prev["final_probe_elapsed_s"]==3.1475 and not prev["forwarding_migration_proven"],
         "原网关抓包与观测不符")
    proc=subprocess.run([sys.executable,"-B",str(HERE/"lan_retest.py")],cwd=HERE,
                        timeout=25,capture_output=True,encoding="utf8")
    need(proc.returncode==0,"独立网关补测未通过 "+proc.stderr[-500:])
    print("网关复查  原试验仅核实双组主状态及 HTTPS。独立补测中，两次 TCP 新连接双向先经网关 1，后经网关 2。")


def main():
    global MANIFEST
    if sys.argv[1:] not in ([],["--manifest-only"]):
        raise ValueError("usage: python -B demo/v4/audit.py [--manifest-only]")
    MANIFEST=len(sys.argv)>1
    print("图像仅按发布清单核对摘要和大小，未读取源图。" if MANIFEST else "按原始 JPEG 字节核对源图和发布清单。")
    if not __debug__:
        raise RuntimeError("请关闭 Python 优化模式并使用 python -B")
    baseline()
    hq_and_edge()
    clocks()
    field_modules()
    gateway_proof()
    storage()
    restored(joint())
    review()
    print("离线复算通过。以上数据来自归档记录，未重跑故障试验。")


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print(f"复算失败  {type(exc).__name__}  {exc}",file=sys.stderr)
        raise SystemExit(1)

