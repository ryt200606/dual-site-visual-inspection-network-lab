"""Draw the registered recovery windows and the two-seed transport ablation from the raw trial summary."""
import argparse
import json
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager


def draw(run):
    summary = json.loads((run / "summary.json").read_bytes())
    source = {}
    for group in summary["groups"].values():
        for block in group["blocks"]:
            if not block["chosen"]:
                continue
            for stamp in (run / block["chosen"]).glob("*/trial.json"):
                data = json.loads(stamp.read_bytes())
                source[data["seed"],data["arm"]] = data["metrics"]
    seeds = sorted(seed for seed, arm in source if arm == "slo")
    if seeds != [201,202,203,204,205,301,302,303,304,305]:
        raise ValueError("A complete registered campaign is required")
    available = {item.name for item in font_manager.fontManager.ttflist}
    preferred = next((f for f in ["Microsoft YaHei","Noto Sans CJK SC","SimHei","Source Han Sans SC"] if f in available), None)
    if not preferred:
        raise RuntimeError("Install Microsoft YaHei or Noto Sans CJK SC to render the Chinese labels.")
    plt.rcParams.update({"font.sans-serif":[preferred], "axes.unicode_minus":False, "font.size":13,
                         "axes.spines.top":False, "axes.spines.right":False, "axes.edgecolor":"#a4b1ad"})
    fig,(p,q)=plt.subplots(1,2,figsize=(12.8,4.7),dpi=150,gridspec_kw={"width_ratios":[1.15,1]},layout="constrained")
    teal,orange,ink="#08756a","#b66130","#183e4a"
    p.set_title("备线恢复与主线回切后的新件首见",loc="left",size=16,color=ink,pad=13)
    positions=list(range(10))
    b=[source[s,"slo"]["branch_p95_s"] for s in seeds]
    a=[source[s,"slo"]["returned_branch_p95_s"] for s in seeds]
    p.scatter([n-0.12 for n in positions],b,color=teal,label="仅备线恢复",s=43,zorder=3)
    p.scatter([n+0.12 for n in positions],a,facecolor="white",edgecolor=orange,label="主线回切",s=43,linewidths=1.7,zorder=3)
    p.axhline(2,ls="--",color="#777777",lw=1)
    p.text(-.5,2.1,"备线阶段目标上限 2 秒",fontsize=10,color="#666666")
    p.axvline(4.5,color="#bac5c2",lw=1)
    p.set_xticks(positions,[str(n) for n in seeds],fontsize=10)
    p.set(xlabel="种子  ·  201–205 设计 / 301–305 留出",ylabel="分部首见 P95（秒）",ylim=(0,3.65),xlim=(-.6,9.5))
    p.annotate(f"{a[8]:.2f} 秒",(8.12,a[8]),xytext=(8.45,3.28),ha="center",color=orange,fontsize=11)
    p.legend(frameon=False,loc="upper left",fontsize=10,ncols=2)
    q.set_title("相同输入下，旧积压多久清空",loc="left",size=16,color=ink,pad=13)
    arms=["keep","micro","fifo","slo"]
    labels=["逐条长连","微批＋加权","微批＋FIFO","SLO＋微批"]
    for i,seed in enumerate((201,205)):
        data=[source[seed,k]["old_clear_s"] for k in arms]
        bars=q.bar([n+(i-.5)*.36 for n in range(4)],data,width=.34,color=[teal,"#79a9b6"][i],label=f"种子 {seed}")
        q.bar_label(bars,fmt="%.2f",padding=3,fontsize=9,color=ink)
    q.set_xticks(range(4),labels,fontsize=10)
    q.set(ylabel="进入备线窗口至最后一项旧件确认（秒）",ylim=(0,1.22*max(source[s,k]["old_clear_s"] for k in arms for s in (201,205))))
    q.legend(frameon=False,loc="upper right",fontsize=10)
    for axis in (p,q):
        axis.grid(axis="y",alpha=.22)
        axis.set_axisbelow(True)
    fig.savefig(run/"recovery.png",facecolor="white")
    plt.close(fig)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run",type=Path)
    draw(parser.parse_args().run)

