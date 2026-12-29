#!/usr/bin/env python3
"""Draw the architecture and subsystem diagrams of the written report.

    python3 docs/report/figures/diagrams.py      write diagram-*.svg and .pdf next to this file

Same engine, icons and layout checks as the presentation figures (docs/presentation/architecture.py), on canvases
sized for print: about 1160 units across the two-column text width (499 pt) or 530 units across one column (240 pt),
which keeps the smallest label near 6 pt on paper. Nothing is written when a layout check fails. The PDF step needs
rsvg-convert (librsvg).
"""
from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "presentation"))

import architecture as A  # noqa: E402  (the engine lives with the presentation)
from architecture import ALL, Edge, Frame, Node, chip, n  # noqa: E402


def link(src: tuple[str, str, float], dst: tuple[str, str, float], label: str = "", **options) -> Edge:
    return A.e(src, dst, [ALL], label, **options)


def small_top(x: int, y: int, w: int, h: int, title: str, icon: str) -> Node:
    """A chip with its icon above the title."""
    return Node(x, y, w, h, title, (), icon, shape="chip", layout="top")


def layout(width: int, height: int, nodes: dict[str, Node], frames: dict[str, Frame], edges: list[Edge],
           parent: dict[str, str] | None = None) -> A.Layout:
    home: dict[str, str] = {}
    for name, frame in sorted(frames.items(), key=lambda item: -item[1].w * item[1].h):
        home |= dict.fromkeys(frame.members, name)  # the innermost block wins
    return A.Layout(width, height, nodes, frames, edges, {ALL: set(nodes)}, home,
                    dict.fromkeys(frames, None) | (parent or {}), (ALL,), axis=None)


@dataclass(frozen=True)
class Figure:
    title: str
    lay: A.Layout
    extra: Callable[[A.Canvas], None] | None = None


# ---------------------------------------------------------------------------------------------------------------
# 1. the whole system, one column per IoT layer

LAYERS = ((8, 238, "① Connected Things", "端點"), (282, 520, "② Conversion", "閘道與傳輸"),
          (584, 824, "③ Cyber", "雲端"), (858, 1180, "④ Cognition / App", "認知與應用"))


def draw_layers(c: A.Canvas) -> None:
    for left, right, name, note in LAYERS:
        c.text(left, 16, name, 17, A.INK, 700)
        c.text(left + A.text_width(name, 17) + 13, 16, note, 15, A.GREY)
        c.add(f'<path d="M{left},31 H{right}" stroke="{A.INK}" stroke-width="1.2"/>')
    c.text(264, 201, "兩條路徑在 TimescaleDB 依量測時間對齊", 15, A.GREY, anchor="middle")


OVERVIEW = Figure("系統總架構", layout(
    1188, 370,
    {
        "Uno": n(20, 90, 212, 76, "Arduino UNO", "溫濕度、光線、聲音", "PM2.5、一氧化碳", icon="arduino"),
        "Pi": n(296, 90, 212, 76, "Raspberry Pi", "先存入 SQLite", "每 60 秒批次上傳", icon="raspberry-pi"),
        "Watch": n(20, 274, 212, 76, "Vivosmart 5", "心率、步數、睡眠", "壓力、呼吸、活動", icon="watch"),
        "Garmin": n(296, 274, 212, 76, "Garmin 雲端", "經手機 App 同步", "官方 Health API", icon="cloud"),
        "Ingest": n(600, 90, 222, 76, "接收與裝置管理", "ECS Fargate", "去重、receipt、狀態", icon="fargate"),
        "Telemetry": n(600, 182, 222, 76, "TimescaleDB", "環境、生理、預測", "5 分鐘彙總、壓縮", icon="timescale"),
        "Wearable": n(600, 274, 222, 76, "穿戴資料入庫", "Lambda 收推送", "Fargate 每小時載入", icon="lambda"),
        "Forecast": n(868, 112, 178, 76, "隔日預測", "只用手錶資料", "每天 07:00", icon="distribution"),
        "Grafana": n(868, 252, 178, 76, "Grafana", "疊圖、預測頁", "狀態與告警", icon="grafana"),
        "Viewer": n(1084, 248, 88, 84, "瀏覽器", icon="laptop", layout="top"),
    },
    {
        "Edge": Frame(8, 40, 512, 138, "環境：隨身裝置", tone="pi", members=("Uno", "Pi")),
        "Wear": Frame(8, 224, 512, 138, "生理：Garmin 手錶", tone="garmin", members=("Watch", "Garmin")),
        "AWS": Frame(584, 40, 476, 322, "雪梨", kind="aws", icon="aws",
                     members=("Ingest", "Telemetry", "Wearable", "Forecast", "Grafana")),
        "User": Frame(1076, 200, 104, 144, "研究人員", tone="user", members=("Viewer",)),
    },
    [
        link(("Uno", "r", .5), ("Pi", "l", .5), "USB"),
        link(("Watch", "r", .5), ("Garmin", "l", .5), "BLE"),
        link(("Pi", "r", .5), ("Ingest", "l", .5), "HTTPS\nmTLS", at=(552, 128)),
        link(("Garmin", "r", .5), ("Wearable", "l", .5), "HTTPS\npush", at=(552, 312)),
        link(("Ingest", "b", .5), ("Telemetry", "t", .5)),
        link(("Wearable", "t", .5), ("Telemetry", "b", .5)),
        link(("Telemetry", "r", .3), ("Forecast", "l", .5), both=True),
        link(("Telemetry", "r", .7), ("Grafana", "l", .5)),
        link(("Forecast", "b", .5), ("Grafana", "t", .5)),
        link(("Viewer", "l", .5), ("Grafana", "r", .5)),
    ],
), draw_layers)

# ---------------------------------------------------------------------------------------------------------------
# 2. endpoint: sensors, pins and what the sketch does with them

SENSORS = (("Dht", "DHT22", "溫度、濕度 · A0", "thermometer"), ("Light", "光感測器", "光線 · A1", "light"),
           ("Dust", "GP2Y1010", "PM2.5 · A2、D2", "dust"), ("Co", "MQ-7", "一氧化碳 · A3", "co"),
           ("Mic", "MAX4466", "麥克風 · A4", "microphone"))

ENDPOINT = Figure("端點子系統", layout(
    530, 372,
    {name: chip(18, 54 + 61 * i, 186, 54, title, sub, icon=icon) for i, (name, title, sub, icon) in enumerate(SENSORS)}
    | {
        "Slot": chip(282, 54, 228, 54, "每 5 秒排程", "毫秒計時，累加不漂移", icon="clock"),
        "Read": chip(282, 134, 228, 74, "讀取與前處理", "PM2.5 取 10 次平均", "聲音取 256 點 RMS", icon="settings"),
        "Json": chip(282, 234, 228, 54, "JSON Lines", "序號、開機毫秒、null", icon="json"),
    },
    {
        "Sensors": Frame(8, 8, 206, 356, "感測器與腳位", tone="pi", members=tuple(s[0] for s in SENSORS)),
        "Uno": Frame(270, 8, 252, 292, "Arduino UNO", icon="arduino", tone="pi", members=("Slot", "Read", "Json")),
        "Pi": Frame(270, 326, 252, 38, "Raspberry Pi", kind="aws", icon="raspberry-pi", tone="pi"),  # kind "aws" keeps an empty block lit
    },
    [link((s[0], "r", .5), ("Read", "l", .14 + .18 * i)) for i, s in enumerate(SENSORS)]
    + [
        link(("Slot", "b", .5), ("Read", "t", .5)),
        link(("Read", "b", .5), ("Json", "t", .5)),
        link(("Json", "b", 296), ("Pi", "t", 296), "USB 序列 115200 bps", at=(396, 313)),
    ],
))

# ---------------------------------------------------------------------------------------------------------------
# 3. network topology and the gateway

NETWORK = Figure("網路拓樸與閘道", layout(
    1184, 450,
    {
        "Uno": n(22, 126, 166, 104, "Arduino UNO", "ATmega328P", icon="arduino", layout="top"),
        "Collect": chip(266, 92, 214, 54, "collect", "驗證、標記時鐘", icon="usb"),
        "Sqlite": chip(266, 166, 214, 54, "SQLite", "樣本、事件、待傳", icon="sqlite"),
        "Key": chip(266, 240, 214, 54, "裝置金鑰與憑證", "私鑰不離開 Pi", icon="key"),
        "Heartbeat": chip(524, 92, 214, 54, "heartbeat", "每 60 秒回報狀態", icon="heartbeat"),
        "Uplink": chip(524, 166, 214, 54, "uplink", "每 60 秒批次上傳", icon="upload"),
        "Renew": chip(524, 240, 214, 54, "自動換證", "效期 7 天，過半換新", icon="certificate"),
        "Router": n(792, 126, 124, 104, "路由器", "Wi-Fi", icon="router", layout="top"),
        "Alb": n(1010, 116, 156, 124, "ALB", "8443：mTLS", "8444：配對", icon="alb", layout="top"),
        "Watch": n(22, 374, 206, 60, "Vivosmart 5", "軟體 3.34", icon="watch"),
        "Phone": n(296, 374, 228, 60, "Garmin Connect", "參與者的手機", icon="phone"),
        "Garmin": n(652, 374, 264, 60, "Garmin 雲端", "官方 Health API", icon="cloud"),
        "Api": small_top(1010, 352, 156, 82, "API Gateway", "api-gateway"),
    },
    {
        "Home": Frame(8, 8, 922, 308, "環境：隨身裝置與 Wi-Fi", tone="pi",
                      members=("Uno", "Collect", "Sqlite", "Key", "Heartbeat", "Uplink", "Renew", "Router")),
        "PiDev": Frame(252, 54, 500, 250, "Raspberry Pi 4：Debian 13、Python 3.13", kind="panel",
                       icon="raspberry-pi", tone="pi", members=("Collect", "Sqlite", "Key", "Heartbeat", "Uplink", "Renew")),
        "Wear": Frame(8, 328, 922, 114, "生理：Garmin 手錶", tone="garmin", members=("Watch", "Phone", "Garmin")),
        "AWS": Frame(1000, 8, 176, 434, "雪梨", kind="aws", icon="aws", members=("Alb", "Api")),
    },
    [
        link(("Uno", "r", .5), ("PiDev", "l", 178), "USB\n南向", at=(220, 178)),
        link(("Collect", "b", .5), ("Sqlite", "t", .5)),
        link(("Sqlite", "r", .3), ("Heartbeat", "l", .5), both=True),
        link(("Sqlite", "r", .7), ("Uplink", "l", .5), both=True),
        link(("Key", "r", .5), ("Renew", "l", .5), both=True),
        link(("PiDev", "r", 178), ("Router", "l", .5)),
        link(("Router", "r", .5), ("Alb", "l", .5), "HTTPS\n北向", at=(965, 178)),
        link(("Watch", "r", .5), ("Phone", "l", .5), "BLE", at=(262, 404)),
        link(("Phone", "r", .5), ("Garmin", "l", .5), "Wi-Fi 或\n行動網路", at=(586, 404)),
        link(("Garmin", "r", .5), ("Api", "l", 404), "HTTPS\npush", at=(965, 404)),
    ],
    {"PiDev": "Home"},
))

# ---------------------------------------------------------------------------------------------------------------
# 4. backend

FARGATE_SERVICES = ("Provision", "StepCa", "Device", "Ingest", "Reconciler", "Query")

BACKEND = Figure("雲端後端", layout(
    1200, 482,
    {
        "Alb": n(36, 100, 124, 124, "ALB", "Pi 的入口", "TLS、mTLS", icon="alb", layout="top"),
        "Provision": chip(212, 100, 190, 54, "Provisioning", "配對與換證", icon="link"),
        "StepCa": chip(212, 170, 190, 54, "step-ca", "本專題自建 CA", icon="certificate"),
        "Device": chip(432, 100, 196, 54, "Device API", "狀態、設定、回補", icon="settings"),
        "Ingest": chip(432, 170, 196, 54, "Ingest", "去重、receipt", icon="ingest"),
        "Reconciler": chip(658, 100, 188, 54, "Reconciler", "比對筆數找缺漏", icon="sync"),
        "Query": chip(658, 170, 188, 54, "Query API", "以 token 唯讀", icon="key"),
        "Control": n(892, 100, 124, 124, "裝置控制庫", "PostgreSQL", "RDS", icon="rds", layout="top"),
        "Forecast": n(36, 264, 240, 74, "隔日預測工作", "Fargate，每天 07:00", "讀手錶資料、寫回結果", icon="distribution"),
        "Telemetry": n(396, 264, 312, 74, "TimescaleDB", "EC2 · PostgreSQL 16 · 按日分割", "5 分鐘彙總、壓縮、保存 30 天", icon="timescale"),
        "Grafana": n(776, 264, 240, 74, "Grafana 13", "11 個儀表板、8 條告警", "唯讀帳號", icon="grafana"),
        "Api": n(36, 394, 204, 62, "API Gateway", "Garmin 的入口", icon="api-gateway"),
        "Lambda": n(284, 394, 214, 62, "Lambda", "收推送、處理授權", icon="lambda"),
        "Store": n(542, 394, 226, 62, "S3、DynamoDB", "原始通知、授權名冊", icon="s3"),
        "Job": n(812, 394, 204, 62, "每小時載入", "Fargate 排程", icon="fargate"),
        "Viewer": small_top(1058, 158, 126, 80, "瀏覽器", "laptop"),
        "Front": small_top(1058, 262, 126, 80, "CloudFront", "cloudfront"),
    },
    {
        "AWS": Frame(8, 8, 1030, 466, "雪梨 ap-southeast-2", kind="aws", icon="aws",
                     members=(*FARGATE_SERVICES, "Alb", "Control", "Forecast", "Telemetry", "Grafana", "Api", "Lambda", "Store", "Job")),
        "PiCloud": Frame(22, 50, 1006, 188, "環境資料接收與裝置管理：ECS Fargate（ARM64），一個服務一個容器", tone="pi",
                         members=(*FARGATE_SERVICES, "Alb", "Control")),
        "Services": Frame(202, 92, 654, 140, "", kind="panel", tone="pi", members=FARGATE_SERVICES),
        "GarminCloud": Frame(22, 348, 1006, 118, "穿戴資料接收與入庫", tone="garmin", members=("Api", "Lambda", "Store", "Job")),
        "User": Frame(1050, 112, 142, 238, "研究人員", tone="user", members=("Viewer", "Front")),
    },
    [
        link(("Alb", "r", .5), ("Services", "l", .5)),
        link(("Provision", "b", .5), ("StepCa", "t", .5)),
        link(("Services", "r", .5), ("Control", "l", .5), both=True),
        link(("Services", "b", 530), ("Telemetry", "t", 530), both=True),
        link(("Control", "b", 960), ("Grafana", "t", 960)),
        link(("Forecast", "r", .5), ("Telemetry", "l", .5), both=True),
        link(("Telemetry", "r", .5), ("Grafana", "l", .5)),
        link(("Viewer", "b", .5), ("Front", "t", .5)),
        link(("Front", "l", .5), ("Grafana", "r", .5)),
        link(("Api", "r", .5), ("Lambda", "l", .5)),
        link(("Lambda", "r", .5), ("Store", "l", .5), both=True),
        link(("Store", "r", .5), ("Job", "l", .5)),
        link(("Job", "t", .5), ("Telemetry", "b", 660), k=30),
    ],
    {"PiCloud": "AWS", "GarminCloud": "AWS", "Services": "PiCloud"},
))

# ---------------------------------------------------------------------------------------------------------------
# 5. application logic

LOGIC = Figure("應用邏輯", layout(
    530, 372,
    {
        "Pick": chip(18, 56, 150, 54, "變數選單", "人與時間", icon="account"),
        "Filter": chip(190, 56, 150, 54, "授權過濾", "只列已授權", icon="filter"),
        "Views": chip(362, 56, 150, 54, "兩種圖表", "疊圖、並排", icon="line-chart"),
        "Days": chip(18, 178, 150, 54, "21 個特徵", "滿 5 天才算", icon="watch"),
        "Model": chip(190, 178, 150, 54, "20 格機率", "LightGBM", icon="distribution"),
        "Shap": chip(362, 178, 150, 54, "因子貢獻", "Shapley", icon="factors"),
        "State": chip(18, 300, 150, 54, "裝置狀態", "連線、樣本", icon="heartbeat"),
        "Rules": chip(190, 300, 150, 54, "8 條規則", "含持續時間", icon="settings"),
        "Fire": chip(362, 300, 150, 54, "告警清單", "顯示於網站", icon="bell"),
    },
    {
        "Compare": Frame(8, 8, 514, 112, "自由比較：環境與生理資料疊圖", tone="user", members=("Pick", "Filter", "Views")),
        "Risk": Frame(8, 130, 514, 112, "RHR 預測：每天 07:00 執行，結果寫回資料庫", tone="user", members=("Days", "Model", "Shap")),
        "Alert": Frame(8, 252, 514, 112, "告警：每分鐘評估", tone="user", members=("State", "Rules", "Fire")),
    },
    [link((a, "r", .5), (b, "l", .5)) for a, b in
     (("Pick", "Filter"), ("Filter", "Views"), ("Days", "Model"), ("Model", "Shap"), ("State", "Rules"), ("Rules", "Fire"))],
))

FIGURES = {"overview": OVERVIEW, "endpoint": ENDPOINT, "network": NETWORK, "backend": BACKEND, "logic": LOGIC}


def check(lay: A.Layout) -> list[str]:
    return A.check_icons() or A.check_nodes(lay) + A.check_blocks(lay) + A.check_edges(lay)


def render(figure: Figure) -> str:
    c = A.Canvas()
    A.open_svg(c, figure.lay, figure.title)
    A.draw_body(c, figure.lay, ALL)
    if figure.extra:
        figure.extra(c)
    c.add("</svg>")
    return "\n".join(c.parts) + "\n"


def main() -> int:
    problems = [f"{name}: {problem}" for name, figure in FIGURES.items() for problem in check(figure.lay)]
    if problems:
        print("layout problems:", *problems, sep="\n  ", file=sys.stderr)
        return 1
    for name, figure in FIGURES.items():
        svg = HERE / f"diagram-{name}.svg"
        svg.write_text(render(figure), encoding="utf-8")
        subprocess.run(["rsvg-convert", "-f", "pdf", "-o", str(svg.with_suffix(".pdf")), str(svg)], check=True)
        print(f"wrote {svg.name} and {svg.stem}.pdf")
    return 0


if __name__ == "__main__":
    sys.exit(main())
