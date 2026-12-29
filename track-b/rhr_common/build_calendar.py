"""One-off builder of ``calendar_tw.json`` from the official DGPA office calendar CSVs (public data).

``python -m rhr_common.build_calendar DIR`` expects ``DIR/<year>.csv`` for 2019-2024 (columns: date
``YYYYMMDD``, weekday, 0/2 holiday flag, remark) downloaded from the URLs recorded in the JSON. The typhoon list is the
transcription of the Taipei City Department of Personnel table (listed below, not scraped).
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pandas as pd

YEARS = range(2019, 2025)
ADMIN_REMARKS = {"調整上班", "補行上班"}
# Taipei City whole-day "停止上班及上課" dates, https://dop.gov.taipei/cp.aspx?n=EFE42F770DFD63FB (read 2026-12-19).
TYPHOON_DAYS = ["2019-08-09", "2019-09-30", "2021-09-12", "2023-08-03", "2024-07-24", "2024-07-25", "2024-10-02",
                "2024-10-03", "2024-10-31"]
SOURCES = {
    "office_calendar": "https://data.gov.tw/dataset/14718 (DGPA 中華民國政府行政機關辦公日曆表, CSV per year 108-113)",
    "typhoon": "https://dop.gov.taipei/cp.aspx?n=EFE42F770DFD63FB (臺北市政府人事處 歷次天然災害停班停課訊息)",
}


def build(directory: Path) -> dict:
    off, holidays, makeup, lny = [], [], [], []
    for year in YEARS:
        rows = list(csv.reader((directory / f"{year}.csv").open(encoding="utf-8-sig")))[1:]
        frame = pd.DataFrame(rows, columns=["date", "week", "flag", "remark"])
        frame["date"] = pd.to_datetime(frame["date"], format="%Y%m%d")
        if len(frame) != (366 if year % 4 == 0 else 365) or frame["date"].dt.year.nunique() != 1:
            raise ValueError(f"incomplete calendar for {year}")
        weekend = frame["date"].dt.day_of_week >= 5
        is_off = frame["flag"] == "2"
        off += frame.loc[is_off, "date"].dt.strftime("%Y-%m-%d").tolist()
        named = is_off & (frame["remark"] != "") & ~frame["remark"].isin(ADMIN_REMARKS)
        holidays += frame.loc[named, "date"].dt.strftime("%Y-%m-%d").tolist()
        makeup += frame.loc[weekend & ~is_off, "date"].dt.strftime("%Y-%m-%d").tolist()
        eve = frame.index[frame["remark"] == "農曆除夕"]
        if len(eve) != 1:
            raise ValueError(f"no unique 除夕 in {year}")
        lny.append(frame.loc[eve[0] + 1, "date"].strftime("%Y-%m-%d"))
    return {"sources": SOURCES, "range": ["2019-01-01", "2024-12-31"],
            "definitions": {"off_days": "flag 2 (public holiday, bridge/make-up leave, weekend)",
                            "holidays": "off days carrying a holiday remark (named holiday, 補假, 調整放假, 放假)",
                            "makeup_workdays": "Saturday/Sunday with flag 0",
                            "lny_days": "農曆初一 = day after the 農曆除夕 remark",
                            "typhoon": "Taipei City whole-day 停止上班及上課 (including weekend days); 2021-09-12 is listed "
                                       "by the source as 已達停止上班及上課標準"},
            "off_days": off, "holidays": holidays, "makeup_workdays": makeup, "lny_days": lny,
            "typhoon": {"available": True, "dates": TYPHOON_DAYS}}


def main(argv=None) -> int:
    directory = Path((argv or sys.argv[1:])[0])
    out = Path(__file__).resolve().parent / "calendar_tw.json"
    out.write_text(json.dumps(build(directory), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
