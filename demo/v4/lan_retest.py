"""Replay captured TCP probes, or use --run --folder /tmp/new-folder in an
idle disposable WSL lab as root. No WAN, HTTPS, production or timing claims.
A clean new virtual LAN is used. Each fresh request follows ARP relearning,
with a two-interface primary fault between the two independent connections.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess as sp
import sys
import tempfile
import time

HERE=Path(__file__).resolve().parent
GATEWAY=HERE.parent/"net_v3"/"gateway.sh"
VMAC=["00:00:5e:00:01:28","00:00:5e:00:01:29"]
CLIENT="10.20.40.10"
EDGE="10.20.20.10"
SERVER="""import socket
with socket.socket() as sock:
 sock.bind(('10.20.20.10',8447))
 sock.listen(3)
 sock.settimeout(40)
 for _ in range(2):
  c,_=sock.accept()
  with c:
   c.settimeout(3)
   c.sendall(b'ack:'+c.recv(128))
"""
PROBE="""import socket,sys
port=int(sys.argv[1])
with socket.socket() as sock:
 sock.settimeout(4)
 sock.bind(('10.20.40.10',port))
 sock.connect(('10.20.20.10',8447))
 sock.sendall(b'probe')
 print(sock.recv(128).decode())
"""


def need(ok,message):
    if not ok:
        raise RuntimeError(message)


def run(*args,timeout=5):
    return sp.check_output(list(args),timeout=timeout,text=True,stderr=sp.PIPE).strip()


def finish(p,interrupt=False):
    if p.poll() is not None:
        return
    p.send_signal(signal.SIGINT if interrupt else signal.SIGTERM)
    try:
        p.wait(timeout=2)
    except sp.TimeoutExpired:
        p.kill()
        p.wait(timeout=2)


def extract(path,port):
    raw=path.read_bytes()
    need(raw[:4]==bytes.fromhex("d4c3b2a1") and struct.unpack_from("<I",raw,20)[0]==1,"pcap header")
    i=24
    rows=[]
    arp=[]
    while i<len(raw):
        n=struct.unpack_from("<I",raw,i+8)[0]
        pkt=raw[i+16:i+16+n]
        i+=16+n
        need(n==len(pkt),"truncated pcap")
        if pkt[12:14]==b"\x08\x06" and pkt[20:22]==b"\x00\x02":
            sender=socket.inet_ntoa(pkt[28:32])
            if sender in ("10.20.40.1","10.20.254.4"):
                need(pkt[6:12]==pkt[22:28],"ARP and frame source differ")
                arp.append((sender,pkt[22:28].hex(":")))
        if pkt[12:14]!=b"\x08\x00" or pkt[23]!=6:
            continue
        src,dst=socket.inet_ntoa(pkt[26:30]),socket.inet_ntoa(pkt[30:34])
        j=14+4*(pkt[14]&15)
        left,right,seq,ack=struct.unpack_from("!HHII",pkt,j)
        total=struct.unpack_from("!H",pkt,16)[0]
        size=total-(j-14)-4*(pkt[j+12]>>4)
        if (src,dst,left,right)==(CLIENT,EDGE,port,8447):
            side="request"
        elif (src,dst,left,right)==(EDGE,CLIENT,8447,port):
            side="reply"
        else:
            continue
        if size:
            expected=b"probe" if side=="request" else b"ack:probe"
            need(pkt[j+4*(pkt[j+12]>>4):14+total]==expected,"unexpected TCP data")
        rows.append(dict(side=side,seq=seq,ack=ack,ttl=pkt[22],size=size,
                         src=pkt[6:12].hex(":"),dst=pkt[:6].hex(":"),flags=pkt[j+13]))
    return rows,arp


def verify(folder,stage,row,idx):
    port=41001+idx
    need(row["port"]==port and row["ack"]=="ack:probe" and row["neighbors"]==VMAC,"VIP or echo")
    need(row["roles"][idx]==["Master"]*2,"master")
    if not idx:
        need(row["roles"][1]==["Backup"]*2,"backup")
    frames={}
    for i in range(2):
        for face in ("user","core"):
            f=folder/f"{stage}-{face}{i+1}.pcap"
            v,arp=extract(f,port)
            frames[face,i]=v
            expected=("10.20.40.1",VMAC[0]) if face=="user" else ("10.20.254.4",VMAC[1])
            need(set(arp)==({expected} if idx==i else set()),"wrong or missing ARP response "+f.name)
            if i!=idx:
                need(not any(x["size"]>0 for x in v),"unexpected payload "+f.name)
    result={}
    for side,inside,outside,vmac,size in [("request","user","core",VMAC[0],5),
                                         ("reply","core","user",VMAC[1],9)]:
        incoming=[x for x in frames[inside,idx] if x["side"]==side]
        outgoing=[x for x in frames[outside,idx] if x["side"]==side]
        need(any(x["flags"] & 2 for x in incoming),"missing fresh handshake "+side)
        data=[x for x in incoming if x["size"]==size]
        need(data and all(x["dst"]==vmac for x in data),"virtual destination "+side)
        matched=next(((x,y) for x in data for y in outgoing if x["ttl"]==y["ttl"]+1
                      and all(x[k]==y[k] for k in ("seq","ack","size"))),None)
        need(matched,"matched TTL / sequence "+side)
        x,y=matched
        need(y["src"]==row["mac"][idx][outside],"egress MAC")
        result[side]=dict(ingress=inside,egress=outside,target_mac=x["dst"],source_mac=y["src"],
                          bytes=x["size"],ttl=[x["ttl"],y["ttl"]],seq=x["seq"],ack=x["ack"])
    need(result["reply"]["ack"]==(result["request"]["seq"]+5)%2**32 and
         result["request"]["ack"]==result["reply"]["seq"],"request / reply pair")
    return result


def exercise(tmp):
    token="lr"+secrets.token_hex(3)
    br,op,edge=token+"br",token+"op",token+"ed"
    gw=[token+"g1",token+"g2"]
    need(not run("ip","netns","list"),"use an idle disposable lab")
    for ns in [br,op,edge,*gw]:
        need(not (Path("/run/frr")/ns).exists(),"pathspace occupied")
    source=GATEWAY.read_text()
    need("net.ipv4.conf.all.arp_ignore=1" in source,"gateway must restrict ARP to the owning interface")
    # Adapt only identifiers. Preserve interfaces, addressing, timers and priorities.
    for old,new in [("mvq-gw1",gw[0]),("mvq-gw2",gw[1]),("mvq-operator",op),("mvq-br",br),
                    ("/run/mvq-gateway",str(tmp/"ownership")),("/run/lock/mvq-vrrp.lock",str(tmp/"lock"))]:
        source=source.replace(old,new)
    script=tmp/"gateway.sh"
    script.write_text(source)
    def gateway(cmd):
        return run("bash",script,cmd,timeout=17)
    def ip(ns,*args):
        return run("ip","-n",ns,*args)
    def inside(ns,*args):
        return run("ip","netns","exec",ns,*args,timeout=7)
    def start(stack,ns,*args,pcap=False):
        p=sp.Popen(["ip","netns","exec",ns,*args],stdout=sp.DEVNULL,stderr=sp.DEVNULL)
        stack.callback(finish,p,pcap)
        return p
    def mac(ns,iface):
        return json.loads(ip(ns,"-j","link","show",iface))[0]["address"]
    def states():
        return [re.findall(r"Status \(v4\)\s+(\w+)",inside(ns,"vtysh","-N",ns,
                "-d","vrrpd","-c","show vrrp")) for ns in gw]
    result=dict(scope="Independent VLAN 40 / TCP 8447 echo, not HTTPS or a timing test",
                gateway_sha256=hashlib.sha256(GATEWAY.read_bytes()).hexdigest())
    with ExitStack() as stack:
        for ns in [br,op,edge]:
            run("ip","netns","add",ns)
            stack.callback(run,"ip","netns","delete",ns)
            ip(ns,"link","set","lo","up")
        ip(br,"link","add","lan","type","bridge","vlan_filtering","1","vlan_default_pvid","0")
        ip(br,"link","set","lan","up")
        inside(br,"bridge","vlan","add","dev","lan","vid","40","self")
        ip(br,"link","add","link","lan","name","lan.40","type","vlan","id","40")
        ip(br,"link","set","lan.40","up")
        ip(br,"addr","add","10.20.40.1/24","dev","lan.40")
        for name,peer,address,via in [("op",op,CLIENT,"10.20.40.1"),("ed",edge,EDGE,"10.20.20.1")]:
            ip(br,"link","add",name,"type","veth","peer","name","eth0","netns",peer)
            ip(br,"link","set",name,"up")
            ip(peer,"link","set","eth0","up")
            ip(peer,"addr","add",address+"/24","dev","eth0")
            ip(peer,"route","add","default","via",via)
        ip(br,"link","set","op","master","lan")
        inside(br,"bridge","vlan","add","dev","op","vid","40","pvid","untagged")
        ip(br,"addr","add","10.20.20.1/24","dev","ed")
        inside(br,"sysctl","-qw","net.ipv4.ip_forward=1")
        stack.callback(gateway,"down")
        gateway("up")
        for ns in gw:
            need(inside(ns,"sysctl","-n","net.ipv4.conf.all.arp_ignore")=="1","ARP guard")
        service=start(stack,edge,sys.executable,"-B","-c",SERVER)
        for i,stage in enumerate(("before","after")):
            with ExitStack() as caps:
                for k in range(2):
                    for name in ["user","core"]:
                        start(caps,br,"tcpdump","--immediate-mode","-Z","root","-U","-s","80","-n","-i",f"gw-{name}{k}",
                              "-w",str(tmp/f"{stage}-{name}{k+1}.pcap"),"arp or tcp port 8447",pcap=True)
                time.sleep(.4)
                if i:
                    gateway("failover")
                for _ in range(28):
                    roles=states()
                    if roles[i]==["Master"]*2:
                        break
                    time.sleep(.25)
                need(roles[i]==["Master"]*2,str(roles))
                row=result[stage]=dict(roles=roles,port=41001+i,mac=[
                    {f:mac(ns,f+"0") for f in ("user","core")} for ns in gw])
                for ns,dev in [(op,"eth0"),(br,"gw-transit")]:
                    ip(ns,"neigh","flush","dev",dev)
                row["ack"]=inside(op,sys.executable,"-B","-c",PROBE,str(row["port"]))
                row["neighbors"]=[json.loads(ip(ns,"-j","neigh","show","to",addr,"dev",dev))[0]["lladdr"]
                    for ns,dev,addr in [(op,"eth0","10.20.40.1"),(br,"gw-transit","10.20.254.4")]]
                time.sleep(.25)
            print(stage,roles,row["neighbors"],row["ack"],flush=True)
            row["payload"]=verify(tmp,stage,row,i)
        need(service.wait(timeout=2)==0,"echo server")
    need(all(not (Path("/run/netns")/ns).exists() for ns in [br,op,edge,*gw]),"namespace cleanup")
    return result


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--run",action="store_true",help="root in a clean WSL lab; otherwise just audit")
    cli.add_argument("--folder",type=Path,default=HERE.parent/"evidence"/"v4"/"lan-retest")
    a=cli.parse_args()
    if a.run:
        need(hasattr(os,"geteuid") and os.geteuid()==0 and not a.folder.exists(),"root and a fresh output folder required")
        def interrupted(*args):
            raise RuntimeError("timeout or interruption")
        signal.signal(signal.SIGTERM,interrupted)
        signal.signal(signal.SIGALRM,interrupted)
        signal.alarm(68)
        with tempfile.TemporaryDirectory(dir="/run",prefix="lr-") as scratch:
            tmp=Path(scratch)
            data=exercise(tmp)
            a.folder.mkdir(parents=True)
            for cap in tmp.glob("*.pcap"):
                shutil.copyfile(cap,a.folder/cap.name)
            (a.folder/"summary.json").write_text(json.dumps(data,indent=2)+"\n")
        signal.alarm(0)
    data=json.loads((a.folder/"summary.json").read_bytes())
    need(data["gateway_sha256"]==hashlib.sha256(GATEWAY.read_bytes()).hexdigest(),"script changed")
    for i,label in enumerate(("before","after")):
        need(verify(a.folder,label,data[label],i)==data[label]["payload"],"summary mismatch")
    print("VLAN 40, TCP 8447: two-way forwarding via GW1 then GW2; both virtual MACs verified")


if __name__=="__main__":
    main()
