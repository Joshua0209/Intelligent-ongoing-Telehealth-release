"""Release checks and the Markdown rendering of the aggregate summary (no hourly rows, no timestamps)."""
from __future__ import annotations

import re

from . import agreement as ag
from . import station

TOP_LEVEL_KEYS = {"protocol_version", "status", "exploratory", "window", "devices", "stations", "station_spread",
                  "primary_cells_released", "primary_cells_total", "cells"}
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
CELL_KEYS = {"device", "variable", "reference", "window", "primary", "n", "days", "bias", "median_diff", "sd_diff",
             "loa_low", "loa_high", "mae", "rmse", "pearson_r", "spearman_rho", "slope", "intercept",
             "share_within_tight", "share_within_loose", "share_beyond_far", "thresholds", "ci", "bands",
             "daily_range", "withheld"}
MAX_INTEGER = 10 ** 9  # epoch seconds and counts of samples are far above any aggregate here
MAX_LIST = 2  # outside `cells`, the only lists are bootstrap intervals
VARIABLE_LABEL = {"temp_c": "溫度（°C）", "rh_pct": "相對溼度（%RH）", "dew_point_c": "露點（°C）"}
BAND_LABEL = {"night": "夜間 22-06", "morning": "上午 06-10", "midday": "中午 10-16", "evening": "傍晚 16-22"}
WINDOW_LABEL = {"primary": "primary", "s1": "S1", "s2": "S2"}


def _strings(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)
    elif isinstance(node, str):
        yield node


def _assert_shape(node, inside_cells: bool = False) -> None:
    """No large integers (epochs, raw counts) and no arrays beyond bootstrap intervals."""
    if isinstance(node, dict):
        for key, value in node.items():
            _assert_shape(value, inside_cells=key == "cells")
    elif isinstance(node, list):
        if not inside_cells and len(node) > MAX_LIST:
            raise ValueError("Summary carries an array")
        for value in node:
            _assert_shape(value)
    elif isinstance(node, int) and not isinstance(node, bool) and abs(node) >= MAX_INTEGER:
        raise ValueError("Summary carries a large integer")


def _assert_gates(summary: dict) -> None:
    for cell in summary["cells"]:
        extra = set(cell) - CELL_KEYS
        if extra:
            raise ValueError(f"Unexpected cell keys: {sorted(extra)}")
        if "withheld" in cell:
            continue
        if cell["n"] < ag.MIN_PAIRS:
            raise ValueError("A released cell is below the pair gate")
        for band in cell["bands"].values():
            if "withheld" not in band and band["n"] < ag.MIN_BAND_PAIRS:
                raise ValueError("A released band is below the band gate")
        if cell["ci"]["days"] < ag.MIN_CI_DAYS and any(cell["ci"].get(k) for k in ("bias", "mae", "rmse", "pearson_r")):
            raise ValueError("A released interval rests on too few days")
        daily = cell.get("daily_range")
        if daily and "withheld" not in daily and daily["days"] < ag.MIN_RANGE_DAYS:
            raise ValueError("A released daily range rests on too few days")
    for item in (summary.get("station_spread") or {}).values():
        for entry in (*item["versus_primary"].values(), item["across"]):
            if "withheld" not in entry and entry["n"] < ag.MIN_PAIRS:
                raise ValueError("A released station spread is below the pair gate")


def assert_publishable(summary: dict) -> None:
    """Refuse anything that is not a complete, gated aggregate."""
    if summary.get("status") != "complete" or summary.get("exploratory"):
        raise ValueError("Only a complete, non-exploratory run can be published")
    extra = set(summary) - TOP_LEVEL_KEYS
    if extra:
        raise ValueError(f"Unexpected summary keys: {sorted(extra)}")
    if any(_TIMESTAMP.search(text) for text in _strings(summary)):
        raise ValueError("Summary carries a timestamp")
    _assert_shape(summary)
    _assert_gates(summary)


def _f(value, digits: int = 2) -> str:
    return "NA" if value is None else f"{value:.{digits}f}"


def _ci(interval, digits: int = 2) -> str:
    return "" if not interval else f" [{_f(interval[0], digits)}, {_f(interval[1], digits)}]"


def _pct(value) -> str:
    return "NA" if value is None else f"{100 * value:.0f}%"


def _cells(summary: dict, **match) -> list[dict]:
    return [c for c in summary["cells"] if all(c.get(k) == v for k, v in match.items())]


def _primary_table(summary: dict) -> list[str]:
    lines = ["| 裝置 | 變數 | n（天） | 偏差 | MAE | RMSE | 95% 一致界線 | Pearson r | 範圍內 tight / loose | 超過 far |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for cell in _cells(summary, primary=True):
        label = VARIABLE_LABEL[cell["variable"]]
        if "withheld" in cell:
            lines.append(f"| {cell['device']} | {label} | {cell['n']} | 隱匿（{cell['withheld']}） | | | | | | |")
            continue
        ci, th = cell["ci"], cell["thresholds"]
        lines.append(
            f"| {cell['device']} | {label} | {cell['n']}（{cell['days']}） | {_f(cell['bias'])}{_ci(ci['bias'])} "
            f"| {_f(cell['mae'])}{_ci(ci['mae'])} | {_f(cell['rmse'])}{_ci(ci['rmse'])} "
            f"| {_f(cell['loa_low'])} 至 {_f(cell['loa_high'])} | {_f(cell['pearson_r'])}{_ci(ci['pearson_r'])} "
            f"| {_pct(cell['share_within_tight'])}（≤{th['tight']:g}）/ {_pct(cell['share_within_loose'])}（≤{th['loose']:g}） "
            f"| {_pct(cell['share_beyond_far'])}（>{th['far']:g}） |")
    return lines


def _band_table(summary: dict) -> list[str]:
    lines = ["| 裝置 | 變數 | " + " | ".join(BAND_LABEL.values()) + " |", "|---|---|" + "---|" * len(BAND_LABEL)]
    for cell in _cells(summary, primary=True):
        if "withheld" in cell:
            continue
        parts = []
        for band in BAND_LABEL:
            item = cell["bands"][band]
            parts.append("隱匿" if "withheld" in item else f"{_f(item['bias'])} / {_f(item['mae'])}（{item['n']}）")
        lines.append(f"| {cell['device']} | {VARIABLE_LABEL[cell['variable']]} | " + " | ".join(parts) + " |")
    return lines


def _sensitivity_tables(summary: dict) -> list[str]:
    lines: list[str] = []
    references = list(dict.fromkeys(c["reference"] for c in summary["cells"]))
    for device in summary["devices"]:
        for variable, label in VARIABLE_LABEL.items():
            lines += [f"**{device}，{label}**（偏差 / MAE，括號為 n）", "",
                      "| 參考站 | " + " | ".join(WINDOW_LABEL.values()) + " |", "|---|" + "---|" * len(WINDOW_LABEL)]
            for reference in references:
                parts = []
                for window in WINDOW_LABEL:
                    found = _cells(summary, device=device, variable=variable, reference=reference, window=window)
                    cell = found[0] if found else None
                    parts.append("無" if cell is None else "隱匿" if "withheld" in cell
                                 else f"{_f(cell['bias'])} / {_f(cell['mae'])}（{cell['n']}）")
                lines.append(f"| {reference} | " + " | ".join(parts) + " |")
            lines.append("")
    return lines


def _range_table(summary: dict) -> list[str]:
    lines = ["| 裝置 | 參考站 | 日內範圍中位數（感測器 / 測站） | 範圍比值中位數 |", "|---|---|---|---|"]
    for cell in _cells(summary, variable="temp_c", window="primary"):
        if "withheld" in cell:
            continue
        rng = cell["daily_range"]
        amp = ("隱匿" if "withheld" in rng else f"{_f(rng['sensor_range_median'])} / {_f(rng['station_range_median'])}")
        ratio = "隱匿" if "withheld" in rng else _f(rng["range_ratio_median"])
        lines.append(f"| {cell['device']} | {cell['reference']} | {amp} | {ratio} |")
    return lines


def _spread_table(summary: dict) -> list[str]:
    spread = summary.get("station_spread")
    if not spread:
        return ["（主要參考站未通過品質門檻，沒有站間離散。）"]
    lines = ["| 變數 | 對 466920 的逐時絕對差（中位數 / 第 90 百分位） | 站間範圍（中位數 / 第 90 百分位） |", "|---|---|---|"]
    for variable, item in spread.items():
        versus = "；".join(f"{sid}：{_f(v.get('median_abs'))} / {_f(v.get('p90_abs'))}"
                           for sid, v in item["versus_primary"].items())
        across = item["across"]
        tail = "隱匿" if "withheld" in across else f"{_f(across['median_range'])} / {_f(across['p90_range'])}"
        lines.append(f"| {VARIABLE_LABEL[variable]} | {versus} | {tail} |")
    return lines


def render(summary: dict) -> str:
    """The published report: numbers only, plus the fixed reading cautions from PROTOCOL.md."""
    window = summary["window"]
    withheld = sum("withheld" in c for c in summary["cells"])
    stations = "；".join(f"{sid} 溫度有效 {_pct(v['valid_temp_share'])}、溼度有效 {_pct(v['valid_rh_share'])}"
                         + ("" if v["used"] else "（未達門檻，未使用）") for sid, v in summary["stations"].items())
    notes = "；".join(f"{d}：primary 溫度 {v['primary_temp_hours']} 小時有值、過密小時 {v['burst_hours']}"
                      for d, v in summary["devices"].items())
    lines = [
        "# Track A 感測器與氣象署測站的差異：報告", "",
        f"> 由 `run.py publish` 依通過揭露檢查的聚合摘要產生（protocol v{summary['protocol_version']}，"
        "[PROTOCOL.md](../PROTOCOL.md)）。差異 = 感測器 − 測站，正值表示感測器較高。",
        f"> 評估窗：{window['first_day']} 至 {window['last_day']}（UTC+8），{window['stamps']} 個測站時間戳；"
        f"主要參考站 {station.PRIMARY_STATION}。", "",
        f"- 參考站品質：{stations}。", f"- 感測器：{notes}。",
        f"- 主要格 {summary['primary_cells_released']} / {summary['primary_cells_total']} 通過揭露門檻；"
        f"全部 {len(summary['cells'])} 格中 {withheld} 格隱匿。", "",
        "## 主要結果（466920，primary 視窗）", "",
        "區間為日區塊 bootstrap 的 95% 百分位區間，天數少所以粗略；不是假設檢定。", "", *_primary_table(summary), "",
        "## 時段（偏差 / MAE，括號為 n）", "", *_band_table(summary), "",
        "## 日內振幅（溫度，primary 視窗）", "", *_range_table(summary), "",
        "## 測站之間的離散（尺度參考）", "", *_spread_table(summary), "",
        "## 參考站與視窗的敏感度", "", *_sensitivity_tables(summary),
        "## 讀法與限制", "",
        "- 這是感測器與測站讀值的差異，不是感測器的準確度：沒有同地的參考儀器，擺放位置（室內外、遮蔭）、與測站的距離、自熱與時間對位都混在其中。",
        "- 露點把「溫度不同」和「水氣不同」分開：室內被加熱的空氣，溫度偏高、相對溼度偏低，露點仍會接近戶外。",
        "- 時間對位：感測器取以測站時間戳為中心 ±5 分鐘的短窗；兩邊同為 UTC+8、感測器時鐘已同步，對位誤差預期至多約 1 分鐘，所以不做延遲掃描。",
        "- DHT22 標稱約 ±0.5 °C、±2 至 5 %RH，只當量級參考；超出不等於感測器壞了。",
        "- 評估窗只有 7 個報表日，`uno-002` 更少；區間粗略，沒有據此校正任何資料。", ""]
    return "\n".join(lines)
