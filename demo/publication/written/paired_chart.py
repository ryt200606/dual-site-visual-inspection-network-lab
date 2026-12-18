"""Regenerate Figure 4 from all six arms of the supplementary monotonic campaign.

Run with Python 3 and Pillow. Defaults to Microsoft YaHei on Windows.
"""
import json
import os
from functools import lru_cache
from math import ceil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


HERE = Path(__file__).resolve().parent
RUN = HERE.parents[1] / "evidence/v3/paired/monotonic/campaign"


def load_all():
    raw = json.loads((RUN / "summary.json").read_bytes())
    orders = json.loads((RUN / "protocol.json").read_bytes())["orders"]
    pairs = {int(seed): {} for seed in orders}
    for row in raw:
        seed, mode = row["seed"], row["mode"]
        if mode in pairs[seed]:
            raise ValueError(f"Duplicate {seed}/{mode}")
        pairs[seed][mode] = row["queue"]
    if len(pairs) != 3 or any(set(pair) != {"split", "slo"} for pair in pairs.values()):
        raise ValueError("Need all three pairs for the figure")
    for seed, pair in pairs.items():
        if pair["split"]["input_hash"] != pair["slo"]["input_hash"]:
            raise ValueError(f"Input mismatch for {seed}")
    return pairs


def draw_figure(pairs):
    # Physical size at 576 dpi: 14.46 x 4.23 cm. The bars start at zero.
    scale = 8
    image = Image.new("RGB", (410 * scale, 120 * scale), "white")
    draw = ImageDraw.Draw(image)
    ink, teal, amber = "#152F45", "#00677D", "#AF450A"
    faint, rule = "#D4DFE4", "#718996"
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"

    @lru_cache(None)
    def font(size, bold):
        path = fonts / ("msyhbd.ttc" if bold else "msyh.ttc")
        name = os.environ.get("MVQ_BOLD" if bold else "MVQ_FONT", str(path))
        return ImageFont.truetype(name, round(size * scale))

    def label(x, y, s, color=ink, size=9.4, bold=False, anchor="mm"):
        draw.text((x * scale, y * scale), s, font=font(size, bold), fill=color, anchor=anchor)

    def hline(y, color, thickness=0.5):
        draw.line((scale, y * scale, 409 * scale, y * scale), fill=color, width=round(thickness * scale))

    columns = (("ack_p95_s", 97, 168, 202), ("branch_p95_s", 214, 289, 326))
    rows = [q for pair in pairs.values() for q in pair.values()]
    maxima = {k: ceil(max(q[k] for q in rows)) for k, *_ in columns}
    for x, text in ((16, "种子"), (60, "选路策略"), (149, "业务 ACK P95（秒）"),
                    (270, "分部首见 P95（秒）"), (371, "转入 B（秒）")):
        label(x, 8, text, size=9.5, bold=True)
    hline(17, ink, 0.85)
    for i, (seed, pair) in enumerate(sorted(pairs.items())):
        center = 34 + 34 * i
        label(16, center, str(seed), bold=True, size=10)
        for y, mode, name, color in ((center - 8, "split", "隧道探测", amber),
                                      (center + 8, "slo", "业务感知", teal)):
            q = pair[mode]
            label(60, y, name, color)
            for key, x0, x1, xr in columns:
                end = x0 + (x1 - x0) * q[key] / maxima[key]
                box = tuple(round(v * scale) for v in (x0, y - 3.0, end, y + 3.0))
                # Outline vs solid allows a grayscale copy to retain the pairing.
                draw.rectangle(box, outline=color, fill=color if mode == "slo" else "white", width=scale)
                label(xr, y, f"{q[key]:.3f}", size=9.7, anchor="rm")
            if q["to_b_s"] is None:
                label(371, y, "未切换", size=9.2)
            else:
                label(371, y, f"{q['to_b_s']:.3f}", size=9.7, bold=True, color=color)
        hline(center + 17, faint if i < 2 else rule, 0.6)
    image.save(HERE / "check-paired.png", dpi=(576, 576))


if __name__ == "__main__":
    draw_figure(load_all())
