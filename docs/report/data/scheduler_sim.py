"""Host simulation of the firmware sampling loop (track-a/firmware/src/main.cpp, loop()).

Question: how many extra samples follow if ``lastSlotMs`` is ever ahead of ``millis()``, and does a resync guard stop it?
All arithmetic is unsigned 32 bit, as on the UNO. Starting from ``lastSlotMs`` already ahead, this reproduces the size of
the two long bursts seen in production.

    python3 docs/report/data/scheduler_sim.py      # writes scheduler_sim.json next to this file
"""
import json
from pathlib import Path

WORD = 1 << 32
INTERVAL_MS = 5000
SAMPLE_MS = 141  # one printSample() at 115200 baud, from the observed 7.1 samples per second
OBSERVED = [884_172, 884_057]  # production, uno-01, 2026-12-14 and 2026-12-17


def burst(ahead_ms: int, resync: bool) -> int:
    """Samples sent back to back before the loop waits for a slot again."""
    now, last, samples = 1_000_000, (1_000_000 + ahead_ms) % WORD, 0
    while (now - last) % WORD >= INTERVAL_MS:
        lag = (now - last) % WORD
        last = now if resync and lag >= 2 * INTERVAL_MS else (last + INTERVAL_MS) % WORD
        now = (now + SAMPLE_MS) % WORD
        samples += 1
    return samples


def main() -> None:
    cases = {str(ahead): {"deployed_firmware": burst(ahead, False), "with_resync_guard": burst(ahead, True)}
             for ahead in (1, 141, 5000)}
    result = {"interval_ms": INTERVAL_MS, "sample_ms": SAMPLE_MS, "observed_burst_samples": OBSERVED,
              "samples_by_ms_ahead": cases,
              "hours_of_burst": round(cases["1"]["deployed_firmware"] * SAMPLE_MS / 3.6e6, 1)}
    path = Path(__file__).with_name("scheduler_sim.json")
    path.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
