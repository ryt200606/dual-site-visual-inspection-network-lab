"""Sample Windows AC mode and CPU utilization for a registered campaign."""
import argparse
import ctypes
from ctypes import wintypes
import importlib.util
import json
from pathlib import Path
import time

HERE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("host_power",HERE.parent/"host-performance.py")
power=importlib.util.module_from_spec(spec)
spec.loader.exec_module(power)


def ticks():
    values=[wintypes.FILETIME() for _ in range(3)]
    if not ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(v) for v in values)):
        raise ctypes.WinError()
    return tuple((v.dwHighDateTime<<32)+v.dwLowDateTime for v in values)


def monitor(run):
    target=run/"host";target.mkdir(parents=True,exist_ok=True)
    if (target/"finish").exists(): raise ValueError("finished campaign")
    k=ctypes.WinDLL("kernel32");k.SetThreadExecutionState.argtypes=[wintypes.DWORD];k.SetThreadExecutionState.restype=wintypes.DWORD
    if not k.SetThreadExecutionState(0x80000001): raise ctypes.WinError()
    try:
        with (target/"power-samples.jsonl").open("x",encoding="utf-8",buffering=1) as log:
            before=ticks();deadline=time.monotonic()
            while True:
                try: state=power.snapshot()
                except OSError as exc: state={"at":time.time(),"valid":False,"error":str(exc)}
                now=ticks(); idle,kernel,user=(b-a for a,b in zip(before,now));before=now
                state["cpu_pct"]=round(100*(kernel+user-idle)/(kernel+user),2) if kernel+user else None
                log.write(json.dumps(state,separators=(",",":"))+"\n")
                if (target/"finish").exists(): break
                deadline+=1
                time.sleep(max(0,deadline-time.monotonic()))
    finally:
        k.SetThreadExecutionState(0x80000000)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("run_directory",type=Path)
    monitor(parser.parse_args().run_directory)

