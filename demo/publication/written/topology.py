"""Rebuild the two 14.45 cm-wide print figures: python -B topology.py

Requires Python 3 and Pillow. Glyphs use YaHei or Noto Sans CJK. All equipment
icons and links are drawn here. The overview shows *production* connections.
P/Q in the array detail are symbolic port positions, not vendor port numbers.
"""
from functools import lru_cache
from math import hypot
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


OUT = Path(__file__).resolve().parent
INK, SUB, WIRE = "#172B3B", "#394F60", "#405766"
A, B = "#155988", "#00685F"
TINT_A, TINT_B = "#EDF5FC", "#ECF7F4"
RULE, PAPER = "#A9BBC6", "#FFFFFF"
W, SCALE, OUTPUT_SCALE = 1200, 5, 3


@lru_cache(maxsize=None)
def font(px, bold):
    for folder, names in (
        ("C:/Windows/Fonts", ("msyh.ttc", "msyhbd.ttc")),
        ("/usr/share/fonts/opentype/noto", ("NotoSansCJK-Regular.ttc", "NotoSansCJK-Bold.ttc")),
    ):
        path = Path(folder) / names[int(bold)]
        if path.exists():
            return ImageFont.truetype(str(path), round(px*SCALE), index=2 if "CJK" in path.name else 0)
    raise FileNotFoundError("Install Microsoft YaHei or Noto Sans CJK.")


def scaled(values):
    return tuple(round(v*SCALE) for v in values)


class Diagram:
    def __init__(self, h):
        self.h = h
        self.img = Image.new("RGB", scaled((W, h)), PAPER)
        self.d = ImageDraw.Draw(self.img)

    def save(self, file):
        size = W * OUTPUT_SCALE, self.h * OUTPUT_SCALE
        dpi = size[0] * 2.54 / 14.45
        self.img.resize(size, Image.Resampling.LANCZOS).save(OUT / file, dpi=(dpi, dpi))

    def text(self, x, y, txt, size=24, color=INK, bold=False, align="c", avail=None):
        f = font(size, bold)
        l, t, r, b = self.d.textbbox((0, 0), txt, font=f)
        if avail is not None and r-l > (avail+1)*SCALE:
            raise ValueError((txt, "width", (r-l)/SCALE, "available", avail))
        pos = round(x*SCALE - {"c": (l+r)/2, "l": l, "r": r}[align]), round(y*SCALE - (t+b)/2)
        if pos[0]+l < 0 or pos[0]+r > W*SCALE or pos[1]+t < 0 or pos[1]+b > self.h*SCALE:
            raise ValueError((txt, "label outside drawing area"))
        self.d.text(pos, txt, font=f, fill=color)

    def box(self, x0, y0, x1, y1, line=RULE, fill=PAPER, r=8, w=2):
        self.d.rounded_rectangle(scaled((x0, y0, x1, y1)), round(r*SCALE), fill=fill,
                                 outline=line, width=round(w*SCALE))

    def line(self, pts, color=WIRE, w=3.4, dashed=False):
        def draw(coords):
            self.d.line([scaled(p) for p in coords], fill=color, width=round(w*SCALE), joint="curve")
        if not dashed:
            draw(pts)
            return
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            n = hypot(x1-x0, y1-y0)
            # Always join the endpoints to their devices.
            units = max(1, round(n / 20))
            step = n / (units + .62)
            for i in range(units+1):
                draw([(x0+(x1-x0)*q*step/n, y0+(y1-y0)*q*step/n) for q in (i, i+.62)])

    def oval(self, x, y, rx, ry, c, bg=PAPER, w=3):
        self.d.ellipse(scaled((x-rx, y-ry, x+rx, y+ry)), fill=bg, outline=c, width=round(w*SCALE))

    def icon(self, kind, x, y, c=INK):
        """Shared device symbols drawn about a local origin in a 60 by 46 box."""
        def box(a, b, u, v, r=3, fill=PAPER, w=3):
            self.box(x+a, y+b, x+u, y+v, c, fill, r, w)
        def path(*p, w=3):
            self.line([(x+a, y+b) for a, b in p], c, w)
        if kind == "camera":
            path((7,-6),(25,-15),(25,11),(7,3))
            box(-26,-16,10,11)
            path((-18,-9),(-7,-9))
            path((-8,11),(-8,20))
            path((-21,20),(5,20))
        elif kind == "pc":
            box(-25,-19,25,10)
            path((-23,3),(22,3),w=2)
            path((0,10),(0,18))
            path((-15,18),(15,18))
        elif kind == "server":
            for yy in (-18,2):
                box(-25,yy,25,yy+16)
                for xx in (-17,-10):
                    self.oval(x+xx,y+yy+8,1.9,1.9,c,c,1)
                path((1,yy+8),(17,yy+8),w=2.2)
        elif kind == "switch":
            path((-29,-5),(-20,-15),(20,-15),(29,-5))
            box(-29,-6,29,15)
            for xx in (-22,-11,0,11):
                box(xx,-.5,xx+7,8,0,c,1)
        elif kind == "router":
            self.oval(x,y,27,21,c)
            for s in (-1,1):
                path((s*3,-3),(s*14,-11),w=2.5)
                path((s*6,-11),(s*14,-11),(s*14,-4),w=2.5)
                path((s*14,11),(s*3,3),w=2.5)
                path((s*3,11),(s*3,3),(s*11,3),w=2.5)
        elif kind == "disk":
            for yy in (12,0,-12):
                self.oval(x,y+yy,22,8,c)
            for xx in (-20.5,20.5):
                path((xx,-12),(xx,12))
        else:
            raise ValueError(kind)


def topology():
    p = Diagram(752)
    # Site and link names A/B are independent. All VLAN IDs are site-local.
    for x, role, asn, job, net in [(8, "B 厂分部", 65020, "质检", "10.20.0.0/16"),
                                  (618, "A 厂总部", 65010, "主管", "10.10.0.0/16")]:
        p.text(x, 25, role, 31, bold=True, align="l")
        p.text(x+151, 27, f"AS {asn}", 25, SUB, align="l")
        p.text(x+574, 26, net, 24, SUB, align="r")
        p.line([(x,53),(x+574,53)], RULE, 2)
        for cx, kind, title in ((61,"camera","相机 ×4"), (218,"server","边缘主机"), (450,"pc","岗位终端")):
            p.icon(kind, x+cx, 91)
            p.text(x+cx, 138, title, 26, bold=True)
        p.text(x+61, 177, "VLAN 10", 22)
        p.text(x+174, 177, "采集 10", 22)
        p.text(x+264, 177, "上传 20", 22)
        for cx, text in [(364, job+"30"), (450, "操作40"), (536, "运维99")]:
            p.text(x+cx, 177, text, 22, avail=80)
        for cx in (61,174,264,364,450,536):
            p.line([(x+cx,196),(x+cx,252)])
        for cx, text in [(61, "1G PoE"), (174, "10G"), (264, "1G"),
                         (364, "1G"), (450, "1G"), (536, "1G")]:
            p.text(x+cx+8, 222, text, 22, SUB, align="l")
        p.box(x,250,x+574,310, WIRE, "#F2F6F8")
        p.icon("switch", x+73,280)
        p.text(x+322,280, "接入交换机   C9200L-24P-4X", 26, bold=True)

    def run(x, label, second, pos="r", offset=9):
        p.line([(x,310),(x,403)])
        for y, text in ((341,label),(372,second)):
            p.text(x+(offset if pos=="l" else -offset), y, text, 22, SUB, align=pos)

    # In the B plant each VRRP peer connects both to VLAN 40 and to the
    # isolated transit VLAN. The border router has its own transit port.
    run(46,"40","×2","l")
    run(171,"254","×2")
    run(246,"254","1G","l")
    run(411,"802.1Q","1G")
    run(807,"802.1Q","1G","l")
    run(983,"50","10G","l")
    run(1120,"60","10G","l")
    for start, stop, label, glyph in ((8,210,"VRRP 双机","vrrp"),(230,428,"B 厂边界","router"),
                                      (772,909,"A 厂边界","router"),(922,1048,"归档主机","server"),
                                      (1062,1192,"独立备份","server")):
        x = (start+stop)/2
        p.box(start,401,stop,507,WIRE)
        if glyph == "vrrp":
            p.icon("router",x-34,433)
            p.icon("router",x+34,433)
        else:
            p.icon(glyph,x,433)
        p.text(x,478,label,25,bold=True,avail=stop-start-6)
    for y, color, title in ((425,A,"主线 A   200 Mb/s"),(485,B,"备线 B     50 Mb/s")):
        p.line([(428,y),(772,y)],color,4.5,color==B)
        p.box(473,y-22,727,y+22,PAPER)
        p.text(600,y,title,24,color,True,avail=254)
    p.text(600,455,"两家运营商，各建一条隧道",22,INK,False)

    p.text(9,542,"VLAN 40 接工位，254 接边界中转口",23,SUB,align="l")
    p.text(624,542,"WireGuard + eBGP / BFD",23,SUB,True)
    p.text(1127,542,"SSH / SFTP",22,SUB)
    # The SAN carries storage traffic only and has no connection to either ISP.
    # The archive's two adapter lines terminate on independent switches.
    p.line([(9,570),(908,570)],RULE,2)
    p.line([(1052,570),(1192,570)],RULE,2)
    p.box(10,595,342,740,WIRE)
    p.icon("disk",66,635)
    p.text(209,635,"双控存储阵列",27,bold=True)
    p.text(177,695,"同一 LUN，四条路径",24,SUB)
    for y, color, suffix in ((627,A,"A"),(708,B,"B")):
        src = 950 if color==A else 1020
        p.line([(src,507),(src,y),(800,y)],color,4.4,color==B)
        for offset in (-9,9):
            p.line([(410,y+offset),(342,y+offset)],color,3.8,color==B)
        p.text(870 if suffix=="A" else 911, y-23, f"网卡 {suffix}", 23,color,True)
        p.box(410,y-28,801,y+28,color,TINT_A if color==A else TINT_B)
        p.icon("switch",457,y,color)
        p.text(644,y,f"SAN-{suffix}   25 GbE 交换机",24,color,True,avail=284)
    p.text(1121,616,"iSCSI",25,bold=True)
    p.text(1121,661,"TCP 3260",22,SUB)
    p.text(1121,706,"MPIO",24,SUB)
    p.save("check-topology.png")


def san():
    p = Diagram(486)
    p.text(8,24,"生产布线",30,bold=True,align="l")
    p.text(166,25,"每平面 3 条 25 GbE DAC，两个平面互不连接",24,SUB,align="l")
    p.text(1190,25,"iSCSI / TCP 3260",24,INK,True,"r")
    p.line([(8,55),(1192,55)],RULE,2)
    p.box(8,80,249,365,WIRE)
    p.icon("server",51,118)
    p.text(158,118,"归档主机",26,bold=True)
    p.text(128,222,"DM Multipath",25,INK,True)
    p.text(128,257,"按 WWID 聚合",23,SUB)
    p.box(779,80,1192,365,WIRE)
    p.icon("disk",844,238)
    p.text(1009,238,"PowerStore 双控制器",25,bold=True,avail=312)
    for x, name in ((884, "控制器 A"),(1087,"控制器 B")):
        p.text(x,108,name,25,bold=True)
    for i, (color, y, pos, tag) in enumerate(((A,168,"P","A"),(B,307,"Q","B"))):
        fill = TINT_A if i==0 else TINT_B
        dashed = i==1
        p.box(24,y-23,232,y+23,color,fill)
        p.text(128,y,f"网卡 {tag}    .10",24,color,True)
        p.line([(232,y),(356,y)],color,4,dashed)
        p.box(356,y-52,687,y+52,color,fill)
        p.icon("switch",409,y-19,color)
        p.text(562,y-19,f"SAN-{tag} 交换机",25,color,True)
        p.text(521,y+25,f"10.10.{71+i}.0/24",25,color)
        # Each switch has independent cables to the matched P or Q ports on
        # the two array controllers. Parallel rows denote separate cables.
        for j, xx in enumerate((884,1087)):
            endy = y + (1 if i else -1)*(20 if j==0 else -20)
            p.line([(687,endy),(xx-83,endy)],color,3.8,dashed)
            p.box(xx-83,endy-18,xx+83,endy+18,color,fill)
            p.text(xx,endy,f"{pos} 口    .{21+j}",23,color,True)
    p.text(16,403,"P、Q 表示两组不同端口。同号端口接同一平面，两控制器呈现同一 LUN。",24,SUB,align="l")
    p.line([(8,430),(1192,430)],RULE,2)
    p.text(8,462,"缩比实测",28,bold=True,align="l")
    p.text(164,463,"两条虚拟路径接同一 LIO 目标，验证单路故障后同一卷可继续写入。",24,SUB,align="l")
    p.save("check-san.png")


if __name__ == "__main__":
    topology()
    san()
