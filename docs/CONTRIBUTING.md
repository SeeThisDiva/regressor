# Contributing to `regressor`

Thank you for your interest in contributing! This guide covers local development setup, verification checks, and adding new benchmark adapters.

## Development Setup

Python 3.12+ is recommended for full test parity (`scipy>=1.18.0`; see [`pyproject.toml`](../pyproject.toml), while Python 3.11 with `scipy<1.18` remains supported for the Debian Bookworm container runtime). You do not need Rust or Docker to run the statistical engine, API/UI, `PyMicroAdapter`, or the test suite.

```bash
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows (PowerShell):
# .venv\Scripts\Activate.ps1

pip install -e ".[dev]"
```

For building and running native Rust benchmarks (`noise-bench/` / `RegexAdapter`), see [`SETUP.md`](SETUP.md).

## Verification Before Opening a PR

Run lint, unit/integration tests, and the end-to-end study reproduction check:

```bash
ruff check .
pytest -p no:cacheprovider
sh scripts/verify.sh
```

On Windows without Git Bash, run `ruff check .` and `pytest -p no:cacheprovider` directly. The test suite covers core statistics, SQLite/API hardening, the 25-benchmark suite ([`tests/test_benchsuite.py`](../tests/test_benchsuite.py)), container/CI workflows ([`tests/test_platform_ci.py`](../tests/test_platform_ci.py)), study summary reporting ([`tests/test_summary_reporting.py`](../tests/test_summary_reporting.py)), and 25-benchmark dashboard scaling ([`tests/test_dashboard_scaling.py`](../tests/test_dashboard_scaling.py)). Always use a temporary `--db` path when testing CLI commands locally so `regressor.db` is not left in your working tree.

When preparing an upstream regression report after confirming a finding with `compare-interleaved` and [`noise-bench/analyze/win_profile.py`](../noise-bench/analyze/win_profile.py), scaffold a standalone two-revision Cargo reproduction from [`reports/upstream/repro-template/`](../reports/upstream/repro-template/) via [`noise-bench/analyze/stamp_repro.py`](../noise-bench/analyze/stamp_repro.py).

## Adding a New Benchmark Adapter

1. Subclass `BaseAdapter` in [`regressor/adapters/base.py`](../regressor/adapters/base.py) and implement:
   - `list_benchmarks() -> list[str]`
   - `build(commit_ref, workdir=None) -> BuildResult` (support isolated worktrees when `workdir` is provided so `compare-interleaved` and `bisect` can alternate builds)
   - `run(bench_name, iters, warmup, inject_ns=0, artifact=None) -> list[float]` (inject `inject_ns` via real CPU work inside the timed loop, e.g. `busy_wait_ns`)
2. Register the adapter in `ADAPTER_REGISTRY` in [`regressor/cli.py`](../regressor/cli.py).
3. Add a project manifest under [`projects/regex.toml`](../projects/regex.toml) (`projects/<name>.toml`).
4. Verify the 3-point synthetic ground-truth gate passes before running on real git history:
   ```bash
   regressor validate-adapter <YourAdapter> --reps 20
   ```

## Guidelines

- **Keep statistical claims grounded**: Do not fabricate hardware counters (`pmu_status: "UNAVAILABLE"` when unavailable) or relax statistical thresholds to hide noise.
- **Keep paths portable**: Never commit absolute local paths, local filesystem URIs, or personal machine identifiers in docs, tests, or result artifacts.
- **Update docs & tests together**: CLI and doc invariants are verified automatically in [`tests/test_api_and_doc_hygiene.py`](../tests/test_api_and_doc_hygiene.py).
