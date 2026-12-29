# Experiment Protocol: `<Experiment Title>`

> **Status**: Draft / Frozen (`YYYY-MM-DD`) — must be frozen before running evaluation.
> Comply with [AGENTS.md](../AGENTS.md).

## 1. Research Question & Scope
- Primary question:
- Non-goals (what this experiment does NOT claim, e.g., clinical utility, causal effect):

## 2. Data, Units & Calendar Windows
- Input sources (and SHA-256 if snapshot):
- Analysis unit & missingness rules:
- Outcome / target definition (no same-day/future leakage):

## 3. Chronological Splits & Information Boundary
- Train / Validation / Evaluation boundaries:
- Refit policy (train-only vs. train+val after hyperparameter lock):
- Known limitations (e.g., forecast proxy lag, device sync delay, non-independent dates/stations):

## 4. Models, Baselines & Evaluation Metrics
- Matched baselines (evaluated on identical keys):
- Candidate models & fixed hyperparameter search space:
- Primary & secondary metrics:
- Uncertainty & disclosure rules (e.g., block bootstrap, minimum contributor gate):
- Fixed seeds, thread counts and complete run matrix (including failed configurations):

## 5. Failure / Stop Conditions
- Conditions under which results are reported as `withheld`, `inconclusive`, or `failed` (never silently dropped):
- No overwriting existing run directories, manifests or results.
- Any post-evaluation change requires a new protocol version and an explicit exploratory label.

## 6. Run Identity & Provenance
- Protocol version and freeze commit/hash:
- Unique run ID and `.private/<experiment_name>/<run_id>/` destination:
- Manifest: checkout SHA, dirty/source SHA-256, input/snapshot SHA-256, Python/package versions, seeds, splits and status:
- Lifecycle: create exclusively before computation; record `complete`, `failed` or `withheld` without erasing prior attempts:
- Public release: independently reviewed aggregates only; record each withheld linked group and its reason:
