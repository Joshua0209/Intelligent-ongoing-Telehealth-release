#!/usr/bin/env python3
"""Draw the two figures of the presentation (docs/presentation.md, pages 3 and 4) as SVG.

    python3 docs/presentation/slides.py     write architecture-slide.svg and iot-slide.svg next to this file

The figures of the written report (architecture.py, iot_changes.py) are drawn for a page: many components, small type.
A slide is read from the back of a classroom, so these two use the same engine on a layout that keeps only what the
talk names: 16 components instead of 29, on a 1280 x 720 canvas drawn at 1.5 pixels per unit, which makes every text
1.5 times larger than the same text in the report figures.

`architecture-slide.svg` is the whole system on one figure: every component in the colour of "used", and no flows,
legend or caption. `iot-slide.svg` is the same layout and the same coordinates with only the components the talk is
about lit and a keyword for each (see iot_changes.py), so the eye keeps its place from page 3 to page 4.

Left out or merged, compared with the report figures: the sensors fold into the UNO; pairing (device key, Provisioning,
step-ca) is dropped; Device API, Ingest and Reconciler become one receiving service; the phone app and the Garmin cloud
become one; the Garmin consent page, the authorisation list, the raw-data bucket, the participant's browser and
CloudWatch are dropped. The script checks the layout the way architecture.py does and writes nothing when a check fails.
"""

from __future__ import annotations

import sys
from pathlib import Path

import architecture as A
import iot_changes
from architecture import ALL, Frame, chip, e, n

WIDTH, HEIGHT, SCALE = 1280, 720, 1.5

NODES = {
    # 現場 · Pi 端
    "Uno": n(109, 102, 200, 52, "Arduino UNO", "五個感測器", icon="arduino"),
    "Collect": chip(114, 208, 190, 52, "collect", "收件、標時間品質", icon="usb"),
    "Sqlite": chip(114, 280, 190, 52, "SQLite", "本機保存", icon="sqlite"),
    "Heartbeat": chip(46, 364, 156, 52, "heartbeat", "回報狀態", icon="heartbeat"),
    "Uplink": chip(216, 364, 156, 52, "uplink", "分批上傳", icon="upload"),
    # 參與者 · 手錶端
    "Watch": n(94, 516, 230, 56, "Vivosmart 5", "Garmin 手錶", icon="watch"),
    "Garmin": n(94, 620, 230, 56, "Garmin Connect", "手機 App 與雲端", icon="cloud"),
    # 使用者查詢
    "Viewer": n(1064, 232, 184, 56, "瀏覽器", "使用者與評審", icon="laptop"),
    "CF": n(1064, 322, 184, 56, "CloudFront", "全球邊緣服務", icon="cloudfront"),
    # AWS 雪梨：Pi 雲端接收與裝置管理
    "ALB": n(458, 148, 96, 104, "ALB", "mTLS", icon="alb", layout="top"),
    "Service": n(592, 158, 236, 84, "接收服務", "Fargate", "收件、收據、裝置狀態", icon="fargate"),
    "Control": n(868, 148, 128, 104, "裝置控制庫", "PostgreSQL", icon="rds", layout="top"),
    # AWS 雪梨：Garmin 穿戴資料接收與入庫
    "Job": n(592, 492, 236, 84, "Garmin 定時任務", "Fargate", "每小時入庫", icon="fargate"),
    "Receiver": n(592, 606, 236, 84, "接收推送", "API Gateway", "Lambda", icon="api-gateway"),
    # AWS 雪梨：共用
    "Telemetry": n(590, 312, 240, 76, "TimescaleDB", "EC2 · 環境與生理同庫", icon="timescale"),
    "Grafana": n(854, 312, 156, 76, "Grafana", "查詢與告警", icon="grafana"),
}

FRAMES = {
    "AWS": Frame(426, 54, 600, 658, "雪梨", kind="aws", icon="aws"),
    "Edge": Frame(16, 54, 386, 392, "現場 · Pi 端", tone="pi", members=("Uno", "Collect", "Sqlite", "Heartbeat", "Uplink")),
    "PiDev": Frame(32, 170, 354, 262, "Raspberry Pi", kind="panel", icon="raspberry-pi", tone="pi",
                   members=("Collect", "Sqlite", "Heartbeat", "Uplink")),
    "Wear": Frame(16, 466, 386, 246, "參與者 · 手錶端", tone="garmin", members=("Watch", "Garmin")),
    "Query": Frame(1048, 188, 216, 206, "使用者查詢", tone="user", members=("Viewer", "CF")),
    "PiCloud": Frame(442, 98, 568, 170, "Pi 雲端接收與裝置管理", tone="pi", members=("ALB", "Service", "Control")),
    "GarminCloud": Frame(442, 440, 568, 264, "Garmin 穿戴資料接收與入庫", tone="garmin", members=("Receiver", "Job")),
}
HOME = {
    "Uno": "Edge",
    **dict.fromkeys(FRAMES["PiDev"].members, "PiDev"),
    **dict.fromkeys(FRAMES["Wear"].members, "Wear"),
    **dict.fromkeys(FRAMES["Query"].members, "Query"),
    **dict.fromkeys(FRAMES["PiCloud"].members, "PiCloud"),
    **dict.fromkeys(FRAMES["GarminCloud"].members, "GarminCloud"),
    "Telemetry": "AWS",
    "Grafana": "AWS",
}
PARENT = {"Edge": None, "PiDev": "Edge", "Wear": None, "Query": None, "AWS": None, "PiCloud": "AWS", "GarminCloud": "AWS"}

EDGES = [
    # 現場
    e(("Uno", "b", 209), ("Collect", "t", 209), [ALL], "USB", at=(243, 189)),
    e(("Collect", "b", 209), ("Sqlite", "t", 209), [ALL]),
    e(("Sqlite", "b", 150), ("Heartbeat", "t", 150), [ALL], both=True),
    e(("Sqlite", "b", 270), ("Uplink", "t", 270), [ALL], both=True),
    e(("PiDev", "r", 202), ("ALB", "l", .5), [ALL]),
    # 手錶端
    e(("Watch", "b", .5), ("Garmin", "t", .5), [ALL], "BLE 同步", at=(262, 596)),
    e(("Garmin", "r", .5), ("Receiver", "l", .5), [ALL], "Health API push", at=(515, 630)),
    # Pi 雲端
    e(("ALB", "r", .5), ("Service", "l", .5), [ALL]),
    e(("Service", "r", .5), ("Control", "l", .5), [ALL], both=True),
    e(("Service", "b", 710), ("Telemetry", "t", 710), [ALL], "寫入遙測", at=(760, 290)),
    # Garmin 雲端
    e(("Receiver", "t", 710), ("Job", "b", 710), [ALL]),
    e(("Job", "t", 710), ("Telemetry", "b", 710), [ALL], "寫入穿戴資料", at=(772, 414)),
    # 查詢
    e(("Viewer", "b", 1156), ("CF", "t", 1156), [ALL], "HTTPS", at=(1196, 306)),
    e(("CF", "l", .5), ("Grafana", "r", .5), [ALL]),
    e(("Grafana", "l", .5), ("Telemetry", "r", .5), [ALL]),
]

SLIDE = A.Layout(
    WIDTH, HEIGHT, NODES, FRAMES, EDGES, {ALL: set(NODES)}, HOME, PARENT, (ALL,),
    scale=SCALE, axis=("同一條時間軸", ""), axis_right=NODES["Telemetry"].x - 6,
)

# where the keywords stand on the focus figure: the watch-side block is left out of it and they take its place
LOOK = iot_changes.Look(
    panel=(16, 466, 402, 712), pad_x=20, pad_y=12,
    title=24, sub=16, title_line=32, sub_line=22, gap_y=14,
    bar=4, gap=12, bar_inset=5,
    margin_x=24, head_y=26, head_size=22, caption_y=0, caption_size=0, tag_size=0,
)

kw = iot_changes.kw
IOT = iot_changes.Slide(
    "slide", "", "因為是 IoT，我們改了什麼", "",
    frozenset({"Collect", "Uplink", "Heartbeat", "Service", "Telemetry"}),
    (("PiDev", "ALB"), ("ALB", "Service"), ("Service", "Telemetry")),
    (
        kw("開機自動啟動", "collect、uplink、heartbeat", "三個服務由 systemd 管理"),
        kw("heartbeat", "Pi 在線、USB、最後收件分開回報"),
        kw("成批送", "每批 12 筆，比單筆送快約 5 倍（筆電實測）"),
    ),
    layout=SLIDE, look=LOOK,
)


def render_architecture() -> str:
    c = A.Canvas()
    A.open_svg(c, SLIDE, A.FIGURE_NAME)
    c.text(24, 26, A.FIGURE_NAME, 22, A.INK, 700)
    A.draw_body(c, SLIDE, ALL)
    c.add("</svg>")
    return "\n".join(c.parts) + "\n"


def main() -> int:
    problems = A.check_layout(SLIDE) + iot_changes.check_slide(IOT)
    if problems:
        print("layout problems:", *problems, sep="\n  ", file=sys.stderr)
        return 1
    out = Path(__file__).resolve().parent
    (out / "architecture-slide.svg").write_text(render_architecture(), encoding="utf-8")
    print("wrote architecture-slide.svg")
    iot_changes.write(IOT, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
