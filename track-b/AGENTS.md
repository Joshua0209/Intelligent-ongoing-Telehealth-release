# Repository & Experimentation Rules for All Agents

> Applies to every AI agent and contributor working in `Intelligent-ongoing-Telehealth`.
> Core project scope and privacy principles are defined in [docs/shared.md](../docs/shared.md) and [docs/ci.md](../docs/ci.md).

## 1. Data, Privacy, and Security Red Lines (Non-Negotiable)

1. **Never commit, upload, or publish restricted data or private outputs**:
   - `IOT/` holds authorized wearable/environmental data and is permanently excluded from Git. Agents do not read raw `IOT/` rows directly; only authorized experiment runners read it (locally or on Terra), and raw rows never appear in stdout.
   - `.private/` (at repo root or inside any experiment directory) holds private outputs, participant-level plots, unredacted health summaries, and local manifests. These are agent-generated artifacts: **agents MAY read them locally** to analyze results, but must never move `.private/` artifacts into tracked directories or `docs/`, never commit or push them, and must not copy participant-level values or unvetted numbers into tracked files. The only requirement is that `.private/` never leaves the machine (it stays Git-ignored).
2. **Never commit prohibited file types**:
   - `tools/ci/check_paths.py` rejects `.csv`, `.parquet`, `.db`, `.sqlite`, `.key`, `.pem`, `.p12`, `.pfx`, `.env` (non-template), and `IOT/`.
   - Store structured tabular summaries in `.json` or Markdown tables, not `.csv`.
3. **Disclosure gates & privacy thresholds**:
   - Never expose participant IDs, exact residential station mappings, personal timelines, or unvetted small-cell counts in tracked reports or stdout.
   - If a disclosure gate fails (e.g., distinct-contributor threshold), withhold the entire linked group and record the withholding reason explicitly; never work around or relax the gate.
4. **Output path guards**:
   - Every script writing sensitive or intermediate outputs must restrict permissions (`os.umask(0o077)` / `0o700` dirs) and assert that output paths stay inside `.private/`.

## 2. Track B Experimentation Protocol (Strict Scientific Discipline)

All Track B research experiments live under [track-b/](README.md) (see [track-b/_template/](_template/README.md) for new work).

1. **Protocol Before Code (No P-hacking / No HARKing)**
   - Before running data experiments, freeze `PROTOCOL.md` specifying: research question, exact cohort/data scope, chronological splits, baselines, primary metrics, and failure/stop conditions.
   - Do not change outcome definitions, thresholds, K, splits, or feature sets after inspecting evaluation results. Any post-hoc change must be registered as a new version or clearly labeled as exploratory/post-hoc sensitivity.
2. **Zero Temporal & Information Leakage**
   - Always use strict chronological splits (`train` -> `validation` -> `evaluation/test`) aligned by label-end date.
   - Imputation, scaling, robust IQR, PCA, feature selection, and hyperparameter tuning must fit **only** on `train` (or explicitly documented `train + validation` refit).
   - Never mix `observed` future values, unverified forecast issuance times, or synthetic UI labels into model evaluation. Clearly distinguish:
     - *Association* vs. *Prediction* vs. *Causal inference*
     - *Oracle observed-environment replay* vs. *Archived live forecast*
     - *Chronological development backtest* vs. *Untouched external holdout*
3. **Strong Baselines & Honest Reporting**
   - Every prediction or clustering claim must be compared against simple matched baselines on identical test keys (e.g., persistence, rolling personal median/mean, mean reversion, continuous single-regime null, single-prototype).
   - Report failures, non-convergence, incomplete intervals, and withheld gates transparently. Never cherry-pick successful seeds, participants, or resamples.
4. **Reproducibility & Immutable Manifests**
   - Pin thread counts (`OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, `MKL_NUM_THREADS=1`) and random seeds.
   - Write an immutable `manifest.json` inside `.private/` recording: git commit SHA, script SHA-256, input/snapshot SHA-256, Python & package versions, split dates, seeds, and `status` (`complete`, `failed`, `withheld`).
   - Entry points must refuse to silently overwrite existing manifests/results.

## 3. Repository Structure & Engineering Hygiene

1. **Directory layout**:
   - `track-a/{firmware,edge,cloud}`: Track A hardware/edge/cloud implementation.
   - `track-b/rhr_common/`: Helpers used by two or more experiments, with their synthetic tests. An experiment reuses another experiment's study code only on purpose and says so in its README.
   - `track-b/<experiment_name>/`: Self-contained experiment modules (`README.md`, `PROTOCOL.md`, `VALIDATION.md`, code, synthetic tests).
   - `docs/`: Top-level shared, CI, Track A, and Track B reference docs (`docs/track-b/`). Keep experiment-specific design drafts inside `track-b/<name>/`.
2. **Synthetic Tests Required (No `IOT/` Dependency)**:
   - Every experiment module must include deterministic tests (`test_*.py` or `--self-test`) verifying calendar windows, leakage prevention, missingness/boundary rules, numerical gradients/likelihoods, and privacy gates without reading `IOT/`.
3. **Mandatory Pre-Commit Checks**:
   - Update the central experiment ledger in [track-b/README.md](README.md) whenever adding or concluding an experiment.
   - Run before committing:
     - `python3 tools/ci/check_paths.py --all` (or `--base origin/main`)
     - `python3 tools/ci/check_links.py`
     - `ruff check .` (must comply with [ruff.toml](../ruff.toml))
     - Relevant unit tests (`pytest` / `unittest`).
