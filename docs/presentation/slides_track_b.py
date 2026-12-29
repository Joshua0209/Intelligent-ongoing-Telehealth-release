#!/usr/bin/env python3
"""Draw the Track B pages (7 to 12) of the presentation (docs/presentation.md) as 1280 x 720 SVG, 1.5 pixels per unit.

    python3 docs/presentation/slides_track_b.py     write track-b/NN-name.svg next to this file

Same look as slides.py (Track A): white page, title top left, tinted panels with a darker header bar, blue chips for
the things the talk names. The distribution on page 8 is drawn from made-up numbers and says so on the page. Pages 10
and 11 show the 7-day version only: eval-001 of rhr_distribution_short, and the environment test (PROTOCOL_ENV.md,
eval-002). Page 12 embeds a crop of the Grafana screenshot in .private/ (ImageMagick `convert` is used for the crop), so
the SVG for that page carries that screenshot.
"""

from __future__ import annotations

import base64
import math
import re
import subprocess
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

import architecture as A

HERE = Path(__file__).resolve().parent
OUT = HERE / "track-b"
ROOT = HERE.parent.parent
DASHBOARD = ROOT / ".private" / "track-b-demo-screenshot.png"

W, H = 1280, 720
MIN_SIZE = 25  # units on pages 7 to 12; 37.5 px on the 1920 px slide
FOOT_SIZE = 20  # the references at the foot of page 7, the only smaller text
FONT = ("'Helvetica Neue',Helvetica,Arial,'Noto Sans CJK TC','Noto Sans CJK HK','PingFang TC','Noto Sans TC',"
        "'Microsoft JhengHei',sans-serif")
INK, SUB, NAVY, MUTED = "#111111", "#44566d", "#10253f", "#7b8594"
CHIP, CHIP_LINE = "#dbe8f8", "#2b5c9a"
TONES = {  # body, header bar, border, text
    "green": ("#e6f3e9", "#cbe5d1", "#5f9a70", "#17442a"),
    "orange": ("#fcefdc", "#f6dbb4", "#c4903f", "#5a3a08"),
    "gray": ("#f0f1f4", "#dfe2e8", "#4a525e", "#111111"),
    "purple": ("#ecebf8", "#dbd8f0", "#8880c0", "#2c2860"),
    "blue": ("#eaf1fb", "#dbe8f8", "#2b5c9a", "#10253f"),
}


class Page:
    def __init__(self, title: str):
        self.title = title
        self.parts: list[str] = []

    def add(self, s: str) -> None:
        self.parts.append(s)

    def text(self, x, y, lines, size=20, weight=400, fill=INK, anchor="start", gap=1.35, style="") -> None:
        if isinstance(lines, str):
            lines = [lines]
        for i, line in enumerate(lines):
            self.add(f'<text x="{x}" y="{y + i * size * gap:.1f}" font-size="{size}" font-weight="{weight}" '
                     f'fill="{fill}" text-anchor="{anchor}" {style}>{escape(line)}</text>')

    def rect(self, x, y, w, h, fill="none", stroke="none", sw=1.5, rx=4, dash="") -> None:
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" '
                 f'stroke-width="{sw}"{d}/>')

    def line(self, x1, y1, x2, y2, stroke=INK, sw=1.5, dash="", cap="butt") -> None:
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{stroke}" stroke-width="{sw}"{d} '
                 f'stroke-linecap="{cap}"/>')

    def foot(self, x, y, lines) -> None:
        self.text(x, y, lines, FOOT_SIZE, 400, SUB, gap=1.4, style='class="foot"')

    def panel(self, x, y, w, h, title, tone="gray", size=22, bar=40) -> None:
        body, head, line, ink = TONES[tone]
        self.rect(x, y, w, h, body)
        self.add(f'<path d="M{x},{y + bar} V{y + 4} Q{x},{y} {x + 4},{y} H{x + w - 4} Q{x + w},{y} {x + w},{y + 4} '
                 f'V{y + bar} Z" fill="{head}"/>')
        self.line(x, y + bar, x + w, y + bar, line, 0.8)
        self.rect(x, y, w, h, "none", line, 1.5)
        self.text(x + 18, y + bar / 2 + size * 0.36, title, size, 700, ink)

    def chip(self, x, y, w, h, title, sub="", size=22, sub_size=16) -> None:
        self.rect(x, y, w, h, CHIP, CHIP_LINE, 1.6, 3)
        if sub:
            self.text(x + w / 2, y + h / 2 - 2, title, size, 700, NAVY, "middle")
            self.text(x + w / 2, y + h / 2 + sub_size + 2, sub, sub_size, 400, SUB, "middle")
        else:
            self.text(x + w / 2, y + h / 2 + size * 0.35, title, size, 700, NAVY, "middle")

    def arrow(self, x1, y1, x2, y2, stroke=INK, sw=1.8, dash="") -> None:
        self.line(x1, y1, x2, y2, stroke, sw, dash)
        ang = math.atan2(y2 - y1, x2 - x1)
        a = 9
        p = [(x2, y2), (x2 - a * math.cos(ang - 0.4), y2 - a * math.sin(ang - 0.4)),
             (x2 - a * math.cos(ang + 0.4), y2 - a * math.sin(ang + 0.4))]
        self.add(f'<path d="M{p[0][0]:.1f},{p[0][1]:.1f} L{p[1][0]:.1f},{p[1][1]:.1f} L{p[2][0]:.1f},{p[2][1]:.1f} Z" '
                 f'fill="{stroke}"/>')

    def image(self, x, y, w, h, path: Path, rx=4, clip_id="") -> None:
        data = base64.b64encode(path.read_bytes()).decode()
        mime = "image/jpeg" if path.suffix == ".jpg" else "image/png"
        cid = clip_id or f"clip{len(self.parts)}"
        self.add(f'<clipPath id="{cid}"><rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}"/></clipPath>')
        self.add(f'<image x="{x}" y="{y}" width="{w}" height="{h}" preserveAspectRatio="xMidYMid slice" '
                 f'clip-path="url(#{cid})" href="data:{mime};base64,{data}"/>')
        self.rect(x, y, w, h, "none", INK, 1.2, rx)

    def svg(self, title_size=30) -> str:
        head = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W * 1.5:.0f}" height="{H * 1.5:.0f}" '
                f'viewBox="0 0 {W} {H}" font-family="{FONT}">\n<title>{escape(self.title)}</title>\n'
                f'<rect width="{W}" height="{H}" fill="#ffffff"/>\n')
        title = (f'<text x="32" y="54" font-size="{title_size}" font-weight="700" fill="{INK}">'
                 f'{escape(self.title)}</text>\n') if self.title else ""
        return head + title + "\n".join(self.parts) + "\n</svg>\n"


def convert_crop(src: Path, geometry: str, width: int) -> Path:
    out = Path(tempfile.mkdtemp()) / "crop.jpg"
    subprocess.run(["convert", str(src), "-crop", geometry, "+repage", "-resize", f"{width}x", "-quality", "86",
                    str(out)], check=True)
    return out


def tag(p: Page, right, y, w, s, dash="") -> None:
    p.rect(right - w, y, w, 40, "#fff", SUB, 1.2, 20, dash)
    p.text(right - w / 2, y + 29, s, MIN_SIZE, 400, SUB, "middle")


# ------------------------------------------------------------------------------------------------------ pages
def page_motivation() -> Page:
    p = Page("預測部份：動機與目標")
    top, bar, h = 80, 62, 236
    p.panel(32, top, 1216, h, "靜息心率 Resting Heart Rate（RHR）", "blue", 32, bar)
    p.line(640, top + bar + 28, 640, top + h - 28, CHIP_LINE, 0.9)
    for x, lines in ((56, ["身體處於安靜休息狀態時，", "每分鐘的心跳次數"]), (668, ["過去研究把 RHR 當做", "一種生理狀態指標"])):
        p.text(x, top + 138, lines, 34, 400, INK, gap=1.55)
    y, h = 340, 282
    p.panel(32, y, 1216, h, "期望成果", "orange", 32, bar)
    line, ink = TONES["orange"][2:]
    icons = A.Canvas(parts=p.parts)
    for i, (icon, name) in enumerate((("distribution", "預測"), ("factors", "因子解釋"), ("weather", "環境對狀態的影響"))):
        x, w = 32 + i * 1216 / 3, 1216 / 3
        if i:
            p.line(x, y + bar + 28, x, y + h - 28, line, 0.9)
        icons.icon(icon, x + w / 2 - 44, y + bar + 26, 88, 88, True)
        p.text(x + w / 2, y + bar + 172, name, 42, 700, ink, "middle")
    p.foot(32, 662, ["Quer et al. (2020), DOI: 10.1371/journal.pone.0227709　　"
                     "Chen et al. (2024), DOI: 10.1016/j.ecoenv.2024.117140",
                     "Chen et al. (2025), DOI: 10.2196/67721"])
    return p


def page_problem() -> Page:
    p = Page("問題定義：隔日靜息心率分布預測")
    bx, by, step, box = 38, 90, 94, 72
    labels = ["t−6", "t−5", "t−4", "t−3", "t−2", "t−1", "t"]
    n = len(labels)
    for i, lab in enumerate(labels):
        x = bx + i * step
        p.rect(x, by, step - 8, box, CHIP, CHIP_LINE, 1.6, 3)
        p.text(x + (step - 8) / 2, by + 47, lab, 31, 700, NAVY, "middle")
    end = bx + n * step - 8
    p.rect(bx - 6, by - 6, end - bx + 12, box + 12, "none", "#5f9a70", 1.6, 5, "6 4")
    p.arrow(end + 12, by + box / 2, end + 72, by + box / 2)
    p.rect(end + 78, by, 210, box, "#e6f3e9", "#5f9a70", 1.6, 3)
    p.text(end + 183, by + 47, "基準 b", 31, 700, "#17442a", "middle")
    p.rect(end + 304, by, 1248 - end - 304, box, "#fcefdc", "#c4903f", 1.6, 3)
    p.text((end + 304 + 1248) / 2, by + 47, "明天 t+1", 31, 700, "#5a3a08", "middle")
    p.text(32, 220, "個人基準 b：今天及前 6 天 RHR 的中位數", 30, 400, INK)
    p.text(730, 220, "預測目標", 30, 400, INK)
    p.add('<text x="874" y="220" font-size="45" font-weight="700" fill="#111111" font-style="italic" '
          'font-family="Georgia,\'Times New Roman\',serif">Δ<tspan dy="10" font-size="30">t+1</tspan><tspan dy="-10"> = RHR</tspan>'
          '<tspan dy="10" font-size="30">t+1</tspan><tspan dy="-10"> − b</tspan><tspan dy="10" font-size="30">t</tspan></text>')
    # histogram
    gx, gy, gw, gh = 60, 322, 1160, 244
    p.rect(32, 254, 1216, 446, "#fff", "#c9ced6", 1, 4)
    probs = []
    for k in range(-10, 10):
        z = (k - 2.2 + 0.5) / 2.7
        probs.append(math.exp(-0.5 * z * z) * (1 + 0.22 * z))
    total = sum(probs)
    probs = [v / total for v in probs]
    ymax = 0.16
    p.line(gx, gy + gh, gx + gw, gy + gh, "#c9ced6", 1.2)
    bw = gw / 20
    cum = 0.0
    lo, hi = None, None
    for i, v in enumerate(probs):
        cum += v
        if lo is None and cum >= 0.10:
            lo = i
        if hi is None and cum >= 0.90:
            hi = i
    for i, v in enumerate(probs):
        inside = lo <= i <= hi
        x = gx + i * bw
        hh = v / ymax * gh
        p.rect(x + 2, gy + gh - hh, bw - 4, hh, "#6e9be0" if inside else "#c3d4ee", "none", 0, 1)
    ex = sum((i - 10 + 0.5) * v for i, v in enumerate(probs))
    x_zero = gx + 10.5 * bw
    x_ex = gx + (ex + 10) * bw
    p.line(x_zero, gy - 6, x_zero, gy + gh, INK, 1.6, "6 4")
    p.text(x_zero - 10, gy + 16, "和基準相同", 28, 400, INK, "end")
    p.line(x_ex, gy - 6, x_ex, gy + gh, "#c4620a", 2.4)
    p.text(x_ex, gy - 18, "期望值", 28, 700, "#c4620a", "middle")
    ya = gy + gh + 68
    p.line(gx + lo * bw, ya, gx + (hi + 1) * bw, ya, "#2b5c9a", 3)
    p.line(gx + lo * bw, ya - 6, gx + lo * bw, ya + 6, "#2b5c9a", 3)
    p.line(gx + (hi + 1) * bw, ya - 6, gx + (hi + 1) * bw, ya + 6, "#2b5c9a", 3)
    p.text(gx + (lo + hi + 1) / 2 * bw, ya + 42, "80% 預測區間", 30, 700, "#2b5c9a", "middle")
    for k in (-10, -5, 0, 5, 9):
        p.text(gx + (k + 10.5) * bw, gy + gh + 38, f"{k:+d}".replace("-", "−") if k else "0", 28, 400, SUB, "middle")
    p.text(gx, ya + 42, "偏離基準（bpm）", 28, 400, SUB)
    p.text(gx, gy - 18, "機率", 28, 400, SUB)
    tag(p, 1232, 268, 116, "示意圖", "4 3")
    return p


def page_method() -> Page:
    p = Page("方法：特徵設計與預測模型")
    wearable = [(["今天的 RHR"], ["相對 7 日基準的偏離"]),
                (["前幾天的 RHR"], ["前 6 天各自的偏離、7 天平均的偏離"]),
                (["RHR 起伏"], ["近期的波動幅度"]),
                (["睡眠、步數、壓力"], ["今天與近 3 天，相對個人平常水準"]),
                (["星期"], ["預測的是星期幾"])]
    station = [(["空氣品質"], ["PM2.5、PM10、NO₂、", "CO、O₃、SO₂"]),
               (["氣象"], ["溫度、體感溫度、", "濕度、風速、雨量"]),
               (["溫度事件"], ["降溫幅度、日溫差、", "連續高溫或低溫天數"])]
    top, bar, height = 76, 46, 276
    for x, w, name_w, title, tone, rows in ((32, 730, 232, "手錶紀錄：21 個，部署模型使用", "green", wearable),
                                            (778, 470, 136, "附近測站：只用於比較", "orange", station)):
        p.panel(x, top, w, height, title, tone, 27, bar)
        line, ink = TONES[tone][2:]
        rh = (height - bar) / len(rows)
        for i, (name, desc) in enumerate(rows):
            y = top + bar + i * rh
            if i:
                p.line(x, y, x + w, y, line, 0.7)
            for tx, lines, weight, fill in ((x + 18, name, 700, ink), (x + 18 + name_w, desc, 400, INK)):
                p.text(tx, y + rh / 2 + 9 - (len(lines) - 1) * 16, lines, MIN_SIZE, weight, fill, gap=1.28)

    def node(x, y, w, h, name, sub, tone, dash="") -> None:
        body, _, edge, ink = TONES[tone]
        p.rect(x, y, w, h, body, edge, 1.8, 4, dash)
        p.text(x + w / 2, y + h / 2 - 6, name, 27, 700, ink, "middle")
        p.text(x + w / 2, y + h / 2 + 28, sub, MIN_SIZE, 400, SUB, "middle")

    # pipeline: the deployed path is solid, the environment only enters the comparison
    upper, lower, h = 380, 492, 92
    node(32, upper, 346, h, "Wearable Features", "手錶紀錄", "green")
    node(32, lower, 346, h, "Environmental Features", "附近測站", "orange", "7 5")
    node(584, upper, 246, lower + h - upper, "LightGBM", "輸出機率分布", "blue")
    node(916, upper, 332, h, "RHR Distribution", "隔日 RHR 分布", "blue")
    node(916, lower, 332, h, "Shapley Attribution", "特徵歸因", "blue")
    p.arrow(384, upper + h / 2, 578, upper + h / 2, INK, 2.2)
    p.arrow(384, lower + h / 2, 578, lower + h / 2, TONES["orange"][2], 2.2, "8 6")
    p.text(481, lower + h / 2 - 14, "只用於比較實驗", MIN_SIZE, 700, TONES["orange"][3], "middle")
    p.arrow(836, upper + h / 2, 910, upper + h / 2, INK, 2.2)
    p.arrow(836, lower + h / 2, 910, lower + h / 2, INK, 2.2)
    p.rect(32, 606, 1216, 92, "#f4f7fb", "#c9ced6", 1, 3)
    p.text(52, 643, "資料：87 位台北高齡者，2020–2024 年", 27, 700, INK)
    p.text(52, 681, "依時間切分：訓練至 2022 年底，驗證 2023 上半年，測試 2023-07 至 2024-09", MIN_SIZE, 400, SUB)
    return p


def table_head(p: Page, y, h, cols) -> None:
    """`cols` are (x, name, anchor)."""
    p.rect(32, y, 1216, h, CHIP, CHIP_LINE, 1.6, 3)
    for x, name, anchor in cols:
        p.text(x, y + h / 2 + 10, name, 28, 700, NAVY, anchor)


def page_results_forecast() -> Page:
    p = Page("結果一：個人生理預測表現")
    table_head(p, 76, 50, [(52, "方法", "start"), (262, "預測分布", "start"), (948, "RPS ↓", "middle"),
                           (1138, "MAE（bpm）↓", "middle")])
    rows = [("個人歷史分布", "個人近 180 天的偏離分布", "0.1367", "2.19"),
            ("單變量回歸", "今天偏離的線性回歸", "0.1329", "2.11"),
            ("LightGBM", "近 7 天完整手錶特徵", "0.1245", "2.02")]
    rh = 76
    for i, (name, how, rps, mae) in enumerate(rows):
        y, ours = 134 + i * (rh + 5), i == len(rows) - 1
        p.rect(32, y, 1216, rh, CHIP if ours else "#fff" if i % 2 else "#f4f7fb", CHIP_LINE if ours else "#c9ced6",
               1.6 if ours else 1, 3)
        p.text(52, y + 48, name, 30, 700, NAVY if ours else INK)
        p.text(262, y + 47, how, 27, 400, INK if ours else SUB)
        for x, value in ((948, rps), (1138, mae)):
            p.text(x, y + 52, value, 42, 700 if ours else 400, NAVY if ours else INK, "middle")
    top, h, bar = 394, 222, 50
    ink = TONES["orange"][3]
    for x, title, number, sub in ((32, "最終模型比單日回歸好多少（RPS 降幅）", "6.3%", "0.1329 → 0.1245"),
                                  (648, "多少人用最終模型預測得更準", "19/20", "20 人中有 19 人，和單日回歸相比")):
        p.panel(x, top, 600, h, title, "orange", 28, bar)
        p.text(x + 300, top + 162, number, 118, 700, ink, "middle")
        p.text(x + 300, top + 206, sub, 26, 400, SUB, "middle")
    p.text(32, 656, ["測試集：20 位台北高齡者，5,802 個人日",
                     "RPS：預測分布的誤差，越低越好　　MAE：預測中位數的平均絕對誤差"], 26, 400, SUB, gap=1.4)
    return p


def page_results_environment() -> Page:
    p = Page("結果二：環境資訊的額外預測價值")
    xs = (514, 712, 910, 1130)
    table_head(p, 76, 54, [(52, "測試指標", "start"), *zip(xs, ("手錶紀錄", "＋環境資訊", "Δ", "校正後 p"), ["middle"] * 4)])
    rows = [("RPS ↓", "0.1245", "0.1243", "−0.18%", "0.280", False),
            ("MAE（bpm）↓", "2.016", "2.012", "−0.21%", "—", False),
            ("AUROC（≥5 bpm）↑", "0.795", "0.804", "+0.84 pp", "0.003", True)]
    rh = 82
    for i, (name, *values, significant) in enumerate(rows):
        y = 138 + i * (rh + 5)
        p.rect(32, y, 1216, rh, TONES["orange"][0] if significant else "#fff" if i % 2 else "#f4f7fb",
               TONES["orange"][2] if significant else "#c9ced6", 1.4 if significant else 1, 3)
        p.text(52, y + 52, name, 32, 700 if significant else 400, INK)
        for j, (x, value) in enumerate(zip(xs, values)):
            strong = significant and j >= 1
            p.text(x, y + 55, value, 42, 700 if strong else 400, TONES["orange"][3] if strong else INK, "middle")
    p.text(32, 442, ["AUROC：辨識隔日新偏高事件。只計今天偏離未達門檻的日子，",
                     "事件為隔日 RHR 高於個人基準至少 5 bpm。"], 27, 400, SUB, gap=1.4)
    p.panel(32, 502, 1216, 154, "加入測站環境資料", "orange", 28, 46)
    p.text(52, 591, ["整體分布預測誤差未顯著改善；", "對隔日新偏高事件的辨識能力有小幅且統計顯著的提升。"], 30, 700, INK, gap=1.4)
    p.text(32, 690, "探索性分析。測試集 20 人、5,802 個人日；p 值經 Holm 校正（3 個檢定），MAE 未做檢定。", 26, 400, SUB)
    return p


def page_demo() -> Page:
    p = Page("系統展示：預報與特徵歸因（Grafana）")
    tag(p, 1248, 20, 140, "實測資料")
    crop = convert_crop(DASHBOARD, "1434x690+0+92", 1700)
    p.image(32, 72, 1216, 585, crop, 4, "demo")
    # the text inside the screenshot is small, so the numbers the talk names are repeated here
    p.text(32, 696, "12/24 的預測：48.6 bpm，80% 區間 44–53", 27, 700, INK)
    p.text(796, 696, "推高最多：今天的 RHR，+1.2 bpm", 27, 700, INK)
    return p


PAGES = [("07-motivation", page_motivation), ("08-problem", page_problem), ("09-method", page_method),
         ("10-results-forecast", page_results_forecast), ("11-results-environment", page_results_environment),
         ("12-demo", page_demo)]


def main() -> None:
    OUT.mkdir(exist_ok=True)
    built = {name: build().svg() for name, build in PAGES}
    for name, svg in built.items():
        body = re.sub(r'<text [^>]*class="foot".*?</text>', "", svg)
        smallest = min(float(size) for size in re.findall(r'font-size="([\d.]+)"', body))
        if smallest < MIN_SIZE:
            raise SystemExit(f"{name}: text of {smallest} units, the smallest allowed is {MIN_SIZE}")
    for name, svg in built.items():
        (OUT / f"{name}.svg").write_text(svg, encoding="utf-8")
        print("wrote", OUT / f"{name}.svg")


if __name__ == "__main__":
    main()
