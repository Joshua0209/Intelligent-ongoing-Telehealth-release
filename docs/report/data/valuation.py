"""Costs quoted in the report: our data platform against Labfront, one participant's equipment, and the future work.

Every input is listed in the constants below; the ones marked "assumed" are ours and are not market data. The platform
comparison leaves the equipment out: Labfront does not sell environment sensors, and both options use the same watch.

    python3 docs/report/data/valuation.py      # writes valuation.json next to this file
"""
from __future__ import annotations

import json
import math
from pathlib import Path

# This term project, the yardstick for labour: hours estimated from the Git commit times ("effort" in results.json),
# work items are the rows of the Gantt chart
PROJECT = {"hours": 140, "work_items": 16, "weeks": 5}
HOURS_PER_ITEM = PROJECT["hours"] / PROJECT["work_items"]
HOURS_PER_WEEK = PROJECT["hours"] / PROJECT["weeks"]  # both members together
WEEKS_PER_MONTH = 365 / 12 / 7

ASSUMPTIONS = {
    "participants_per_study": 100,  # assumed; the two cited cohorts had 97 and 83 people
    "years": 3,  # assumed
    "discount_rate": 0.05,  # assumed
    "ntd_per_usd": 33.0,  # assumed
    "ntd_per_hour": 500,  # assumed
    "development_hours": PROJECT["hours"],  # the whole project, although the watch platform is only a part of it
    "maintenance_hours_per_month": 10,  # assumed, about one work item
    # labfront.com/pricing, 2026-12-25; both plans include 20 participants. A workspace is billed by its participants and
    # holds several projects (help.labfront.com/workspace-overview), so studies that share our platform share one plan too
    "labfront_included_participants": 20,
    "labfront_advanced_usd_per_year": 1250.0, "labfront_advanced_extra_participant_usd": 25.0,
    "labfront_basic_usd_per_year": 500.0, "labfront_basic_extra_participant_usd": 10.0,
    "labfront_developer_access_usd": 4000.0,  # "starting from", Advanced only; assumed to be paid once per workspace
    "aws_usd_per_day": 5.8,  # measured 2026-12-14 to 2026-12-20
    "token_secret_usd_per_participant_month": 0.40,  # Secrets Manager list price, one Garmin token each
}
# The MQ-7 and the microphone are what we paid; the rest are iCShop prices of 2026-12-25 (product ids in results.json).
# No wiring, enclosure, power bank or watch.
PARTS_NTD = {
    "current": {"Raspberry Pi 4 4GB": 3980, "Arduino UNO R3": 819, "DHT22": 260, "GP2Y1014AU0F": 135, "MQ-7": 60,
                "Grove light sensor": 100, "MAX4466 microphone": 80, "power supply": 330, "microSD 64GB": 475},
    "second_version": {"ESP32-DevKitC": 207, "SHT41 module": 200, "PMS5003 with adapter": 599, "GY-30 (BH1750)": 37, "MQ-7": 60,
                       "MAX4466 microphone": 80, "power supply": 330, "microSD module": 38, "microSD 8GB": 319},
}
BOUGHT = ("MQ-7", "MAX4466 microphone")  # the course lent the other parts of a set
SETS = 2  # built in this project, one watch each
WATCH_NTD = 4690  # Garmin Vivosmart 5, garmin.com.tw, 2026-12-27; lent by the mentor
POWER_BANK_NTD = 799  # 20,000 mAh, PChome 24h product DYAO44-A900GLHT5, 2026-12-26
REFERENCE_MONITOR_NTD = 7590  # AirGradient ONE, US$230, 2026-12-25
NO2_SENSOR_NTD = 10_000  # assumed: ppb-level sensor with its front-end board (Alphasense NO2-B43F and ISB, listed at US$250 to 300)

# Future work, scaled from this project: a work item costs HOURS_PER_ITEM, and building and installing two sets counts as
# one ("兩組實機運作" in the Gantt chart). While the devices collect data, the calendar moves on without work items; the
# stages with participants also pay for the cloud and its maintenance.
STAGES = {
    "sensors": {"items": 5, "collect_weeks": 1, "equipment_ntd": SETS * (REFERENCE_MONITOR_NTD + NO2_SENSOR_NTD)},
    "watch_over_bluetooth": {"items": 4},
    "trial_10_people": {"items": 3, "new_sets": 10, "collect_weeks": 4, "with_participants": True},
    "personal_environment_test_20_people": {"items": 4, "new_sets": 10, "collect_weeks": 10 * WEEKS_PER_MONTH, "with_participants": True},
}
HARDWARE_REVISION = {"items": 5, "collect_weeks": 1, "equipment_ntd": SETS * sum(PARTS_NTD["second_version"].values())}


def costs(studies: int, a: dict, plan: str = "advanced") -> tuple[list[float], list[float]]:
    """What buying and building cost in NT$ when `studies` studies share one platform; index 0 is now, then one per year."""
    people = studies * a["participants_per_study"]
    extra = people - a["labfront_included_participants"]
    subscription = a[f"labfront_{plan}_usd_per_year"] + extra * a[f"labfront_{plan}_extra_participant_usd"]
    access = 0.0 if plan == "basic" else a["labfront_developer_access_usd"]
    platform = a["aws_usd_per_day"] * 365 + people * a["token_secret_usd_per_participant_month"] * 12
    labour = a["maintenance_hours_per_month"] * 12 * a["ntd_per_hour"]
    buy = [0.0] + [(subscription + (access if year == 0 else 0)) * a["ntd_per_usd"] for year in range(a["years"])]
    build = [float(a["development_hours"] * a["ntd_per_hour"])] + [platform * a["ntd_per_usd"] + labour] * a["years"]
    return buy, build


def present_value(flows: list[float], rate: float) -> float:
    return sum(flow / (1 + rate) ** year for year, flow in enumerate(flows))


def payback_years(saving: list[float]) -> float | None:
    """Undiscounted, with each year's saving spread evenly over the year; None when the years end in a loss."""
    if sum(saving) < 0:
        return None
    balance = saving[0]
    for year, flow in enumerate(saving[1:]):
        if balance + flow >= 0:
            return year + -balance / flow
        balance += flow
    return None


def case(studies: int, changes: dict | None = None, **options) -> dict:
    a = ASSUMPTIONS | (changes or {})
    buy, build = costs(studies, a, **options)
    bought, built = present_value(buy, a["discount_rate"]), present_value(build, a["discount_rate"])
    back = payback_years([x - y for x, y in zip(buy, build)])
    return {"buy_ntd": round(bought), "build_ntd": round(built), "npv_ntd": round(bought - built),
            "payback_years": None if back is None else round(back, 2)}


def break_even(studies: int) -> dict:
    """The value each labour input can rise to, one at a time, before `studies` studies stop saving money."""
    a = ASSUMPTIONS
    npv = case(studies)["npv_ntd"]
    months = present_value([0.0] + [12.0] * a["years"], a["discount_rate"])  # discounted months of maintenance
    return {"development_hours": round(a["development_hours"] + npv / a["ntd_per_hour"]),
            "maintenance_hours_per_month": round(a["maintenance_hours_per_month"] + npv / (a["ntd_per_hour"] * months), 1),
            "ntd_per_hour": round(a["ntd_per_hour"] + npv / (a["development_hours"] + a["maintenance_hours_per_month"] * months))}


def hardware() -> dict:
    per_set = {name: sum(parts.values()) for name, parts in PARTS_NTD.items()}
    bought = sum(PARTS_NTD["current"][part] for part in BOUGHT)
    research = per_set["current"] + POWER_BANK_NTD
    return {"parts_ntd": PARTS_NTD, "per_set_ntd": per_set,
            "this_project_ntd": {"bought": SETS * bought, "lent_by_the_course": SETS * (per_set["current"] - bought),
                                 "watches_lent_by_the_mentor": SETS * WATCH_NTD},
            "per_participant_ntd": {"study_that_owns_watches": research, "customer_without_watches": research + WATCH_NTD}}


def stage(items: int, new_sets: int = 0, collect_weeks: float = 0, with_participants: bool = False, equipment_ntd: int = 0) -> dict:
    work_items = items + new_sets // SETS
    work = work_items * HOURS_PER_ITEM
    weeks = math.ceil(work / HOURS_PER_WEEK + collect_weeks)
    months = math.ceil(weeks / WEEKS_PER_MONTH) if with_participants else 0
    equipment, cloud = equipment_ntd + new_sets * wearable_set(), round(months * cloud_month())
    return {"weeks": weeks, "cloud_months": months, "equipment_ntd": equipment, "cloud_ntd": cloud,
            "equipment_and_cloud_ntd": equipment + cloud, "work_items": work_items,
            "hours": round(work + months * ASSUMPTIONS["maintenance_hours_per_month"])}


def wearable_set() -> int:
    return sum(PARTS_NTD["current"].values()) + POWER_BANK_NTD + NO2_SENSOR_NTD


def cloud_month() -> float:
    return ASSUMPTIONS["aws_usd_per_day"] * 365 / 12 * ASSUMPTIONS["ntd_per_usd"]


def future_work() -> dict:
    """Equipment and cloud in NT$ and labour in hours, kept apart; the research team already owns the watches."""
    stages = {name: stage(**inputs) for name, inputs in STAGES.items()}
    hours = sum(row["hours"] for row in stages.values())
    return {"project": PROJECT, "hours_per_item": HOURS_PER_ITEM, "hours_per_week": HOURS_PER_WEEK,
            "wearable_set_ntd": wearable_set(), "cloud_month_ntd": round(cloud_month()), "stages": stages,
            "equipment_and_cloud_ntd": sum(row["equipment_and_cloud_ntd"] for row in stages.values()),
            "hours": hours, "times_this_project": round(hours / PROJECT["hours"], 2),
            "hardware_revision": stage(**HARDWARE_REVISION)}


def main() -> None:
    a = ASSUMPTIONS
    fixed = a["aws_usd_per_day"] * 365 / 12
    result = {
        "assumptions": a,
        "programmatic_access": {str(k): case(k) for k in (1, 2, 3)},
        "manual_download_basic_plan": {str(k): case(k, plan="basic") for k in (2, 8, 9)},
        "break_even_2_studies": break_even(2),
        "cloud_usd_per_device_month": {str(n): round(fixed / n + a["token_secret_usd_per_participant_month"], 2) for n in (40, 500)},
        "hardware": hardware(),
        "future_work": future_work(),
    }
    path = Path(__file__).with_name("valuation.json")
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "assumptions"}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
