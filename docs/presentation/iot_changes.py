#!/usr/bin/env python3
"""Draw the four "what we changed because it is IoT" figures of docs/presentation.md (written report) as SVG.

    python3 docs/presentation/iot_changes.py     write iot-{offline,clock,liveness,timeseries}.svg next to this file

Each figure is the architecture figure of architecture.py with the same coordinates, so the eye keeps its place from
figure to figure. Only the components a change touches are drawn in full colour; everything else is a ghost, faded
the way a translucent white veil would fade it, and a few keywords say what we changed. The veil is plain group
opacity (no mask or blend mode), so any SVG viewer or presentation program draws the same thing.

A component stays lit only when it does what a keyword says. A component that merely carries the traffic (the load
balancer) or merely holds the data (a database nobody is talking about) is a ghost, and so is every connector that
does not join two lit components. The one exception is the path between the Pi and the cloud, which runs through the
load balancer: it is drawn in full so a lit Pi part and a lit cloud part do not look unconnected.

The keywords stack in one column at the lower left, where the watch-side block of the architecture sits. None of the
changes touches that block, so it is left out. The column is in the same place on every figure. The script checks the
layout before writing: the column must hold its keywords and must not touch a lit component, and every named
component and connector must exist.

A `Slide` carries its own layout and look (where the keyword column stands and how large the type is), so slides.py
draws the single figure of the presentation with this same code on its own larger-type layout.
"""

from __future__ import annotations

import dataclasses
import sys
from dataclasses import dataclass
from pathlib import Path

import architecture as A

HEADER_TAG = "因為是 IoT，我們改了什麼"

# opacity of what the veil covers: blocks the slide does not touch, blocks it does, and the ghost components
FRAME_OFF, FRAME_ON, GHOST = 0.30, 0.55, 0.26

KW_SUB_COLOR = "#4c525a"


@dataclass(frozen=True)
class Look:
    """How a figure sets its keywords and header, in the units of its layout's canvas."""

    panel: tuple[int, int, int, int]  # the block the keywords fill: where the watch-side block of the layout sits
    pad_x: int
    pad_y: int
    title: int  # font size of a keyword and of its lines
    sub: int
    title_line: int  # line pitch of a keyword's title and of each sub line
    sub_line: int
    gap_y: int  # space between keywords
    bar: int  # width of the accent bar, space between bar and text, and how far the bar stops short of the text block
    gap: int
    bar_inset: int
    margin_x: int  # header: left margin, baseline height and size of the title, and of the caption below it
    head_y: int
    head_size: int
    caption_y: int
    caption_size: int
    tag_size: int  # size of the right-aligned tag on the title line; 0 for none


REPORT = Look(
    panel=(28, 566, 596, 1048), pad_x=28, pad_y=26,
    title=34, sub=20, title_line=46, sub_line=30, gap_y=26,
    bar=4, gap=16, bar_inset=6,
    margin_x=56, head_y=50, head_size=30, caption_y=88, caption_size=18, tag_size=16,
)


@dataclass(frozen=True)
class Keyword:
    title: str
    sub: tuple[str, ...] = ()

    def height(self, look: Look) -> int:
        return look.title_line + look.sub_line * len(self.sub)

    def width(self, look: Look) -> float:
        lines = [(self.title, look.title), *((s, look.sub) for s in self.sub)]
        return look.bar + look.gap + max(A.text_width(line, size) for line, size in lines)


def kw(title: str, *sub: str) -> Keyword:
    return Keyword(title, sub)


def stack(words: tuple[Keyword, ...], look: Look) -> list[tuple[int, int, Keyword]]:
    """Top-left corner of every keyword in the column."""
    x, y = look.panel[0] + look.pad_x, look.panel[1] + look.pad_y
    placed = []
    for word in words:
        placed.append((x, y, word))
        y += word.height(look) + look.gap_y
    return placed


@dataclass(frozen=True)
class Slide:
    key: str  # file name: iot-<key>.svg
    number: str
    title: str
    caption: str
    nodes: frozenset[str]  # components drawn in full colour
    edges: tuple[tuple[str, str], ...]  # (source, destination) of the connectors drawn in full
    keywords: tuple[Keyword, ...]
    layout: A.Layout = A.FULL
    look: Look = REPORT

    @property
    def heading(self) -> str:
        return f"{self.number} {self.title}" if self.number else self.title


# the two connectors of the path from a Raspberry Pi to the cloud, which runs through the load balancer
PI_TO_CLOUD = (("PiDev", "ALB"), ("ALB", "Fargate"))

SLIDES = (
    Slide(
        "offline", "①", "網路和電源會斷", "Pi 放在使用者家裡，斷網、停電是常態",
        frozenset({"Collect", "Sqlite", "Uplink", "Heartbeat", "Ingest", "Reconciler"}),
        (("Collect", "Sqlite"), ("Sqlite", "Heartbeat"), ("Sqlite", "Uplink"), *PI_TO_CLOUD),
        (
            kw("先寫本機", "同一交易排入待傳"),
            kw("送出有收據", "SHA-256 摘要，重送不重複入庫"),
            kw("少了就回補", "雲端比對筆數"),
            kw("開機自動啟動", "三個服務由 systemd 管理"),
        ),
    ),
    Slide(
        "clock", "②", "時鐘不可信，會重開、會缺值", "UNO 只有開機後毫秒，Pi 4 沒有 RTC",
        frozenset({"Uno", "Collect"}),
        (("Uno", "Collect"),),
        (
            kw("重開就換新一段", "以裝置、連線段、序號識別"),
            kw("沒對時就記未知", "用 Pi 收件時間並標品質"),
            kw("缺口照實留下", "補不回就空著，不補零"),
        ),
    ),
    Slide(
        "liveness", "③", "Pi 在線，不等於 UNO 在量", "Pi 活著，USB 可能掉了、感測器可能壞了",
        frozenset({"Uno", "Heartbeat", "Device", "Grafana"}),
        PI_TO_CLOUD,
        (
            kw("三件事分開報", "Pi 在線、USB 掛接、最後收件"),
            kw("指標各自標品質", "讀值有效與否分開記"),
            kw("告警分四種", "Pi 失聯", "UNO 5 分鐘沒新樣本", "兩成讀值非有效", "回補後仍對不上"),
        ),
    ),
    Slide(
        "timeseries", "④", "資料只增不改，量又大", "一台每 5 秒一筆、6 個指標，一天約 10 萬列",
        frozenset({"Uplink", "Ingest", "Telemetry"}),
        (*PI_TO_CLOUD, ("Fargate", "Telemetry")),
        (
            kw("成批送", "12 筆一批，吞吐量約為單筆送的 5 倍"),
            kw("按天切塊", "10 天壓縮，30 天整塊刪"),
            kw("先算好彙總", "5 分鐘與每日，面板不掃原始資料"),
            kw("瓶頸在資料庫", "收件服務能加，資料庫只有一台"),
        ),
    ),
)


# ---------------------------------------------------------------------------------------------------------------
# what is lit


def hidden(lay: A.Layout) -> set[str]:
    """The watch-side block and what it holds: no change touches it, and the keywords stand where it sits."""
    return {"Wear", *lay.frames["Wear"].members}


def lit_frames(lay: A.Layout, nodes: frozenset[str]) -> set[str]:
    """Every block that holds a lit component, directly or through its parents."""
    result: set[str] = set()
    for name in nodes:
        frame = lay.home[name]
        while frame:
            result.add(frame)
            frame = lay.parent[frame]
    return result


def connectors(lay: A.Layout, src: str, dst: str) -> list[A.Edge]:
    return [edge for edge in lay.edges if edge.src[0] == src and edge.dst[0] == dst]


def pick_edges(slide: Slide) -> tuple[list[A.Edge], list[A.Edge]]:
    """The slide's connectors and all the others, as copies that belong to the ALL flow. The others skip the watch block.

    check_slide has already made sure every named connector exists once.
    """
    lay = slide.layout
    chosen = [connectors(lay, src, dst)[0] for src, dst in slide.edges]
    on = [dataclasses.replace(e, flows=frozenset({A.ALL})) for e in chosen]
    off = [
        dataclasses.replace(e, flows=frozenset({A.ALL}))
        for e in lay.edges
        if e not in chosen and not {e.src[0], e.dst[0]} & hidden(lay)
    ]
    return on, off


# ---------------------------------------------------------------------------------------------------------------
# drawing


def draw_keyword(c: A.Canvas, x: int, y: int, word: Keyword, look: Look) -> None:
    inset = look.bar_inset
    c.add(f'<rect x="{x}" y="{y + inset}" width="{look.bar}" height="{word.height(look) - 2 * inset}" rx="2" fill="{A.ACCENT}"/>')
    text_x = x + look.bar + look.gap
    c.text(text_x, y + look.title_line / 2, word.title, look.title, A.ACCENT_TEXT, 700)
    for i, line in enumerate(word.sub):
        c.text(text_x, y + look.title_line + look.sub_line * (i + 0.5), line, look.sub, KW_SUB_COLOR, 400)


def draw_header(c: A.Canvas, slide: Slide) -> None:
    look = slide.look
    c.text(look.margin_x, look.head_y, slide.heading, look.head_size, A.INK, 700)
    if slide.caption:
        c.text(look.margin_x, look.caption_y, slide.caption, look.caption_size, A.GREY, 400)
    if look.tag_size:
        c.text(slide.layout.width - 36, look.head_y, HEADER_TAG, look.tag_size, A.GREY, 400, anchor="end")


def render(slide: Slide) -> str:
    lay = slide.layout
    skip = hidden(lay)
    lit = lit_frames(lay, slide.nodes)
    on_edges, off_edges = pick_edges(slide)
    ordered = sorted(((n, f) for n, f in lay.frames.items() if n not in skip), key=lambda kv: -kv[1].w * kv[1].h)
    c = A.Canvas()
    A.open_svg(c, lay, f"{A.FIGURE_NAME}：{slide.heading}")
    draw_header(c, slide)
    for name, frame in ordered:
        c.add(f'<g opacity="{FRAME_ON if name in lit else FRAME_OFF}">')
        A.draw_frame(c, frame, True)
        c.add("</g>")
    c.add(f'<g opacity="{GHOST}">')
    A.draw_axis(c, lay, A.ALL)
    for name, frame in ordered:
        if name not in lit:
            A.draw_frame_title(c, frame, True)
    for edge in off_edges:
        A.draw_edge(c, lay, edge, A.ALL)
    for name in lay.nodes:
        if name not in slide.nodes and name not in skip:
            A.draw_node(c, lay, name, A.ALL)
    c.add("</g>")
    for name, frame in ordered:
        if name in lit:
            A.draw_frame_title(c, frame, True)
    for edge in on_edges:
        A.draw_edge(c, lay, edge, A.ALL)
    for name in lay.nodes:
        if name in slide.nodes:
            A.draw_node(c, lay, name, A.ALL)
    for x, y, word in stack(slide.keywords, slide.look):
        draw_keyword(c, x, y, word, slide.look)
    c.add("</svg>")
    return "\n".join(c.parts) + "\n"


def write(slide: Slide, out: Path) -> None:
    (out / f"iot-{slide.key}.svg").write_text(render(slide), encoding="utf-8")
    print(f"wrote iot-{slide.key}.svg")


# ---------------------------------------------------------------------------------------------------------------
# layout checks


def check_slide(slide: Slide) -> list[str]:
    lay, look = slide.layout, slide.look
    problems = []
    for name in slide.nodes:
        if name not in lay.nodes:
            problems.append(f"{slide.key}: unknown component {name}")
        elif name in hidden(lay):
            problems.append(f"{slide.key}: {name} is in the block these slides leave out")
        elif A.overlaps(look.panel, lay.boxes[name], 6):
            problems.append(f"{slide.key}: {name} sits under the keyword column")
    lit = lit_frames(lay, frozenset(name for name in slide.nodes if name in lay.home))
    for src, dst in slide.edges:
        if len(connectors(lay, src, dst)) != 1:
            problems.append(f"{slide.key}: expected one connector {src}->{dst}, found {len(connectors(lay, src, dst))}")
        elif not any(end in slide.nodes or end in lit for end in (src, dst)):
            problems.append(f"{slide.key}: neither end of {src}->{dst} is lit")
    if not A.inside(look.panel, (0, 0, lay.width, lay.height)):
        problems.append(f"{slide.key}: the keyword column is outside the canvas")
    placed = stack(slide.keywords, look)
    bottom = placed[-1][1] + placed[-1][2].height(look)
    if bottom > look.panel[3] - look.pad_y:
        problems.append(f"{slide.key}: the keywords end at y={bottom}, below the column")
    for x, _, word in placed:
        if x + word.width(look) > look.panel[2] - look.pad_x:
            problems.append(f"{slide.key}: keyword {word.title!r} is wider than the column")
    return problems


def main() -> int:
    problems = A.check_layout(A.FULL)
    for slide in SLIDES:
        problems += check_slide(slide)
    if problems:
        print("layout problems:", *problems, sep="\n  ", file=sys.stderr)
        return 1
    out = Path(__file__).resolve().parent
    for slide in SLIDES:
        write(slide, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
