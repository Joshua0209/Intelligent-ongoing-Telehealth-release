# Copied from terra (2026-12-27) for the report ZIP. It needs the project's private research environment (the
# experiments package and eval-001's distributions.npz), so it documents the procedure and is not runnable from the ZIP.
# The paths below are the ones on terra; its output there is results.json, kept here as d1_vs_b2.json.
# Since copying, only imports and one statement pair were split onto separate lines (lint). The packages have since moved in
# the repository (experiments.rhr_distribution -> rhr_distribution, rhr_model_compare.boot -> rhr_common.inference); the
# imports and paths stay as they were run.
"""Paired 28-day date-block bootstrap of RPS, D1 minus B2, 2000 reps, from eval-001 distributions.npz (read-only).

Reuses the pipeline: scoring.rps_rows, evaluate.RowLossBootstrap (compare -> on.interval / on.two_sided_p), boot.holm,
study.rng_for. Seed: Settings.seed=20261221 with tag "primary" (the same 2000 resamples as the pre-registered D_best vs B2
test; paired across tests). Descriptive check uses tag "secondary" with 300 reps.
"""
import json
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, "/home/WillFu/iot-short5-20261223")
from experiments.rhr_distribution import design, evaluate, scoring, study
from experiments.rhr_model_compare import boot

RUN = "/home/WillFu/iot-short5-20261223/experiments/rhr_distribution_short/.private/runs/eval-001/"
OUT = "/home/WillFu/iot-short5-20261223/experiments/rhr_distribution_short/.private/analysis/d1-vs-b2-001/"
settings = design.Settings()
ev = json.load(open(RUN + "evaluation.json"))
z = np.load(RUN + "distributions.npz")
thr = ev["retained_thresholds"]
obs = z["observed_class"]
pid = z["participant_id"]
origin = pd.Timestamp(design.SPLITS["train"][0])
best = ev["d_best"]
loss = {m: scoring.rps_rows(z["proba_" + m].astype(np.float64), obs, thr) for m in ("B2", "D1", best)}
bs = evaluate.RowLossBootstrap(pd.Series(pd.to_datetime(z["date"])), origin)
c2000 = bs.counts(settings.primary_reps, study.rng_for(settings, "primary"))
c300 = bs.counts(settings.secondary_reps, study.rng_for(settings, "secondary"))

def close(a, b, tol=1e-9):
    return bool(abs(a - b) <= tol)

def check(mine, stored):
    return {"mine": mine, "stored": stored, "delta_diff": mine["delta"] - stored["delta"],
            "delta_ok": close(mine["delta"], stored["delta"]),
            "ci_ok": all(close(a, b) for a, b in zip(mine["ci95_date_block"], stored["ci95_date_block"])),
            "p_ok": close(mine["p"], stored["p"])}

prim = ev["primary"]["rps: D_best vs B2"]
chk = {"primary_D3_vs_B2_2000": check(bs.compare(loss[best], loss["B2"], c2000), prim),
       "descriptive_D1_vs_B2_300": check(bs.compare(loss["D1"], loss["B2"], c300), ev["descriptive"]["rps: D1 vs B2"])}
ok = all(v["delta_ok"] and v["ci_ok"] and v["p_ok"] for v in chk.values())
out = {"sanity_checks": chk, "sanity_passed": ok, "seed": settings.seed, "rng_tags": {"2000": "primary", "300": "secondary"},
       "block_days": 28, "origin": str(origin.date()), "thresholds": thr, "rows": int(len(obs))}
if ok:
    res = bs.compare(loss["D1"], loss["B2"], c2000)
    res["B2_mean_rps"], res["D1_mean_rps"] = float(loss["B2"].mean()), float(loss["D1"].mean())
    df = pd.DataFrame({"p": pid, "d1": loss["D1"], "b2": loss["B2"]}).groupby("p").mean()
    res["people"] = int(len(df))
    res["people_D1_lower"] = int((df.d1 < df.b2).sum())
    others = {k: v["p"] for k, v in ev["primary"].items() if k != "rps: D_best vs B2"}
    f5 = {"rps: D1 vs B2": res["p"], **others}
    f6 = {"rps: D3 vs B2": prim["p"], "rps: D1 vs B2": res["p"], **others}
    out["D1_vs_B2_2000"] = res
    out["holm5_D1_in_place_of_D3"] = dict(zip(f5, boot.holm(list(f5.values()))))
    out["holm6_D3_and_D1"] = dict(zip(f6, boot.holm(list(f6.values()))))
    out["raw_p_inputs"] = {"five": f5, "six": f6}
json.dump(out, open(OUT + "results.json", "w"), indent=1)
print(json.dumps(out, indent=1))
