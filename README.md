# regressor

[![tests](https://github.com/SeeThisDiva/regressor/actions/workflows/tests.yml/badge.svg)](https://github.com/SeeThisDiva/regressor/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)](LICENSE)

**A noise-characterization and regression-detection framework that cuts CI performance false positives without masking real slowdowns.**

Commit-by-commit benchmarks on shared runners and even pinned CPUs routinely cry wolf. `regressor` separates genuine code-path slowdowns from host drift and compiler layout noise by combining process-level rank statistics (Mann-Whitney U + Hodges-Lehmann on per-process medians, avoiding the pooled-iterations fallacy), dynamic $3\times\text{CV}$ and null-calibrated layout-floor gates, calibrated E-Divisive change-point permutation tests (`37.3% -> 4.3%` pure-noise FPR), randomized paired `compare-interleaved` A/B runs with an invariant SHA-256 canary, and DWARF/disassembly attribution.

## Problem

Automated benchmark sweeps across git history fail in two opposite regimes:

1. **Host and session drift on shared runners**: CPU throttling, co-tenant contention, and idle gaps cause **12%–37%** swings on identical code (in Study 1, a `201 min` gap shifted three unrelated benchmarks `-12.85%` to `-25.73%`), turning naive fixed thresholds (e.g., `>5%`) into constant false alarms.
2. **LTO binary-layout sensitivity on pinned hardware**: Pinning an isolated P-core drops within-build CVs below 1%, which exposes **1%–15%** `.text` alignment shifts triggered solely by `Cargo.toml` version bumps or `#[doc]` symbol-hash changes (`+0` functional instructions).

## Quickstart

Explore the bundled `rust-lang/regex` datasets and dashboard using **Python 3.12+ only** (Python 3.11+ supported in Docker; no Rust toolchain required):

```bash
pip install -e ".[dev]"
regressor init
regressor import-data data/regex_history.json.gz
regressor batch regex --verify-legacy
regressor serve --port 8000
```

Open `http://localhost:8000` for the time-series ledger, run histograms, session breaks, and differential flamegraphs.

Other common entrypoints:

```bash
# Interleaved A/B comparison with ground-truth busy-wait injection
regressor compare-interleaved --adapter PyMicroAdapter --base v1 --cand v2 --pairs 20 --inject-ns 500

# Offline study summary (Wilson 95% CI + human triage overlay)
regressor summary regex --study study3
```

## One Result: 1-Year Noise Characterization on `rust-lang/regex`

In Study 3, we swept all **51** unfiltered commits across one year (`4733e28^..3d79fe9`) over **25** `rebar`-derived and legacy benchmarks (**1,250** pairwise comparisons, `19,125` runs) on a pinned P-core:

- **Baseline noise exposure**: Within a single build, random A/A splits produced **`0/25,000`** (`0.00%`) false flags. Across separate commit builds, however, sub-1% within-commit CVs caused standard $3\times\text{CV}$ + BY-FDR gating to raise **371** flags—**328** false positives (**88.4%**, Wilson 95% CI `[84.75%, 91.28%]`) and **42** LTO layout artifacts (**0** unreviewed).
- **Cutting false positives**: Calibrating per-benchmark `3 * SD` layout floors from disjoint halves of the `29` null-control commits cuts out-of-fold null FPR from **`29.93%` (`217/725`) to `1.66%` (`12/725`, Wilson 95% CI `[0.95%, 2.87%]`)** and reduces total flags by >90% (`267 -> 24` in Fold A, `256 -> 18` in Fold B). Remaining flags are resolved by 30-pair `compare-interleaved` runs and static/DWARF instruction diffs.
- **Single confirmed code-path cost**: **1** transition reflected real extra work—commit `64ad0b6` on `rebar_curated_06_cloudflare_redos_long` (`+94.69%` pinned interleaved / `+94.77%` standalone Cargo repro), where `rust-lang/regex#1364` (fixing `#1354`) intentionally fell back from `ReverseInner` to two-pass `Core` search on `.*.*=.*`. Because `#1364` documented that correctness trade-off upstream, **0 upstream issues were filed** ([`reports/upstream/64ad0b6/CASE_STUDY.md`](reports/upstream/64ad0b6/CASE_STUDY.md)).

Full Study 1–3 comparison tables and methodology details live in [`noise-bench/REPORT.md`](noise-bench/REPORT.md).

## Limits

- **Single-threaded microbenchmarks**: The 25-benchmark suite covers `regex`, `regex-lite`, `bytes::Regex`, and `RegexSet` in single-threaded loops ([`noise-bench/BENCHMARKS.md`](noise-bench/BENCHMARKS.md)); multi-threaded cache-pool contention is out of scope.
- **Single-build sensitivity trade-off**: Adding null-calibrated layout floors suppresses cross-build layout noise at the cost of lower single-build recall for moderate shifts (`+8%` synthetic detection drops from `24/25` to `14/25` and `11/25`). Sub-5% regressions require paired `compare-interleaved` execution.
- **Adjacent-commit dependence**: Commit $C_i$ appears in both $(C_{i-1}, C_i)$ and $(C_i, C_{i+1})$, inducing negative dependence; use `batch --fdr by` or `changepoint` (`E-Divisive`) for series sweeps.
- **Unprivileged PMU limits**: Cloud VMs and non-admin Windows hosts cannot access hardware retired-instruction counters (`pmu_status: "UNAVAILABLE"`), relying instead on timing, canary checks, and user-mode sampling (`win_profile.py`).

## Documentation & Artifacts

- [`noise-bench/REPORT.md`](noise-bench/REPORT.md) — Full Study 1, Study 2, and Study 3 tables, triage breakdown, and layout-floor evaluation
- [`docs/BUILD_LOG.md`](docs/BUILD_LOG.md) — Engineering postmortems (pooled-iterations fallacy, 37.3% E-Divisive bias fix, canary cold-start fix)
- [`docs/PROJECT_EXPLANATION.md`](docs/PROJECT_EXPLANATION.md) — Statistical derivations, prior-art comparison, architecture, and SQLite schema
- [`docs/SETUP.md`](docs/SETUP.md) — Docker offline setup, GitHub Actions CI, Linux `isolcpus`, and Windows profiling
- [`docs/CONTRIBUTING.md`](docs/CONTRIBUTING.md) — Development checks (`pytest`, `ruff`, `scripts/verify.sh`) and adding `BaseAdapter` targets
- [`v0.2.0` GitHub Release](https://github.com/SeeThisDiva/regressor/releases/tag/v0.2.0) — Archived raw Study 1 per-iteration `.txt` runs, validation corpus, and Study 3 `.folded` / `asm_diff_*.json` profiles

## License

MIT License. See [`LICENSE`](LICENSE).
