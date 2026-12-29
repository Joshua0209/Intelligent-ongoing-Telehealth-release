#!/usr/bin/env python3
"""Draw the pages both tracks share (1, 2, 5, 6, 13 to 15) and the capacity backup page of docs/presentation.md as SVG.

    python3 docs/presentation/slides_shared.py     write shared/NN-name.svg next to this file

Same look as pages 3, 4 and 7 to 12: the page, panels and colours come from slides_track_b.py, the icons from architecture.py.
Green is Track A (the room, now), orange is Track B (tomorrow), purple is the website, as on the other pages.

These pages are read from the back of a classroom, so no text is smaller than MIN_SIZE. Every text that sits in a box
states the width it has; when one does not fit, the script lists the problems and writes nothing.

Page 5 shows a real screenshot of the 自由比較 dashboard with the participant's code covered. Its own text is small on a
slide, so the names of the curves are repeated below it.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import architecture as A
from slides_track_b import CHIP, CHIP_LINE, INK, MUTED, NAVY, SUB, TONES, H, Page, W

HERE = Path(__file__).resolve().parent
OUT = HERE / "shared"
PHOTO = HERE / "assets" / "rpi-demo-slide.jpg"
PHOTO_TAG = "2026-12-15 實測"
SHOT = HERE / "assets" / "compare-2026-12-22.png"  # 1521 x 820 px
SHOT_TAG = "2026-12-22 實測"

MIN_SIZE = 20  # units; 30 px on the 1920 px slide
MONO = "Menlo,Consolas,'Courier New',monospace"  # keeps l, 1 and I apart in the address and the password
LINE_GREY, ROW_TINT, SHOT_GROUND = "#c9ced6", "#f4f7fb", "#181b1f"

# The photo is 4:3. Callouts and crops are given on a copy 1568 units wide.
PHOTO_W, PHOTO_H = 1568, 1176


class Slide(Page):
    def __init__(self, title: str):
        super().__init__(title)
        self.canvas = A.Canvas(parts=self.parts)
        self.problems: list[str] = []

    def text(self, x, y, lines, size=20, weight=400, fill=INK, anchor="start", gap=1.35, style="", fit=None) -> None:
        """`fit` is the width the text has. Without it the text only has to stay on the page."""
        for line in [lines] if isinstance(lines, str) else lines:
            width = A.text_width(line, size)
            left = x - {"start": 0, "middle": width / 2, "end": width}[anchor]
            if size < MIN_SIZE:
                self.problems.append(f"{line!r} is {size} units, the smallest allowed is {MIN_SIZE}")
            if width > (fit or W) or left < 0 or left + width > W:
                self.problems.append(f"{line!r} needs {width:.0f} units at x={x}, it has {fit or W}")
        super().text(x, y, lines, size, weight, fill, anchor, gap, style)

    def block(self, x, cy, lines, size=20, weight=400, fill=INK, anchor="start", gap=1.35, fit=None) -> None:
        """Lines of text centred on the height `cy`."""
        self.text(x, cy - (len(lines) - 1) * size * gap / 2 + size * 0.35, lines, size, weight, fill, anchor, gap, fit=fit)

    def icon(self, name: str, x, y, size) -> None:
        self.canvas.icon(name, x, y, size, size, True)

    def photo(self, x, y, w, h, left, top) -> float:
        """Fill the box with the photo from (left, top) down to its bottom edge; returns units per photo unit."""
        k = h / (PHOTO_H - top)
        if left + w / k > PHOTO_W:
            self.problems.append("the photo is too narrow for its box")
        data = base64.b64encode(PHOTO.read_bytes()).decode()
        self.add(f'<clipPath id="photo"><rect x="{x}" y="{y}" width="{w}" height="{h}"/></clipPath>')
        self.add(f'<image x="{x - left * k:.2f}" y="{y - top * k:.2f}" width="{PHOTO_W * k:.2f}" height="{PHOTO_H * k:.2f}" '
                 f'clip-path="url(#photo)" href="data:image/jpeg;base64,{data}"/>')
        return k

    def tag(self, right, y, label) -> None:
        w = A.text_width(label, MIN_SIZE) + 28
        self.rect(right - w, y, w, 34, "#ffffff", MUTED, 1, 17)
        self.text(right - w / 2, y + 24, label, MIN_SIZE, 400, INK, "middle")

    def callout(self, px, py, cx, cy, label) -> None:
        """A name in a white box at (cx, cy) and a line from it to the point (px, py)."""
        w = A.text_width(label, MIN_SIZE) + 22
        self.line(px, py, cx, cy, "#ffffff", 5)
        self.line(px, py, cx, cy, CHIP_LINE, 2)
        self.add(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="6" fill="{CHIP_LINE}" stroke="#ffffff" stroke-width="2"/>')
        self.rect(cx - w / 2, cy - 17, w, 34, "#ffffff", CHIP_LINE, 1.6, 3)
        self.text(cx, cy + 7, label, MIN_SIZE, 700, NAVY, "middle")

    def keyword(self, x, y, title, sub, fit) -> None:
        """The keyword of page 4: a blue bar, the word, and what it means."""
        self.rect(x, y, 5, 40 + 29 * len(sub), A.ACCENT, rx=2)
        self.text(x + 20, y + 25, title, 26, 700, A.ACCENT_TEXT, fit=fit)
        self.text(x + 20, y + 58, sub, 21, 400, SUB, gap=1.38, fit=fit)


# ------------------------------------------------------------------------------------------------------ pages
def page_cover() -> Slide:
    s = Slide("")
    s.photo(580, 0, 700, H, 304, 30)
    s.tag(1256, 662, PHOTO_TAG)
    s.text(48, 84, "IoT 導論期末專題　2026/12/24", 22, 400, SUB, fit=500)
    s.text(46, 216, "個人環境健康 IoT", 62, 700, INK, fit=520)
    s.text(48, 262, "Intelligent ongoing Telehealth", 27, 400, SUB, fit=500)
    for y, tone, icon, track, what in ((318, "green", "sensors", "Track A", "個人微環境量測"),
                                       (396, "orange", "heartbeat", "Track B", "個人生理預報")):
        body, _, line, ink = TONES[tone]
        s.rect(48, y, 484, 64, body, line, 1.5)
        s.icon(icon, 66, y + 14, 36)
        s.text(120, y + 41, track, 25, 700, ink, fit=110)
        s.text(236, y + 41, what, 25, 400, ink, fit=280)
    s.line(48, 556, 532, 556, LINE_GREY, 1.2)
    for y, name, number in ((604, "劉仲楷", "R14922195"), (646, "傅學惟", "R14942090")):
        s.text(48, y, name, 27, 700, INK, fit=100)
        s.text(160, y, number, 24, 400, SUB, fit=200)
    return s


def page_nabcdrv() -> Slide:
    """Keywords only; the talk says the rest. Rows N, A and C are read aloud, so they are lit, as on page 4.

    C names the closest alternatives and what they do better, then a difference that holds against all of them. D answers
    the course's question, how we know it can be built: what runs already, and what it is made of."""
    s = Slide("NABCDRV：量現在的環境，預測明天的靜息心率")
    letter_w, left, gap, top, head = 124, 170, 14, 76, 44
    col = (W - 32 - left - gap) / 2

    def letter(y, h, key, name, spoken) -> None:
        s.rect(32, y, letter_w, h, CHIP if spoken else "#ffffff", CHIP_LINE if spoken else LINE_GREY, 1.6 if spoken else 1.1, 3)
        s.text(63, y + h / 2 + 12, key, 34, 700, NAVY if spoken else SUB, "middle")
        s.text(90, y + h / 2 + 9, name, 24, 700 if spoken else 400, NAVY if spoken else SUB, fit=60)

    one, two = 66, 98  # row heights
    rows = [("N", "需求", True, one, ["測站在 1.6 公里外，身邊沒量到"], ["僅看紀錄沒有未來生理狀態 insight"]),
            ("A", "解法", True, one, ["UNO＋Pi＋手錶，同一條時間軸"], ["個人化 RHR 分布預測與特徵歸因"]),
            ("B", "效益", False, one, ["環境和身體一頁看完"], ["提前一天留意"]),
            ("C", "競爭", True, two, ["空品計、HeatSuite 較準，但要自己對齊或換錶", "我們接研究已在用的 Garmin，自動疊圖"],
             ["替代做法：只用今天的心率推估明天", "相較單變量回歸，分布預測誤差降低 6.3%"]),
            ("D", "設計", False, two, ["UNO → Pi → AWS → Grafana", "兩組實機已連續運作一週"],
             ["LightGBM，87 位台北高齡者的紀錄", "模型已上線，測試平均誤差約 2 bpm"])]
    xs = (left, left + col + gap)
    body = sum(h for _, _, _, h, *_ in rows)
    for x, tone, icon, name in ((xs[0], "green", "sensors", "Track A　現在的身邊環境"),
                                (xs[1], "orange", "heartbeat", "Track B　明天的靜息心率")):
        s.panel(x, top, col, head + body, "", tone, bar=head)
        s.icon(icon, x + 18, top + 8, 28)
        s.text(x + 58, top + 31, name, 24, 700, TONES[tone][3], fit=col - 74)
    y = top + head
    for i, (key, name, spoken, h, *cells) in enumerate(rows):
        letter(y + 3, h - 6, key, name, spoken)
        for x, tone, lines in zip(xs, ("green", "orange"), cells):
            if i:
                s.line(x, y, x + col, y, TONES[tone][2], 0.7)
            if len(lines) == 1:
                s.text(x + 20, y + h / 2 + 10, lines[0], 28, 700 if spoken else 400, INK if spoken else SUB, fit=col - 32)
            else:
                s.text(x + 20, y + 38, lines[0], 23, 400, SUB, fit=col - 32)
                s.text(x + 20, y + 76, lines[1], 26, 700 if spoken else 400, INK if spoken else SUB, fit=col - 32)
        y += h
    # both tracks share these two
    for key, name, h, lines in (("R", "資源", 96, ["器材借自課程，手錶 Vivosmart 5 向合作業師借用",
                                                   "另買麥克風、MQ-7 各 2 個，約 NT$300；AWS 抵免後 US$0"]),
                                ("V", "估值", 62, ["Labfront 程式取資料 US$4,000 起，我們自建接收"])):
        y += 10
        letter(y, h, key, name, False)
        s.rect(left, y, W - 32 - left, h, "#ffffff", LINE_GREY, 1.1, 3)
        s.block(left + 20, y + h / 2, lines, 26, 400, SUB, gap=1.45, fit=W - 32 - left - 32)
        y += h
    return s


def page_built() -> Slide:
    s = Slide("做出來的東西")
    top, bar, h, foot = 78, 46, 480, 62
    green, purple = TONES["green"][3], TONES["purple"][3]
    s.panel(32, top, 560, bar + h + foot, "", "green", bar=bar)
    s.icon("raspberry-pi", 48, top + 8, 30)
    s.text(90, top + 31, "兩組 UNO＋Pi，實物在台前", 23, 700, green, fit=480)
    left, image_top = 180, 30
    k = s.photo(32, top + bar, 560, h, left, image_top)

    def at(px, py):
        return 32 + (px - left) * k, top + bar + (py - image_top) * k

    # the five sensors on the left device, the boards on the right one
    s.callout(*at(548, 538), 112, 226, "溫濕度")
    s.callout(*at(352, 650), 84, 292, "光線")
    s.callout(*at(622, 612), 330, 262, "PM2.5")
    s.callout(*at(500, 745), 126, 500, "MQ-7")
    s.callout(*at(640, 684), 246, 506, "麥克風")
    s.callout(*at(1010, 700), 330, 566, "Raspberry Pi")
    s.callout(*at(1062, 778), 498, 566, "Arduino UNO")
    s.callout(*at(1210, 748), 536, 500, "麵包板")
    s.tag(580, top + bar + 12, PHOTO_TAG)
    s.text(50, top + bar + h + 39, "各接五個感測器，已連續運作一週", 23, 400, green, fit=524)

    x, w = 608, 640
    s.panel(x, top, w, bar + h + foot, "", "purple", bar=bar)
    s.icon("grafana", x + 16, top + 8, 30)
    s.text(x + 58, top + 31, "網站的「自由比較」", 23, 700, purple, fit=240)
    s.tag(x + w - 12, top + 6, SHOT_TAG)
    shot_h = w * 820 / 1521
    s.rect(x + 0.75, top + bar, w - 1.5, h, SHOT_GROUND, rx=0)
    data = base64.b64encode(SHOT.read_bytes()).decode()
    s.add(f'<image x="{x + 0.75}" y="{top + bar}" width="{w - 1.5}" height="{shot_h:.1f}" href="data:image/png;base64,{data}"/>')
    y = top + bar + (shot_h + h) / 2
    for lx, ly, color, name in ((x + 40, y - 27, "#f2cc0c", "心率"), (x + 40, y + 27, "#73bf69", "呼吸"),
                                (x + 196, y - 27, "#5794f2", "溫度"), (x + 196, y + 27, "#ff9830", "環境聲音")):
        s.line(lx, ly, lx + 32, ly, color, 7, cap="round")
        s.text(lx + 46, ly + 9, name, 25, 700, "#ffffff", fit=104)
    for lx, ly, color, name in ((x + 400, y - 27, "#b877d9", "睡眠"), (x + 400, y + 27, "#73bf69", "Move IQ 活動")):
        s.add(f'<rect x="{lx}" y="{ly - 13}" width="34" height="26" fill="{color}" fill-opacity="0.25"/>')
        for side in (lx, lx + 34):
            s.line(side, ly - 13, side, ly + 13, color, 2.4, "5 3")
        s.text(lx + 48, ly + 9, name, 25, 700, "#ffffff", fit=180)
    s.text(x + 18, top + bar + h + 39, "一整天的環境和生理，在同一條時間軸", 23, 400, purple, fit=w - 36)
    return s


def page_station_gap() -> Slide:
    """Two numbers. The values come from track-b/sensor_station_agreement/reports/REPORT.md: the bias of each
    device against the main reference station, and the median hourly range across the five stations."""
    s = Slide("身邊量到的，和測站差很多")
    top, bar, w, h = 84, 56, 600, 500
    ink, edge = TONES["green"][3], TONES["green"][2]
    # `split` is where the number ends and its unit starts, set by eye so that the pair looks centred
    for x, split, name, number, unit, devices, stations in (
            (32, 376, "溫度", "+5", "°C", "uno-01 +5.5　uno-002 +4.9", "五個測站彼此只差約 0.9 °C"),
            (648, 398, "相對濕度", "−36", "%RH", "uno-01 −35.8　uno-002 −35.6", "五個測站彼此只差約 10 %RH")):
        s.panel(x, top, w, h, name, "green", 28, bar)
        s.text(x + split, top + 264, number, 200, 700, ink, "end", fit=split - 20)
        s.text(x + split + 14, top + 264, unit, 52, 700, ink, fit=w - split - 34)
        s.text(x + w / 2, top + 350, devices, 26, 400, SUB, "middle", fit=w - 40)
        s.line(x + 40, top + 392, x + w - 40, top + 392, edge, 1)
        s.text(x + w / 2, top + 454, stations, 32, 700, INK, "middle", fit=w - 40)
    s.text(32, 634, ["兩台 UNO 減氣象署測站，2026-12-14 至 12-20 逐時差的平均。",
                     "感測器未校正、沒有同地參考儀器：這是讀值的差異，不是準確度。"], 22, 400, SUB, gap=1.5, fit=1216)
    return s


def page_access() -> Slide:
    s = Slide("線上展示")
    top, row, gap = 92, 158, 12
    for i, (icon, name, value) in enumerate((("link", "網址", "is.gd/iotfinal2026"), ("account", "帳號", "iotfinal2026"),
                                             ("key", "密碼", "iotfinal2026"))):
        y = top + i * (row + gap)
        s.rect(32, y, 776, row, "#ffffff" if i else CHIP, LINE_GREY if i else CHIP_LINE, 1.1 if i else 1.6, 4)
        s.icon(icon, 58, y + 26, 34)
        s.text(104, y + 52, name, 25, 400, SUB)
        s.add(f'<g font-family="{MONO}">')
        s.text(58, y + 120, value, 58, 700, NAVY, fit=724)
        s.add("</g>")
    height = 3 * row + 2 * gap
    s.panel(836, top, 412, height, "用手機掃描", "purple", 24, 50)
    size = 324
    x, y = 836 + (412 - size) / 2, top + 50 + (height - 50 - size) / 2
    s.rect(x - 24, y - 24, size + 48, size + 48, "#ffffff", TONES["purple"][2], 1.2, 4)
    s.icon("qr", x, y, size)
    s.text(32, 648, "網站開放到評分結束", 25, 400, SUB)
    return s


def page_before_after() -> Slide:
    s = Slide("使用前後比較：取得與檢視資料的流程")
    top, head, row = 80, 50, 138
    before, after = (236, 446), (724, 524)
    s.panel(before[0], top, before[1], head + 4 * row, "以前", "gray", 26, head)
    s.panel(after[0], top, after[1], head + 4 * row, "現在", "blue", 26, head)
    rows = [
        ("sensors", "環境資料", "住家附近的測站", "約 1.6 至 1.7 公里外，不含室內", "本人所在位置的 UNO＋Pi", "含室內"),
        ("watch", "手錶資料", "登入 Labfront 手動下載", "以程式取得，起價 US$4,000", "Garmin 自動推送，每小時入庫",
         "睡眠紀錄起床後 0.8 小時進雲端（15 晚中位數）"),
        ("link", "放在一起看", "下載後自己對齊時間", "", "在 Grafana 直接疊圖", "同一個資料庫，不必下載"),
        ("heartbeat", "隔天的預報", "沒有隔日預報", "也看不到影響預報的因素", "每天預測隔日 RHR 分布",
         "預期值、80% 預測區間、各組特徵貢獻"),
    ]
    for i, (icon, name, old, old_sub, new, new_sub) in enumerate(rows):
        y = top + head + i * row
        cy = y + row / 2
        s.icon(icon, 34, cy - 19, 38)
        s.text(84, cy + 8, name, 24, 700, NAVY, fit=144)
        if i:
            s.line(32, y, before[0] - 14, y, LINE_GREY, 1)
            s.line(before[0], y, sum(before), y, LINE_GREY, 1)
            s.line(after[0], y, sum(after), y, "#a9c2e2", 1)
        for (x, w), title, sub, ink, size in ((before, old, old_sub, SUB, 28), (after, new, new_sub, NAVY, 30)):
            s.text(x + 20, cy + (-7 if sub else 10), title, size, 700, ink, fit=w - 36)
            if sub:
                s.text(x + 20, cy + 32, sub, 22, 400, SUB, fit=w - 36)
        s.arrow(sum(before) + 6, cy, after[0] - 6, cy)
    return s


def page_thanks() -> Slide:
    """Stays up during the questions, so it repeats the way into the website."""
    s = Slide("")
    s.text(76, 290, "Thank you", 112, 700, INK, fit=640)
    s.text(82, 362, "歡迎提問", 40, 400, SUB, fit=400)
    s.line(82, 430, 640, 430, LINE_GREY, 1.2)
    for y, name, number in ((486, "劉仲楷", "R14922195"), (530, "傅學惟", "R14942090")):
        s.text(82, y, name, 27, 700, INK, fit=100)
        s.text(194, y, number, 24, 400, SUB, fit=200)
    x, y, w, h, bar, size = 800, 100, 404, 520, 50, 300
    s.panel(x, y, w, h, "線上展示", "purple", 24, bar)
    left, top = x + (w - size) / 2, y + bar + 42
    s.rect(left - 20, top - 20, size + 40, size + 40, "#ffffff", TONES["purple"][2], 1.2, 4)
    s.icon("qr", left, top, size)
    s.add(f'<g font-family="{MONO}">')
    s.text(x + w / 2, top + size + 62, "is.gd/iotfinal2026", 28, 700, NAVY, "middle", fit=w - 32)
    s.add("</g>")
    s.text(x + w / 2, top + size + 100, "帳號、密碼都是 iotfinal2026", 22, 400, SUB, "middle", fit=w - 32)
    return s


def page_capacity() -> Slide:
    s = Slide("備用：能收多少台？瓶頸在資料庫")
    top, head, row = 84, 50, 136
    s.rect(32, top, 780, head, CHIP, CHIP_LINE, 1.6, 3)
    s.text(52, top + 33, "每批樣本數", 22, 700, NAVY, fit=140)
    s.text(232, top + 33, "每秒可收樣本", 22, 700, NAVY, fit=200)
    s.text(792, top + 33, "約等於幾台", 22, 700, NAVY, "end", fit=140)
    x0, full = 232, 264 / 13400
    pale, wide = "#a9c6ee", 190  # the bar of the other settings; distance between keywords
    rows = [("1", "每筆都單獨送", [(1300, 1300, "約 1,300")], "約 6,500 台"),
            ("12", "我們的設定", [(6300, 6900, "6,300 至 6,900")], "約 3.2 萬台"),
            ("500", "斷線後補傳", [(13400, 13400, "13,400"), (7800, 7800, "7,800")], "不換算")]
    for i, (batch, name, bars, devices) in enumerate(rows):
        y = top + head + 10 + i * (row + 8)
        ours = i == 1
        s.rect(32, y, 780, row, ROW_TINT if ours else "#ffffff", CHIP_LINE if ours else LINE_GREY, 1.6 if ours else 1, 3)
        s.text(52, y + 64, batch, 40, 700, NAVY)
        s.text(52, y + 100, name, 21, 400, SUB, fit=160)
        bar_h = 40 if len(bars) == 1 else 30
        for j, (low, high, label) in enumerate(bars):
            by = y + row / 2 - bar_h / 2 + (j - (len(bars) - 1) / 2) * 48
            s.rect(x0, by, high * full, bar_h, pale, rx=2)
            if ours:
                s.rect(x0, by, low * full, bar_h, CHIP_LINE, rx=2)
            s.text(x0 + high * full + 12, by + bar_h / 2 + 8, label, 23, 700, INK)
        if len(bars) == 2:
            for j, writers in enumerate(("4 個寫入端", "16 個寫入端")):
                s.text(x0 + 12, y + row / 2 + (j - 0.5) * 48 + 7, writers, 20, 400, NAVY)
        s.text(792, y + row / 2 + 9, devices, 25 if ours else 23, 700 if ours else 400, NAVY if ours else SUB, "end", fit=150)
    s.keyword(848, top + 4, "瓶頸在資料庫", ["寫入端從 4 個加到 16 個，只多 10%", "資料庫從 2 核改成 4 核，多 55%"], 380)
    s.keyword(848, top + 4 + wide, "Pi 先存再成批送", ["每批 12 筆，約是單筆送的 5 倍", "雲端滿載時回 429，Pi 退避再重送"], 380)
    s.keyword(848, top + 4 + 2 * wide, "長期保存也卡在資料庫", ["硬碟 20 GiB、保存 30 天，", "粗估放得下約 40 台"], 380)
    s.text(32, 622, ["台數以每 5 秒一筆計。筆電（Apple M5）實測，資料庫限制成雲端主機的 2 核 2 GB；",
                     "不含 HTTP、mTLS 與儀表板查詢，雲端實際會比較低。"], 20, 400, SUB, gap=1.5, fit=1216)
    return s


PAGES = [("01-cover", page_cover), ("02-nabcdrv", page_nabcdrv), ("05-built", page_built),
         ("06-station-gap", page_station_gap), ("13-access", page_access), ("14-before-after", page_before_after),
         ("15-thanks", page_thanks), ("backup-capacity", page_capacity)]


def main() -> int:
    built = {name: build() for name, build in PAGES}
    problems = [f"{name}: {problem}" for name, slide in built.items() for problem in slide.problems]
    if problems:
        print("layout problems:", *problems, sep="\n  ", file=sys.stderr)
        return 1
    OUT.mkdir(exist_ok=True)
    for name, slide in built.items():
        (OUT / f"{name}.svg").write_text(slide.svg(), encoding="utf-8")
        print(f"wrote shared/{name}.svg")
    return 0


if __name__ == "__main__":
    sys.exit(main())
