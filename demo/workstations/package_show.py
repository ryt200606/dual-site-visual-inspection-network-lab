"""Package a verified, uncut workstation session and an offline evidence viewer."""
import argparse
import base64
import hashlib
import html
import json
from pathlib import Path
import subprocess

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
SHOW=HERE.parent/"evidence"/"v3"/"showcase"
DEST=ROOT/"deliverables"


def sha(path):
    with path.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()


def validate(session):
    assert session.get("completed") and not session.get("error") and all(session["checks"].values())
    assert session["mode"]=="network"
    frames=session["frames"]
    assert len(frames)==7 and all(b["at"]>a["at"] for a,b in zip(frames,frames[1:]))
    offline=frames[1]; x=offline["state"]["inspections"][0]
    assert x["predicted_verdict"]=="NG" and x["local_saved"] and not x["hq_confirmed"]
    assert offline["telemetry"]["state"]["business_paths"]["metadata"]=="none"
    assert any(e["kind"]=="shipment_blocked" for e in frames[2]["state"]["events"])
    y=next(r for r in frames[3]["state"]["inspections"] if r["id"]==x["id"])
    assert x["source_sha256"]==y["source_sha256"] and y["image_archived"]
    assert any(r["status"]=="sample_ok" for r in frames[-1]["state"]["receipts"])
    assert any(r["status"]=="applied" and r["action"]=="release" for r in frames[-1]["state"]["receipts"])
    assert len(frames[-1]["state"]["returns"])==1
    return x,y


def build(run, ffmpeg):
    path=SHOW/run
    s=json.loads((path/"session.json").read_bytes())
    original,central=validate(s)
    DEST.mkdir(exist_ok=True)
    frames=[]
    for stage in s["frames"]:
        img=path/stage["image"]
        frames.append(dict(stage,image="data:image/png;base64,"+base64.b64encode(img.read_bytes()).decode(),sha256=sha(img)))
    packet=json.dumps(dict(run_id=run,frames=frames),ensure_ascii=False,separators=(",",":")).replace("<","\\u003c")
    replay=DEST/"质检处置_离线实测回放.html"
    template=(HERE/"replay.html").read_text(encoding="utf-8")
    replay.write_text(template.replace("/*SESSION*/",packet).replace("@@RUN@@",html.escape(run)),encoding="utf-8")
    video=DEST/"质检处置_连续实操.mp4"
    cmd=[ffmpeg,"-nostdin","-hide_banner","-loglevel","error","-y","-i",str(path/"continuous.webm"),"-map","0:v:0","-an",
         "-c:v","libx264","-threads","2","-preset","fast","-crf","20","-pix_fmt","yuv420p","-movflags","+faststart",str(video)]
    subprocess.run(cmd,check=True,timeout=240)
    subprocess.run([ffmpeg,"-v","error","-i",str(video),"-f","null","-"],check=True,timeout=120)
    latest={"run_id":run,"mode":"real WSL namespaces, dual WAN, QEMU HQ, live CPU inference","session":str((path/"session.json").relative_to(ROOT).as_posix()),
        "session_sha256":sha(path/"session.json"),"stages":len(frames),"original_record":original["id"],"source_id":original["source_id"],
        "source_sha256":original["source_sha256"],"hq_sha256":central["source_sha256"],"checks":s["checks"],
        "video_sha256":sha(video),"replay_sha256":sha(replay),"raw_video_sha256":sha(path/"continuous.webm")}
    (SHOW/"latest.json").write_text(json.dumps(latest,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(latest,ensure_ascii=False))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("run",nargs="?");p.add_argument("--ffmpeg",default="ffmpeg")
    a=p.parse_args()
    if a.run:
        selected=a.run
    else:
        index=json.loads((ROOT/"demo/publication/sources.json").read_bytes())["runs"]["showcase"]
        selected=index["run_id"]
        original=SHOW/selected/"session.json"
        if sha(original)!=index["session_sha256"]:
            raise ValueError("Published session does not match the evidence index")
    build(selected,a.ffmpeg)

