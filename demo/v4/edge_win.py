"""Windows console entrypoint for the WSL demonstration. Only a single local role link is printed."""
import argparse
from pathlib import Path
import subprocess
import sys


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["up","down","status","link","audit"],nargs="?",default="up")
    parser.add_argument("--site",choices=["a","b"],default="b")
    parser.add_argument("--role",choices=["viewer","operator","supervisor"],default="viewer")
    parser.add_argument("--distribution",default="Ubuntu-24.04")
    args=parser.parse_args()
    folder=Path(__file__).resolve().parent
    if args.action=="audit":
        subprocess.run([sys.executable,"-B",str(folder/"edge_audit.py")],check=True,timeout=45)
        return
    cmd=["wsl.exe","-d",args.distribution,"-u","root","--cd",str(folder),
         "--exec","python3","-B","edge_run.py"]
    if args.action!="link":
        subprocess.run(cmd+[args.action],timeout=40,check=True)
    if args.action in ("link","up"):
        print("Open the following local URL privately. Site %s / %s"%(args.site.upper(),args.role),flush=True)
        subprocess.run(cmd+["link","--site",args.site,"--role",args.role],timeout=10,check=True)


if __name__=="__main__":
    main()
