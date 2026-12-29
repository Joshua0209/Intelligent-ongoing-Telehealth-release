#!/usr/bin/env python3
"""Draw the architecture figures of docs/presentation.md as SVG with fixed coordinates.

    python3 docs/presentation/architecture.py          write architecture-{setup,upload,query}.svg next to this file

This module is the drawing engine and holds the layout of the figures for the written report. slides.py draws the
figures of the presentation with the same engine on a smaller, simpler layout.

One figure, three colourings, drawn the way a systems paper draws one: white ground, thin dark lines, flat boxes,
plain text labels, and one accent colour (blue) reserved for the components a flow uses. Every block (a group of
components) is a tinted panel with a header band so its extent reads at a glance: green for the Raspberry Pi
pipeline, amber for the Garmin pipeline, violet for the user side, cool grey for the AWS region that holds both.
The tints stay on every slide; a block with nothing used in this flow fades to a paler tint. Every component carries a pictogram so the reader recognises it
before reading it: AWS Architecture-style icons for AWS services, the vendor mark for Raspberry Pi, Arduino, Grafana,
SQLite and TimescaleDB, and plain line icons (laptop, phone, watch, key) for everything else. The icons are files in
`icons/` (see icons/README.md); this script only places them.

The two pipelines (the room around the elderly participant, and the participant's wrist) run left to right into AWS
and meet at TimescaleDB, so a single time axis carries both. The setup, upload and query slides share every
coordinate and differ only in which parts are drawn in colour (used by this flow) and which are greyed out (not
used by this flow). A block is drawn in its full tint when anything inside it is used, and in a pale one otherwise.

Every box is placed by hand and every connector is a cubic Bezier between two fixed anchors, so the result does not
depend on a renderer's auto-layout. Before writing, the script checks the layout (text fits, nothing overlaps, every
node sits in its group, no connector runs through a box, no label covers a box or another label) and stops with a
message when a check fails.

A `Layout` holds everything placed on one canvas, and every function that draws or checks a figure takes one. A canvas
of w x h units is drawn at `scale` output pixels per unit, so a smaller canvas draws every text, icon and line larger
on the same slide.
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass, field
from functools import cache, cached_property
from pathlib import Path
from xml.sax.saxutils import escape

WIDTH, HEIGHT = 1920, 1080
FONT = "'Helvetica Neue',Helvetica,Arial,'PingFang TC','Noto Sans TC','Microsoft JhengHei',sans-serif"
ICON_DIR = Path(__file__).resolve().parent / "icons"
SETUP, UPLOAD, QUERY = "setup", "upload", "query"
S, U, Q = SETUP, UPLOAD, QUERY
FLOWS = (SETUP, UPLOAD, QUERY)
ALL = "all"  # the flow that lights every component: the base of the focus figures, and the only flow of slides.py

# panel letter, name, one-line description
FLOW_META = {
    SETUP: ("(a)", "設定（一次性）", "Pi 自己產生金鑰、用一次性配對碼換憑證；手錶端由本人登入 Garmin 同意授權"),
    UPLOAD: ("(b)", "日常上傳", "UNO 經 USB 交給 Pi，Pi 先存本機再用 mTLS 分批上傳；手錶資料由 Garmin 推送，每小時入庫"),
    QUERY: ("(c)", "查詢", "瀏覽器經 CloudFront 登入 Grafana，以唯讀身分查詢資料庫與服務指標"),
}
FIGURE_NAME = "Track A 系統架構"

INK, TEXT, GREY = "#111111", "#2b2b2b", "#6b6b6b"
ACCENT, ACCENT_FILL, ACCENT_TEXT = "#2b5c9a", "#dbe8f8", "#10253f"
IDLE_STROKE, IDLE_TEXT, IDLE_SUB, IDLE_ICON = "#c9c9c9", "#a3a3a3", "#b8b8b8", "#c4c4c4"

BAND = 38  # height of a block's header band


@dataclass(frozen=True)
class Tone:
    """Colours of one family of blocks. The idle_* colours are the same hue, paler, for a block this flow does not use."""

    fill: str
    band: str
    panel: str  # the lighter card of a nested machine (Raspberry Pi, Fargate)
    stroke: str
    text: str
    idle_fill: str
    idle_band: str
    idle_panel: str
    idle_stroke: str


TONES = {
    "pi": Tone("#e6f3e9", "#cbe5d1", "#f7fcf8", "#5f9a70", "#17442a", "#f5faf6", "#e8f2ea", "#fbfdfb", "#b6cfbd"),
    "garmin": Tone("#fcefdc", "#f6dbb4", "#fffaf1", "#c4903f", "#58360a", "#fdf8f0", "#f8eedd", "#fffdf9", "#dac5a3"),
    "user": Tone("#ecebf8", "#d9d5f0", "#faf9fe", "#8880c0", "#2a2560", "#f8f7fc", "#eeecf8", "#fcfcfe", "#c4c0e0"),
    "aws": Tone("#f0f1f4", "#dfe2e8", "#fafbfc", "#4a525e", INK, "#f0f1f4", "#dfe2e8", "#fafbfc", "#4a525e"),
}

LABEL_SIZE, FRAME_TITLE_SIZE = 14, 16
TITLE_LINE, SUB_LINE, LABEL_LINE = 24, 20, 18  # line pitch of a node's title, of each sub line, of an edge label
PAD, ICON_GAP = 12, 10  # room around a node's content; room between its icon and its text
TOP_ICON = 36  # icon size when it sits above the text

# icon name -> (file in icons/, colour). colour None keeps the icon's own colours (AWS service icons, product logos);
# "accent" is the diagram's blue; a hex string is a brand colour. A greyed-out node draws every icon in grey.
ICONS: dict[str, tuple[str, str | None]] = {
    "aws": ("logos-aws", None),
    "alb": ("logos-aws-elb", None),
    "api-gateway": ("logos-aws-api-gateway", None),
    "cloudfront": ("logos-aws-cloudfront", None),
    "cloudwatch": ("logos-aws-cloudwatch", None),
    "dynamodb": ("logos-aws-dynamodb", None),
    "fargate": ("logos-aws-fargate", None),
    "lambda": ("logos-aws-lambda", None),
    "rds": ("logos-aws-rds", None),
    "s3": ("logos-aws-s3", None),
    "grafana": ("logos-grafana", None),
    "raspberry-pi": ("logos-raspberry-pi", None),
    "arduino": ("simple-icons-arduino", "#00979d"),
    "sqlite": ("simple-icons-sqlite", "#003b57"),
    "timescale": ("simple-icons-timescale", "#fdb515"),
    "laptop": ("mdi-laptop", "accent"),
    "phone": ("mdi-cellphone", "accent"),
    "watch": ("mdi-watch-variant", "accent"),
    "cloud": ("mdi-cloud-outline", "accent"),
    "sensors": ("mdi-thermometer-lines", "accent"),
    "key": ("mdi-key-variant", "accent"),
    "usb": ("mdi-usb", "accent"),
    "heartbeat": ("mdi-heart-pulse", "accent"),
    "upload": ("mdi-upload-network-outline", "accent"),
    "link": ("mdi-link-variant", "accent"),
    "certificate": ("mdi-certificate-outline", "accent"),
    "settings": ("mdi-cog-outline", "accent"),
    "ingest": ("mdi-database-import-outline", "accent"),
    "sync": ("mdi-sync", "accent"),
    "account": ("mdi-account-outline", "accent"),
    "distribution": ("mdi-chart-bell-curve", "accent"),
    "factors": ("mdi-chart-bar", "accent"),
    "weather": ("mdi-weather-partly-cloudy", "accent"),
    "thermometer": ("mdi-thermometer", "accent"),
    "light": ("mdi-white-balance-sunny", "accent"),
    "dust": ("mdi-blur", "accent"),
    "co": ("mdi-molecule-co", "accent"),
    "microphone": ("mdi-microphone", "accent"),
    "router": ("mdi-router-wireless", "accent"),
    "filter": ("mdi-filter-outline", "accent"),
    "line-chart": ("mdi-chart-line", "accent"),
    "bell": ("mdi-bell-outline", "accent"),
    "clock": ("mdi-clock-outline", "accent"),
    "json": ("mdi-code-json", "accent"),
    "qr": ("qr-iotfinal2026", None),
}


# ---------------------------------------------------------------------------------------------------------------
# data model


@dataclass(frozen=True)
class Node:
    x: int
    y: int
    w: int
    h: int
    title: str
    sub: tuple[str, ...] = ()
    icon: str = ""
    shape: str = "box"  # box | chip (a smaller box inside a group)
    layout: str = "side"  # side: icon left of the text; top: icon above the text, both centred

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def title_size(self) -> int:
        return 18 if self.shape == "chip" else 20

    @property
    def sub_size(self) -> int:
        return 15

    @property
    def icon_size(self) -> int:
        if not self.icon:
            return 0
        return TOP_ICON if self.layout == "top" else 40 if self.h >= 70 else 32

    @property
    def text_left(self) -> float:
        return self.x + PAD + self.icon_size + ICON_GAP if self.layout == "side" and self.icon else self.x + PAD

    @property
    def text_room(self) -> float:
        """Width the text may use."""
        if self.layout == "side" and self.icon:
            return self.w - 2 * PAD - self.icon_size - ICON_GAP
        return self.w - 2 * PAD

    @property
    def content_height(self) -> float:
        block = TITLE_LINE + SUB_LINE * len(self.sub)
        return block + (TOP_ICON + 8 if self.layout == "top" else 0)


@dataclass(frozen=True)
class Frame:
    x: int
    y: int
    w: int
    h: int
    title: str
    kind: str = "group"  # group | panel | aws
    icon: str = ""
    members: tuple[str, ...] = ()
    tone: str = "aws"  # key of TONES

    @property
    def icon_box(self) -> tuple[int, int]:
        return (48, 28) if self.icon == "aws" else (26, 26)


@dataclass(frozen=True)
class Edge:
    src: tuple[str, str, float]  # node or frame, side (l r t b), position along the side: 0..1 fraction, or px when > 1
    dst: tuple[str, str, float]
    flows: frozenset[str]
    labels: tuple[tuple[str, str], ...] = ()  # (flow, text) pairs; only the flows an edge belongs to may carry one
    both: bool = False
    at: tuple[float, float] | None = None  # label centre, overriding the middle of the curve
    k: float | None = None  # control-handle length, overriding the default


@dataclass(frozen=True, eq=False)
class Layout:
    """One figure: its canvas, every block and component placed on it, the connectors, and what each flow uses.

    A canvas of width x height units is drawn at `scale` output pixels per unit, so a smaller canvas draws every
    text, icon and line larger on the same slide.
    """

    width: int
    height: int
    nodes: dict[str, Node]
    frames: dict[str, Frame]
    edges: list[Edge]
    used: dict[str, set[str]]  # flow -> the components it uses
    home: dict[str, str]  # the frame a node is drawn in (the deepest one), used to check containment
    parent: dict[str, str | None]
    flows: tuple[str, ...]  # the flows whose connector labels the checks cover
    scale: float = 1.0
    # label and note of the shared time axis; the note may be empty, and None leaves the axis out
    axis: tuple[str, str] | None = ("同一條時間軸", "環境與生理依時間對齊")
    axis_right: int | None = None  # where the axis ends; by default just left of the user block

    @cached_property
    def boxes(self) -> dict[str, tuple[float, float, float, float]]:
        result = {name: (f.x, f.y, f.x + f.w, f.y + f.h) for name, f in self.frames.items()}
        result.update({name: (nd.x, nd.y, nd.x + nd.w, nd.y + nd.h) for name, nd in self.nodes.items()})
        return result


def n(x: int, y: int, w: int, h: int, title: str, *sub: str, icon: str = "", layout: str = "side") -> Node:
    return Node(x, y, w, h, title, sub, icon, layout=layout)


def chip(x: int, y: int, w: int, h: int, title: str, *sub: str, icon: str = "") -> Node:
    return Node(x, y, w, h, title, sub, icon, shape="chip")


NODES: dict[str, Node] = {
    # 現場 · Pi 端
    "Sensors": n(48, 178, 298, 64, "五個感測器", "溫濕度、光線、PM2.5、CO、聲音", icon="sensors"),
    "Uno": n(370, 178, 206, 64, "Arduino UNO", "聲音在板上算 RMS", icon="arduino"),
    "Key": chip(76, 304, 214, 52, "裝置金鑰與憑證", "私鑰不離開 Pi", icon="key"),
    "Collect": chip(334, 304, 214, 52, "collect", "收件並標時間品質", icon="usb"),
    "Sqlite": chip(162, 380, 300, 52, "SQLite", "樣本、事件、待傳", icon="sqlite"),
    "Heartbeat": chip(76, 460, 214, 52, "heartbeat", "狀態、配置、回補", icon="heartbeat"),
    "Uplink": chip(334, 460, 214, 52, "uplink", "批次與收據", icon="upload"),
    # 參與者 · 手錶端
    "Watch": n(56, 770, 232, 56, "Vivosmart 5", "Garmin 手錶", icon="watch"),
    "Phone": n(56, 862, 232, 56, "Garmin Connect", "手機 App", icon="phone"),
    "Garmin": n(336, 862, 232, 56, "Garmin Connect", "雲端（第三方）", icon="cloud"),
    "Participant": n(336, 958, 232, 56, "授權者的瀏覽器", icon="laptop"),
    # 使用者查詢
    "Viewer": n(1668, 494, 206, 56, "瀏覽器", "使用者與評審", icon="laptop"),
    "CF": n(1668, 593, 206, 56, "CloudFront", "全球邊緣服務", icon="cloudfront"),
    # AWS 雪梨：Pi 雲端接收與裝置管理
    "ALB": n(690, 289, 120, 120, "ALB", "TLS 8444", "mTLS 8443", icon="alb", layout="top"),
    "Provision": chip(922, 250, 200, 60, "Provisioning", "配對與換證", icon="link"),
    "StepCa": chip(922, 418, 200, 60, "step-ca", "專案 CA", icon="certificate"),
    "Device": chip(1148, 250, 200, 60, "Device API", "在線狀態與配置", icon="settings"),
    "Ingest": chip(1148, 334, 200, 60, "Ingest", "收件、收據、冪等", icon="ingest"),
    "Reconciler": chip(1148, 418, 200, 60, "Reconciler", "回補比對", icon="sync"),
    "Control": n(1460, 289, 129, 120, "裝置控制庫", "PostgreSQL", icon="rds", layout="top"),
    # AWS 雪梨：Garmin 穿戴資料接收與入庫
    "Registry": n(708, 742, 160, 80, "授權名冊", "DynamoDB", icon="dynamodb"),
    "Wearable": n(898, 742, 290, 80, "Garmin 定時任務", "Fargate · EventBridge 觸發", "每小時入庫、每日更新 token", icon="fargate"),
    "Raw": n(1218, 742, 160, 80, "原始資料", "S3", icon="s3"),
    "Callback": n(690, 862, 240, 58, "同意頁與回呼", "Lambda · 建立授權期間", icon="lambda"),
    "Receiver": n(950, 862, 252, 58, "Push receiver", "Lambda · 過濾並更新權限", icon="lambda"),
    "API": n(839, 958, 200, 56, "API Gateway", "HTTP API", icon="api-gateway"),
    # AWS 雪梨：共用
    "Telemetry": n(980, 577, 310, 88, "TimescaleDB", "EC2 · Pi 遙測表／Garmin 穿戴表", icon="timescale"),
    "Grafana": n(1362, 588, 250, 66, "Grafana", "每日脈絡、自由比較、告警", icon="grafana"),
    "CW": n(1416, 770, 196, 56, "CloudWatch", "服務日誌與指標", icon="cloudwatch"),
}

FRAMES: dict[str, Frame] = {
    "AWS": Frame(650, 124, 978, 916, "雪梨", kind="aws", icon="aws"),
    "Edge": Frame(36, 124, 552, 424, "現場 · Pi 端", tone="pi",
                  members=("Sensors", "Uno", "Key", "Collect", "Sqlite", "Heartbeat", "Uplink")),
    "PiDev": Frame(48, 266, 528, 258, "Raspberry Pi", kind="panel", icon="raspberry-pi", tone="pi",
                   members=("Key", "Collect", "Sqlite", "Heartbeat", "Uplink")),
    "Wear": Frame(36, 696, 552, 344, "參與者 · 手錶端", tone="garmin", members=("Watch", "Phone", "Participant", "Garmin")),
    "Query": Frame(1654, 440, 234, 228, "使用者查詢", tone="user", members=("Viewer", "CF")),
    "PiCloud": Frame(670, 162, 940, 386, "Pi 雲端接收與裝置管理", tone="pi",
                     members=("ALB", "Provision", "StepCa", "Device", "Ingest", "Reconciler", "Control")),
    "Fargate": Frame(906, 200, 458, 298, "ECS on Fargate", kind="panel", icon="fargate", tone="pi",
                     members=("Provision", "StepCa", "Device", "Ingest", "Reconciler")),
    "GarminCloud": Frame(670, 696, 726, 332, "Garmin 穿戴資料接收與入庫", tone="garmin",
                         members=("API", "Callback", "Receiver", "Registry", "Raw", "Wearable")),
}
# the frame a node is drawn in (the deepest one), used to check containment
HOME = {
    **dict.fromkeys(("Sensors", "Uno"), "Edge"),
    **dict.fromkeys(FRAMES["PiDev"].members, "PiDev"),
    **dict.fromkeys(FRAMES["Wear"].members, "Wear"),
    **dict.fromkeys(FRAMES["Query"].members, "Query"),
    "ALB": "PiCloud",
    "Control": "PiCloud",
    **dict.fromkeys(FRAMES["Fargate"].members, "Fargate"),
    **dict.fromkeys(FRAMES["GarminCloud"].members, "GarminCloud"),
    "Telemetry": "AWS",
    "Grafana": "AWS",
    "CW": "AWS",
}
PARENT = {"PiDev": "Edge", "Fargate": "PiCloud", "Edge": None, "Wear": None, "Query": None, "AWS": None, "PiCloud": "AWS", "GarminCloud": "AWS"}

# the nodes each flow uses
USED = {
    SETUP: {"ALB", "API", "Callback", "Control", "Garmin", "Key", "Participant", "Phone", "Provision", "Registry", "StepCa", "Watch"},
    UPLOAD: {
        "ALB", "API", "Collect", "Control", "Device", "Garmin", "Heartbeat", "Ingest", "Phone", "Raw", "Receiver", "Reconciler",
        "Registry", "Sensors", "Sqlite", "Telemetry", "Uno", "Uplink", "Watch", "Wearable",
    },
    QUERY: {"CF", "CW", "Control", "Grafana", "Telemetry", "Viewer"},
}


# the base the focus slides of iot_changes.py are drawn on: every component lit, then veiled except the focus
USED[ALL] = set(NODES)


def active_frames(lay: Layout, flow: str) -> set[str]:
    return {name for name, f in lay.frames.items() if set(f.members) & lay.used[flow]}


def ground_fill(lay: Layout, x: float, y: float, flow: str) -> str:
    """The colour painted behind the point (x, y): the innermost block around it, or the white page."""
    inner = [(f.w * f.h, name) for name, f in lay.frames.items() if f.x < x < f.x + f.w and f.y < y < f.y + f.h]
    if not inner:
        return "#ffffff"
    name = min(inner)[1]
    frame = lay.frames[name]
    tone = TONES[frame.tone]
    on = frame.kind == "aws" or name in active_frames(lay, flow)
    if frame.kind == "panel":
        return tone.panel if on else tone.idle_panel
    if y < frame.y + BAND:
        return tone.band if on else tone.idle_band
    return tone.fill if on else tone.idle_fill


def e(src, dst, flows, label: str | dict[str, str] = "", **kw) -> Edge:
    pairs = {f: label for f in flows} if isinstance(label, str) and label else label if isinstance(label, dict) else {}
    return Edge(src, dst, frozenset(flows), tuple(pairs.items()), **kw)


EDGES: list[Edge] = [
    # 現場
    e(("Sensors", "r", .5), ("Uno", "l", .5), [U]),
    e(("Uno", "b", 441), ("Collect", "t", 441), [U], "USB serial v2", at=(517, 255)),
    e(("Collect", "b", 441), ("Sqlite", "t", 441), [U]),
    e(("Sqlite", "b", 183), ("Heartbeat", "t", 183), [U], both=True),
    e(("Sqlite", "b", 441), ("Uplink", "t", 441), [U], both=True),
    e(("PiDev", "r", 349), ("ALB", "l", .5), [S, U], {S: "TLS 配對、\nmTLS 換證", U: "mTLS 上報、\nheartbeat"}, at=(629, 316)),
    # 手錶端
    e(("Watch", "b", .5), ("Phone", "t", .5), [S, U], "BLE", at=(214, 844)),
    e(("Phone", "r", .5), ("Garmin", "l", .5), [S, U], "同步", at=(312, 874)),
    e(("Participant", "t", 450), ("Garmin", "b", 450), [S], "登入並同意", at=(500, 938)),
    e(("Participant", "r", 1001), ("API", "l", 1001), [S], "登錄碼與\nOAuth 回呼", at=(742, 995)),
    e(("Garmin", "r", 910), ("API", "l", 972), [U], "Health API push", at=(746, 941)),
    e(("Callback", "l", .5), ("Garmin", "r", 878), [S], "換權杖\n查權限", at=(619, 880)),
    # Pi 雲端
    e(("ALB", "r", .5), ("Fargate", "l", 349), [S, U], {S: "配對與\n換證", U: "heartbeat\n遙測批次"}),
    e(("Provision", "b", .5), ("StepCa", "t", .5), [S], "簽發憑證", at=(1022, 364)),
    e(("Fargate", "r", 349), ("Control", "l", .5), [S, U], {S: "登記 Pi\n與憑證", U: "授權、狀態\n回補請求"}, both=True),
    e(("Fargate", "b", 1135), ("Telemetry", "t", 1135), [U], "寫入遙測、核對筆數", both=True, at=(1245, 524)),
    # Garmin 雲端
    e(("API", "t", 880), ("Callback", "b", 806), [S]),
    e(("API", "t", 1000), ("Receiver", "b", 1040), [U]),
    e(("Callback", "t", 780), ("Registry", "b", 780), [S]),
    e(("Receiver", "t", 1000), ("Registry", "b", 850), [U], both=True),
    e(("Receiver", "t", 1130), ("Raw", "b", 1290), [U]),
    e(("Registry", "r", .5), ("Wearable", "l", .5), [U]),
    e(("Raw", "l", .5), ("Wearable", "r", .5), [U]),
    e(("Wearable", "t", 1043), ("Telemetry", "b", 1043), [U], "寫入穿戴資料", at=(1143, 718)),
    # 查詢
    e(("Viewer", "b", 1700), ("CF", "t", 1700), [Q], "HTTPS 登入", at=(1766, 571)),
    e(("CF", "l", .5), ("Grafana", "r", .5), [Q]),
    e(("Grafana", "l", .5), ("Telemetry", "r", .5), [Q], "唯讀"),
    e(("Grafana", "t", 1524), ("Control", "b", 1524), [Q], "唯讀", at=(1524, 470)),
    e(("Grafana", "b", 1517), ("CW", "t", 1514), [Q], "唯讀", at=(1516, 712)),
]

FULL = Layout(WIDTH, HEIGHT, NODES, FRAMES, EDGES, USED, HOME, PARENT, FLOWS)

# ---------------------------------------------------------------------------------------------------------------
# geometry

Point = tuple[float, float]
NORMAL = {"t": (0, -1), "b": (0, 1), "l": (-1, 0), "r": (1, 0)}
GAP_START, GAP_END = 2, 4
ARROW_LEN = 9  # length of an arrowhead, see defs(); a two-way connector must leave room for both


def text_width(text: str, size: float) -> float:
    """Rough width: full-width characters are one em, Latin letters about 0.58 em."""
    total = 0.0
    for c in text:
        if ord(c) >= 0x2E80 or c == "，":
            total += 1.0
        elif c == " ":
            total += 0.3
        elif c in "·.,:;":
            total += 0.4
        elif c in "mwMW":
            total += 0.86
        elif c.isupper():
            total += 0.68
        elif c in "ilIjtf1":
            total += 0.36
        else:
            total += 0.58
    return total * size


def anchor(lay: Layout, spec: tuple[str, str, float], gap: float) -> tuple[Point, tuple[int, int]]:
    name, side, pos = spec
    x1, y1, x2, y2 = lay.boxes[name]
    horizontal = side in "tb"
    if 0 <= pos <= 1:
        along = (x1 + pos * (x2 - x1)) if horizontal else (y1 + pos * (y2 - y1))
    else:
        along = pos
    normal = NORMAL[side]
    base = {"t": (along, y1), "b": (along, y2), "l": (x1, along), "r": (x2, along)}[side]
    return (base[0] + normal[0] * gap, base[1] + normal[1] * gap), normal


def bezier(lay: Layout, edge: Edge) -> tuple[Point, Point, Point, Point]:
    p0, n0 = anchor(lay, edge.src, GAP_END if edge.both else GAP_START)
    p3, n3 = anchor(lay, edge.dst, GAP_END)
    dist = math.hypot(p3[0] - p0[0], p3[1] - p0[1])
    k = edge.k if edge.k is not None else min(max(dist * 0.4, 24), 140)
    p1 = (p0[0] + n0[0] * k, p0[1] + n0[1] * k)
    p2 = (p3[0] + n3[0] * k, p3[1] + n3[1] * k)
    return p0, p1, p2, p3


def point_at(curve: tuple[Point, Point, Point, Point], t: float) -> Point:
    p0, p1, p2, p3 = curve
    a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t**2, t**3
    return (a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1])


def label_text(edge: Edge, flow: str) -> str:
    return dict(edge.labels).get(flow, "")


def label_box(lay: Layout, edge: Edge, flow: str) -> tuple[float, float, float, float] | None:
    text = label_text(edge, flow)
    if not text:
        return None
    lines = text.split("\n")
    width = max(text_width(line, LABEL_SIZE) for line in lines) + 10
    height = len(lines) * LABEL_LINE + 4
    cx, cy = edge.at or point_at(bezier(lay, edge), 0.5)
    return cx - width / 2, cy - height / 2, cx + width / 2, cy + height / 2


# ---------------------------------------------------------------------------------------------------------------
# layout checks


def overlaps(a, b, margin: float = 0) -> bool:
    return a[0] < b[2] + margin and b[0] < a[2] + margin and a[1] < b[3] + margin and b[1] < a[3] + margin


def inside(inner, outer, pad: float = 0) -> bool:
    return inner[0] >= outer[0] + pad and inner[1] >= outer[1] + pad and inner[2] <= outer[2] - pad and inner[3] <= outer[3] - pad


def check_nodes(lay: Layout) -> list[str]:
    problems = []
    boxes = lay.boxes
    canvas = (0, 0, lay.width, lay.height)
    for name, node in lay.nodes.items():
        if node.icon not in ICONS:
            problems.append(f"{name} has no icon")
        for i, line in enumerate((node.title, *node.sub)):
            size = node.title_size if i == 0 else node.sub_size
            if text_width(line, size) > node.text_room:
                problems.append(f"text does not fit in {name}: {line!r} ({text_width(line, size):.0f} > {node.text_room:.0f})")
        if node.content_height + 8 > node.h or (node.layout == "side" and node.icon_size + 12 > node.h):
            problems.append(f"{name} is too short for its content")
        if not inside(boxes[name], canvas, 8):
            problems.append(f"{name} is outside the canvas")
        home = lay.home.get(name)
        if home is None:
            problems.append(f"{name} has no home frame")
        elif not inside(boxes[name], boxes[home], 8):
            problems.append(f"{name} is not inside frame {home}")
    names = list(lay.nodes)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if overlaps(boxes[a], boxes[b], 6):
                problems.append(f"{a} and {b} overlap")
    return problems


def title_extent(frame: Frame) -> float:
    return 16 + (frame.icon_box[0] + 8 if frame.icon else 0) + text_width(frame.title, FRAME_TITLE_SIZE) + 16


def check_blocks(lay: Layout) -> list[str]:
    """Checks that hold for every figure: members inside their block, blocks inside their parent and the canvas."""
    problems = []
    boxes = lay.boxes
    for name, frame in lay.frames.items():
        for member in frame.members:
            if member not in lay.nodes:
                problems.append(f"frame {name} lists unknown node {member}")
            elif not inside(boxes[member], boxes[name], 8):
                problems.append(f"{member} is not inside frame {name}")
        parent = lay.parent[name]
        if parent and not inside(boxes[name], boxes[parent], 6):
            problems.append(f"frame {name} is not inside frame {parent}")
        if not inside(boxes[name], (0, 0, lay.width, lay.height), 8):
            problems.append(f"frame {name} is outside the canvas")
        if title_extent(frame) > frame.w:
            problems.append(f"the title of frame {name} does not fit")
        if frame.icon and frame.icon not in ICONS:
            problems.append(f"frame {name} has an unknown icon {frame.icon}")
    return problems


def check_frames(lay: Layout) -> list[str]:
    """`check_blocks` plus the arrangement of the whole-system figures: two pipelines meeting at TimescaleDB in AWS."""
    problems = check_blocks(lay)
    boxes = lay.boxes
    pi, garmin, aws = boxes["PiCloud"], boxes["GarminCloud"], boxes["AWS"]
    tsdb = boxes["Telemetry"]
    if overlaps(pi, garmin) or not pi[3] < tsdb[1] < tsdb[3] < garmin[1]:
        problems.append("TimescaleDB must sit between the Pi and Garmin frames, which must not overlap")
    for name in ("Telemetry", "Grafana", "CW"):
        if name not in lay.nodes:
            continue
        box = boxes[name]
        if not inside(box, aws, 8) or overlaps(box, pi) or overlaps(box, garmin):
            problems.append(f"{name} must be inside AWS but outside the Pi and Garmin frames")
    for name in ("Edge", "Wear", "Query"):
        if overlaps(boxes[name], aws):
            problems.append(f"frame {name} must sit outside the AWS frame")
    if overlaps(boxes["Edge"], boxes["Wear"]):
        problems.append("the Pi-side and watch-side frames overlap")
    return problems


def check_edges(lay: Layout) -> list[str]:
    problems = []
    boxes = lay.boxes
    for edge in lay.edges:
        src, dst = edge.src[0], edge.dst[0]
        tag = f"{src}->{dst}"
        ends = {src, dst}
        enclosed = {member for name in ends if name in lay.frames for member in lay.frames[name].members}  # drawn inside an end frame
        points = [point_at(bezier(lay, edge), i / 80) for i in range(81)]
        for name in lay.nodes:
            if name in enclosed:
                continue
            box = boxes[name]
            # an end node may be touched at its own side but never crossed; any other node may not be touched
            pad, skip = (-2, 3) if name in ends else (3, 2)
            if any(box[0] - pad < x < box[2] + pad and box[1] - pad < y < box[3] + pad for x, y in points[skip:-skip]):
                problems.append(f"{tag} runs through {name}")
        for name, side, pos in (edge.src, edge.dst):
            x1, y1, x2, y2 = boxes[name]
            lo, hi = (x1, x2) if side in "tb" else (y1, y2)
            along = lo + pos * (hi - lo) if 0 <= pos <= 1 else pos
            if not lo + 8 <= along <= hi - 8:
                problems.append(f"{tag} leaves {name} outside its {side} side")
        if edge.both:
            p0, _, _, p3 = bezier(lay, edge)
            if math.hypot(p3[0] - p0[0], p3[1] - p0[1]) < 2 * ARROW_LEN + 2:
                problems.append(f"{tag} is too short to show two arrowheads")
        if not edge.flows <= set(lay.flows):
            problems.append(f"{tag} names an unknown flow")
        for flow, _ in edge.labels:
            if flow not in edge.flows:
                problems.append(f"{tag} has a label for the flow {flow}, which it does not belong to")
    for flow in lay.flows:
        placed = []
        for edge in lay.edges:
            box = label_box(lay, edge, flow)
            if box is None:
                continue
            tag = f"{edge.src[0]}->{edge.dst[0]} ({flow})"
            if not inside(box, (0, 0, lay.width, lay.height), 4):
                problems.append(f"label of {tag} is outside the canvas")
            probes = {ground_fill(lay, x, y, flow) for x in (box[0], box[2]) for y in (box[1], box[3])}
            if len(probes) > 1:
                problems.append(f"label of {tag} straddles the edge of a block")
            for name in lay.nodes:
                if overlaps(box, boxes[name], 2):
                    problems.append(f"label of {tag} covers {name}")
            for other_tag, other in placed:
                if overlaps(box, other, 2):
                    problems.append(f"label of {tag} overlaps the label of {other_tag}")
            placed.append((tag, box))
    return problems


def check_icons() -> list[str]:
    return [f"icon file missing: {stem}.svg" for stem, _ in set(ICONS.values()) if not (ICON_DIR / f"{stem}.svg").is_file()]


def check_layout(lay: Layout) -> list[str]:
    return check_icons() or check_nodes(lay) + check_frames(lay) + check_edges(lay)


# ---------------------------------------------------------------------------------------------------------------
# drawing


@dataclass
class Canvas:
    parts: list[str] = field(default_factory=list)
    icon_count: int = 0

    def add(self, text: str) -> None:
        self.parts.append(text)

    def text(self, x: float, cy: float, content: str, size: float, color: str, weight: int = 400, anchor: str = "start") -> None:
        self.add(
            f'<text x="{x:.1f}" y="{cy + size * 0.35:.1f}" font-size="{size}" font-weight="{weight}" fill="{color}" text-anchor="{anchor}">{escape(content)}</text>'
        )

    def icon(self, name: str, x: float, y: float, w: float, h: float, used: bool) -> float:
        """Draw an icon centred in the box (x, y, w, h) at its natural aspect ratio; returns the width it takes."""
        stem, tint = ICONS[name]
        (vx, vy, vw, vh), inner = load_icon(stem)
        scale = min(w / vw, h / vh)
        drawn_w, drawn_h = vw * scale, vh * scale
        ox, oy = x + (w - drawn_w) / 2 - vx * scale, y + (h - drawn_h) / 2 - vy * scale
        self.icon_count += 1
        suffix = f"-{self.icon_count}"  # gradient ids must stay unique when an icon is drawn more than once
        inner = re.sub(r'\bid="([^"]+)"', lambda m: f'id="{m.group(1)}{suffix}"', inner)
        inner = re.sub(r"url\(#([^)]+)\)", lambda m: f"url(#{m.group(1)}{suffix})", inner)
        inner = re.sub(r'(xlink:)?href="#([^"]+)"', lambda m: f'{m.group(1) or ""}href="#{m.group(2)}{suffix}"', inner)
        attrs = ""
        if tint is None:
            if not used:
                attrs = ' filter="url(#grey)" opacity="0.5"'
        else:
            color = (ACCENT if tint == "accent" else tint) if used else IDLE_ICON
            inner = inner.replace("currentColor", color)
        self.add(f'<g transform="translate({ox:.2f} {oy:.2f}) scale({scale:.4f})"{attrs}>{inner}</g>')
        return drawn_w


@cache
def load_icon(stem: str) -> tuple[tuple[float, float, float, float], str]:
    source = (ICON_DIR / f"{stem}.svg").read_text(encoding="utf-8")
    view_box = tuple(float(v) for v in re.search(r'viewBox="([^"]+)"', source).group(1).split())
    inner = source[source.index(">", source.index("<svg")) + 1 : source.rindex("</svg>")]
    return view_box, inner  # type: ignore[return-value]


def draw_frame(c: Canvas, frame: Frame, active: bool) -> None:
    x, y, w, h = frame.x, frame.y, frame.w, frame.h
    tone = TONES[frame.tone]
    on = active or frame.kind == "aws"
    stroke = tone.stroke if on else tone.idle_stroke
    if frame.kind == "panel":
        fill = tone.panel if on else tone.idle_panel
        c.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="4" fill="{fill}" stroke="{stroke}" stroke-width="1.2" stroke-dasharray="5 4"/>')
        return
    fill, band = (tone.fill, tone.band) if on else (tone.idle_fill, tone.idle_band)
    r = 4
    c.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}"/>')
    c.add(f'<path d="M{x},{y + BAND} V{y + r} Q{x},{y} {x + r},{y} H{x + w - r} Q{x + w},{y} {x + w},{y + r} V{y + BAND} Z" fill="{band}"/>')
    c.add(f'<path d="M{x},{y + BAND} H{x + w}" stroke="{stroke}" stroke-width="0.8" opacity="0.55"/>')
    c.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="none" stroke="{stroke}" stroke-width="{1.5 if on else 1.1}"/>')


def draw_frame_title(c: Canvas, frame: Frame, active: bool) -> None:
    left = frame.x + 16
    tone = TONES[frame.tone]
    if frame.kind == "aws":
        cy, color, weight = frame.y + BAND / 2, INK, 700
    elif frame.kind == "group":
        cy, color, weight = frame.y + BAND / 2, tone.text if active else IDLE_TEXT, 700
    else:
        cy, color, weight = frame.y + 22, tone.text if active else IDLE_TEXT, 600
    if frame.icon:
        box_w, box_h = frame.icon_box
        left += c.icon(frame.icon, left, cy - box_h / 2, box_w, box_h, active or frame.kind == "aws") + 8
    c.text(left, cy, frame.title, 18 if frame.kind == "aws" else 17 if frame.kind == "group" else FRAME_TITLE_SIZE, color, weight)


def draw_node(c: Canvas, lay: Layout, name: str, flow: str) -> None:
    node = lay.nodes[name]
    used = name in lay.used[flow]
    fill, stroke, width = (ACCENT_FILL, ACCENT, 1.6) if used else ("#ffffff", IDLE_STROKE, 1.1)
    title_color, sub_color = (ACCENT_TEXT, "#44566d") if used else (IDLE_TEXT, IDLE_SUB)
    c.add(f'<rect x="{node.x}" y="{node.y}" width="{node.w}" height="{node.h}" rx="3" fill="{fill}" stroke="{stroke}" stroke-width="{width}"/>')
    lines = [(node.title, node.title_size, 600 if used else 500, title_color)]
    lines += [(text, node.sub_size, 400, sub_color) for text in node.sub]
    block = TITLE_LINE + SUB_LINE * len(node.sub)
    if node.layout == "top":
        top = node.cy - node.content_height / 2
        c.icon(node.icon, node.cx - TOP_ICON / 2, top, TOP_ICON, TOP_ICON, used)
        text_top, anchor, x = top + TOP_ICON + 8, "middle", node.cx
    else:
        size = node.icon_size
        c.icon(node.icon, node.x + PAD, node.cy - size / 2, size, size, used)
        text_top, anchor, x = node.cy - block / 2, "start", node.text_left
    for i, (text, font_size, weight, color) in enumerate(lines):
        cy = text_top + (TITLE_LINE / 2 if i == 0 else TITLE_LINE + SUB_LINE * (i - 0.5))
        c.text(x, cy, text, font_size, color, weight, anchor=anchor)


def draw_edge(c: Canvas, lay: Layout, edge: Edge, flow: str) -> None:
    active = flow in edge.flows
    marker = "on" if active else "off"
    color, width = (INK, 1.5) if active else ("#d0d0d0", 1.1)
    p0, p1, p2, p3 = bezier(lay, edge)
    start = f' marker-start="url(#head-{marker}-start)"' if edge.both else ""
    path = f"M{p0[0]:.1f},{p0[1]:.1f} C{p1[0]:.1f},{p1[1]:.1f} {p2[0]:.1f},{p2[1]:.1f} {p3[0]:.1f},{p3[1]:.1f}"
    c.add(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="{width}" marker-end="url(#head-{marker})"{start}/>')


def draw_label(c: Canvas, lay: Layout, edge: Edge, flow: str) -> None:
    box = label_box(lay, edge, flow)
    if box is None:
        return
    x1, y1, x2, y2 = box
    ground = ground_fill(lay, (x1 + x2) / 2, (y1 + y2) / 2, flow)
    c.add(f'<rect x="{x1:.1f}" y="{y1:.1f}" width="{x2 - x1:.1f}" height="{y2 - y1:.1f}" fill="{ground}"/>')
    lines = label_text(edge, flow).split("\n")
    for i, line in enumerate(lines):
        cy = (y1 + y2) / 2 + (i - (len(lines) - 1) / 2) * LABEL_LINE
        c.text((x1 + x2) / 2, cy, line, LABEL_SIZE, TEXT, 400, anchor="middle")


def defs() -> str:
    def head(name: str, color: str, reverse: bool = False) -> str:
        path = "M9,0 L0,3.5 L9,7 Z" if reverse else "M0,0 L9,3.5 L0,7 Z"
        ref = 0.6 if reverse else 8.4
        return (
            f'<marker id="{name}" viewBox="0 0 9 7" refX="{ref}" refY="3.5" markerWidth="9" markerHeight="7" '
            f'markerUnits="userSpaceOnUse" orient="auto"><path d="{path}" fill="{color}"/></marker>'
        )

    grey = '<filter id="grey"><feColorMatrix type="saturate" values="0"/></filter>'
    return "<defs>" + head("head-on", INK) + head("head-on-start", INK, True) + head("head-off", "#d0d0d0") + head("head-off-start", "#d0d0d0", True) + grey + "</defs>"


def draw_header(c: Canvas, flow: str) -> None:
    letter, name, caption = FLOW_META[flow]
    c.text(56, 50, f"{letter} {name}", 30, INK, 700)
    c.text(56, 88, caption, 18, GREY, 400)
    c.text(1884, 50, FIGURE_NAME, 16, GREY, 400, anchor="end")


def draw_axis(c: Canvas, lay: Layout, flow: str) -> None:
    """The shared time axis: a thin axis behind TimescaleDB and Grafana, from the left of the AWS block to the user block."""
    used = "Telemetry" in lay.used[flow]
    cy = lay.nodes["Telemetry"].cy
    left = lay.frames["AWS"].x + 20
    right = lay.axis_right if lay.axis_right is not None else lay.frames["Query"].x - 12
    line, text, sub = ("#9aa1ac", TEXT, GREY) if used else ("#d2d5da", IDLE_TEXT, IDLE_SUB)
    ticks = "".join(f"M{x},{cy - (6 if (x - left) % 100 == 0 else 3.5)} V{cy + (6 if (x - left) % 100 == 0 else 3.5)} " for x in range(left, right - 10, 20))
    c.add(f'<path d="M{left},{cy} H{right - 8}" stroke="{line}" stroke-width="1.2" fill="none"/>')
    c.add(f'<path d="{ticks}" stroke="{line}" stroke-width="1.2" fill="none"/>')
    c.add(f'<path d="M{right - 10},{cy - 4} L{right},{cy} L{right - 10},{cy + 4}" stroke="{line}" stroke-width="1.2" fill="none"/>')
    label, note = lay.axis
    c.text(left + 2, cy - 26, label, 16, text, 700)
    if note:
        c.text(left + 2, cy + 26, note, 14, sub, 400)


LEGEND_Y = 621


def draw_legend(c: Canvas) -> None:
    x = 56
    for used, text in ((True, "本流程用到"), (False, "本流程沒用到")):
        fill, stroke, width = (ACCENT_FILL, ACCENT, 1.6) if used else ("#ffffff", IDLE_STROKE, 1.1)
        c.add(f'<rect x="{x}" y="{LEGEND_Y - 10}" width="30" height="20" rx="3" fill="{fill}" stroke="{stroke}" stroke-width="{width}"/>')
        c.text(x + 40, LEGEND_Y, text, 16, TEXT, 400)
        x += 40 + text_width(text, 16) + 36


def open_svg(c: Canvas, lay: Layout, title: str) -> None:
    """The opening of a figure: the root element, its title, the shared definitions and the white page."""
    out_w, out_h = lay.width * lay.scale, lay.height * lay.scale
    c.add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{out_w:g}" height="{out_h:g}" viewBox="0 0 {lay.width} {lay.height}" font-family="{FONT}">')
    c.add(f"<title>{title}</title>")
    c.add(defs())
    c.add(f'<rect width="{lay.width}" height="{lay.height}" fill="#ffffff"/>')


def draw_body(c: Canvas, lay: Layout, flow: str) -> None:
    """The blocks, time axis, connectors, components and connector labels of one flow."""
    active = active_frames(lay, flow)
    ordered = sorted(lay.frames.items(), key=lambda kv: -kv[1].w * kv[1].h)
    for name, frame in ordered:
        draw_frame(c, frame, name in active)
    if lay.axis is not None:
        draw_axis(c, lay, flow)
    for name, frame in ordered:
        draw_frame_title(c, frame, name in active)
    for on_flow in (False, True):
        for edge in lay.edges:
            if (flow in edge.flows) == on_flow:
                draw_edge(c, lay, edge, flow)
    for name in lay.nodes:
        draw_node(c, lay, name, flow)
    for edge in lay.edges:
        if flow in edge.flows:
            draw_label(c, lay, edge, flow)


def render(lay: Layout, flow: str) -> str:
    c = Canvas()
    open_svg(c, lay, f"{FIGURE_NAME}：{FLOW_META[flow][1]}")
    draw_header(c, flow)
    draw_body(c, lay, flow)
    draw_legend(c)
    c.add("</svg>")
    return "\n".join(c.parts) + "\n"


def main() -> int:
    problems = check_layout(FULL)
    if problems:
        print("layout problems:", *problems, sep="\n  ", file=sys.stderr)
        return 1
    out = Path(__file__).resolve().parent
    for flow in FULL.flows:
        (out / f"architecture-{flow}.svg").write_text(render(FULL, flow), encoding="utf-8")
        print(f"wrote architecture-{flow}.svg")
    return 0


if __name__ == "__main__":
    sys.exit(main())
