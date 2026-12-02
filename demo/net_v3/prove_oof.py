"""Send known model/label disagreements through both real camera endpoints."""
import argparse
import json
from pathlib import Path
import ssl
import subprocess
import sys
from urllib.parse import urlencode

DEMO = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(DEMO))
import acceptance as lab
import industrial_workload as workload
import quality


def prove(batch,out):
    actual=workload.decision_catalog(False)
    pred=workload.decision_catalog(True)
    different=[k for k in pred if actual[k]["verdict"]!=pred[k]["verdict"]]
    cases=[next(k for k in different if pred[k]["verdict"]==direction)
           for direction in ("OK","NG") if any(pred[k]["verdict"]==direction for k in different)]
    if not cases:
        raise ValueError("there is no disagreement to disambiguate the source")
    rows=[{"seq":i,"camera":"CAM01","source":pred[k]} for i,k in enumerate(cases,1)]
    payloads,_,_=workload.prepare_batch(rows,batch)
    evidence=[]
    for site,ns,server in [("B","mvq-camera","10.20.10.20"),("A","mvq-hqcam","10.10.10.20")]:
        for source,body in zip(cases,payloads):
            data=json.loads(body)
            data["metadata"]["site"]=site
            reply=subprocess.run(["ip","netns","exec",ns,"curl","--noproxy","*","-sfS","--max-time","8",
                                  "--data-binary","@-","http://"+server+":8090/camera/frame"],
                                 input=quality.json_bytes(data),capture_output=True,check=True,timeout=10)
            evidence.append({"id":json.loads(reply.stdout)["id"],"site":site,"source":source,
                             "ground_truth":actual[source]["verdict"],"model":pred[source]["verdict"],
                             "model_version":pred[source]["model_version"]})
    complete=lab.wait_drained(batch,len(evidence))
    tls=ssl.create_default_context(cafile=str(lab.STATE/"tls.crt"))
    for item in evidence:
        q=urlencode({"id":item["id"]})
        row=json.loads(quality.request("https://10.10.50.11:8445/v2/record?"+q,tls=tls))
        item["archived"]=row["verdict"]
        item["pass"]=(row["verdict"]==item["model"] and row["verdict"]!=item["ground_truth"]
                      and bool(row["has_image"])==(row["verdict"]=="NG"))
    result={"comparison":"frozen out-of-fold predictions versus source annotations; actual LAN/WAN/archive",
            "pass":all(x["pass"] for x in evidence),"source_manifest_records":len(pred),"archive":complete,"cases":evidence}
    out.parent.mkdir(parents=True,exist_ok=True)
    out.write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result))
    return result["pass"]


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--batch",required=True)
    p.add_argument("--out",type=Path,required=True)
    args=p.parse_args()
    raise SystemExit(0 if prove(args.batch,args.out) else 1)
