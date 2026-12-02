"""Observe two physical Linux namespaces reporting different lots of one supplier batch."""
import argparse
import base64
import hashlib
import http.client
import json
from pathlib import Path
import ssl
import subprocess
import sys
import time
from urllib.parse import urlencode

DEMO=Path(__file__).resolve().parents[1]
OPS=Path("/var/tmp/mvq-course-demo/operations-v3")
CA=OPS.parent/"tls.crt"
STATIONS={
    "A":("mvq-operator-a","10.10.20.10",8447,OPS/"site-a"/"edge.crt",OPS/"site-a"/"operator.json","operator:A"),
    "B":("mvq-operator","10.20.20.10",8447,CA,OPS/"operator-b.json","operator:B"),
    "HQ":("mvq-supervisor","10.10.50.13",8446,CA,OPS/"hq.json","hq"),
    "image":("mvq-supervisor","10.10.50.12",8448,CA,OPS/"hq.json","hq"),
}


def single(request):
    _,host,port,cert,_,_=STATIONS[request["station"]]
    _,_,_,_,path,identity=STATIONS[request.get("credential",request["station"])]
    token=json.loads(path.read_bytes())["tokens"][identity]
    conn=http.client.HTTPSConnection(host,port,context=ssl.create_default_context(cafile=str(cert)),timeout=12)
    try:
        body=json.dumps(request["body"]).encode() if "body" in request else None
        conn.request("POST" if body else "GET",request["route"],body,{"Authorization":"Bearer "+token,"Content-Type":"application/json"})
        res=conn.getresponse()
        raw=res.read()
        value=(json.loads(raw) if "json" in (res.getheader("Content-Type") or "") else
               {"bytes":len(raw),"sha256":hashlib.sha256(raw).hexdigest()})
        return {"status":res.status,"value":value}
    finally:
        conn.close()


def call(station,route,body=None,credential=None):
    req={"station":station,"route":route}
    if body is not None: req["body"]=body
    if credential is not None: req["credential"]=credential
    proc=subprocess.run(["ip","netns","exec",STATIONS[station][0],sys.executable,__file__,"--request"],
                        input=json.dumps(req).encode(),capture_output=True,timeout=18,check=True)
    return json.loads(proc.stdout)


def prove(tag,out):
    expected=[]
    for site,source in (("A","kos01/Part5"),("B","kos05/Part1")):
        blob=(DEMO/"data"/"kolektorsdd"/(source+".jpg")).read_bytes()
        key=f"{site}/CAM01/{tag}/1"
        lot=site+"-"+tag
        request={"id":key,"lot":lot,"supplier_lot":tag,"source_id":source,"image_b64":base64.b64encode(blob).decode()}
        result=call(site,"/v3/inspection",request)
        repeated=call(site,"/v3/inspection",request)
        assert result["status"] in (200,201) and repeated["status"] in (200,201),(result["status"],result["value"])
        prediction=result["value"]
        image_hash=hashlib.sha256(blob).hexdigest()
        assert (prediction.get("source_sha256")==image_hash and prediction.get("model_version")
                and prediction["model_version"]!="fixture-only" and prediction.get("supplier_lot")==tag)
        expected.append({"site":site,"namespace":STATIONS[site][0],"id":key,"lot":lot,"source":source,
                         "sha256":image_hash,"model":prediction["model_version"],"predicted_verdict":prediction["predicted_verdict"]})
    denied=call("A","/v3/state?site=A",credential="B")
    assert denied["status"] in (401,403),denied
    start=time.monotonic()
    trace=None
    visible={}
    while time.monotonic()-start<45:
        trace=call("HQ","/v3/trace?"+urlencode({"id":tag}))
        if trace["status"]==200:
            view=trace["value"]
            visible={(x.get("site"),x.get("lot")) for x in view["lots"]}
            if (view.get("matched_by")=="supplier_lot" and visible=={(x["site"],x["lot"]) for x in expected}
                    and len(view["inspections"])==2):
                images=[call("image","/v3/image?"+urlencode({"id":x["id"]})) for x in expected]
                if all(r["status"]==200 and r["value"].get("sha256")==x["sha256"] for x,r in zip(expected,images)):
                    break
        time.sleep(.4)
    else:
        raise RuntimeError(f"Headquarters did not confirm both lots/images, last HTTP {trace and trace['status']} and lots {visible}")
    result={"pass":True,"scope":"two lab workstations in distinct real namespaces; local HQ site and remote WireGuard site",
            "supplier_lot":tag,"records":expected,"hq_linked_lots":sorted(visible),"hq_record_count":len(trace["value"]["inspections"]),
            "two_durable_images_match":True,"other_site_credential_http":denied["status"],
            "at_utc_s":time.time()}
    out.parent.mkdir(parents=True,exist_ok=True)
    out.write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result))


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--request",action="store_true")
    p.add_argument("--tag")
    p.add_argument("--out",type=Path)
    args=p.parse_args()
    if args.request:
        print(json.dumps(single(json.load(sys.stdin))))
    elif args.tag and args.out:
        prove(args.tag,args.out)
    else:
        p.error("use --tag and --out")
