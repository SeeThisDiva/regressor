"""
tests/test_edge_cases.py
Regression tests covering edge-case hardening across CLI, database, statistics, and adapters.
"""

from __future__ import annotations

import gzip
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import numpy as np
import pytest
from fastapi.testclient import TestClient

import regressor
import regressor.server.app as server_app
from regressor.adapters.base import BaseAdapter
from regressor.adapters.pymicro_adapter import PyMicroAdapter
from regressor.adapters.regex_adapter import RegexAdapter
from regressor.core.bisect import _is_borderline
from regressor.core.canary import CanaryBenchmark
from regressor.core.db import Database
from regressor.core.detector import bh_fdr_correct, compare_distributions, sample_cv
from regressor.core.interleaved import analyze_paired, min_wilcoxon_p
from regressor.core.models import BuildResult
from regressor.core.report import _sha_matches, compute_summary_from_records
from regressor.core.samples import read_sample_median
from regressor.core.series_detector import _split_stats, detect_series_changepoints_edivisive, energy_distance_1d
from regressor.core.session import session_gap_minutes
from regressor.core.validation import validate_canary_synthetic
from scripts.continuous_collect import resolve_dataset_path, run_continuous_collection
from tests.helpers import make_test_client, seed_project_db

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# High Fixes
# ---------------------------------------------------------------------------


def test_import_data_prunes_stale_higher_rep_indices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI-01: re-importing fewer reps replaces the commit's benchmark runs instead of leaving stale tails."""
    db_path = tmp_path / "reimport.db"
    gz_path = tmp_path / "archive.json.gz"

    def _write_archive(meds: List[float]) -> None:
        blob = {
            "format": 1,
            "project": "regex",
            "commits": [{
                "sha": "4733e28ba4000000000000000000000000000000",
                "short_sha": "4733e28",
                "author_date": "2026-01-27T10:00:00Z",
                "subject": "anchor",
                "build_ok": True,
                "build_seconds": 1.0,
                "cpu_model": "test",
                "rustc_version": "rustc 1.99",
                "run_started_utc": "2026-01-27T10:00:00+00:00",
                "run_finished_utc": "2026-01-27T10:01:00+00:00",
                "runs": {"find_iter_userid": meds},
            }],
        }
        with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
            json.dump(blob, fh)

    _write_archive([5000.0 + i for i in range(20)])
    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(db_path), "import-data", str(gz_path)])
    assert regressor.main() == 0

    _write_archive([1000.0 + i for i in range(15)])
    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(db_path), "import-data", str(gz_path)])
    assert regressor.main() == 0

    db = Database(str(db_path))
    pid = db.get_project_id("regex")
    assert pid is not None
    cid = db.get_project_commits(pid)[0]["id"]
    runs = db.get_commit_runs(cid, "find_iter_userid")
    assert len(runs) == 15
    assert max(runs) < 1100.0


def test_continuous_collect_run_exception_does_not_poison_db_and_cleans_workdir(tmp_path: Path) -> None:
    """PLAT-02: an adapter.run() failure must not persist build_ok=True with 0 runs or leak workdirs."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
    shas: List[str] = []
    for i in range(2):
        (repo / "f.txt").write_text(f"v{i}\n", encoding="utf-8")
        subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"c{i}"], cwd=repo, check=True, capture_output=True)
        shas.append(subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip())

    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "regex.toml").write_text((ROOT / "projects" / "regex.toml").read_text(encoding="utf-8"), encoding="utf-8")

    workdir = tmp_path / "builds"
    db_path = tmp_path / "c.db"

    class _CrashOnSecond(BaseAdapter):
        def __init__(self, fail_sha: str) -> None:
            self.fail_sha = fail_sha

        def list_benchmarks(self) -> List[str]:
            return ["compile_moderate"]

        def build(self, commit_ref: str, workdir: Optional[Path] = None) -> BuildResult:
            if workdir is not None:
                (workdir / commit_ref[:12]).mkdir(parents=True, exist_ok=True)
            return BuildResult(ok=True, seconds=0.1, artifact=commit_ref)

        def run(self, bench_name: str, iters: int, warmup: int, inject_ns: int = 0, artifact: Optional[str] = None) -> List[float]:
            if artifact == self.fail_sha:
                raise RuntimeError("simulated timeout")
            return [1000.0] * max(1, iters)

    with pytest.raises(RuntimeError, match="simulated timeout"):
        run_continuous_collection(
            project="regex",
            dataset_arg="auto",
            db_path=db_path,
            repo_dir=repo,
            fetch=False,
            since_sha=shas[0],
            benchmarks_override=["compile_moderate"],
            reps=6,
            iters=5,
            warmup=0,
            canary_reps=0,
            workdir=workdir,
            cleanup_worktrees=True,
            adapter=_CrashOnSecond(shas[1]),
            root_dir=tmp_path,
        )

    assert not (workdir / shas[1][:12]).exists()
    db = Database(str(db_path))
    pid = db.get_project_id("regex")
    assert pid is not None
    assert db.get_project_commits(pid) == []


def test_continuous_collect_failed_build_does_not_disable_edivisive(tmp_path: Path) -> None:
    """PLAT-01: one failed build must not disable E-Divisive changepoints on valid commits."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
    shas: List[str] = []
    for i in range(11):
        (repo / "f.txt").write_text(f"v{i}\n", encoding="utf-8")
        subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"c{i}"], cwd=repo, check=True, capture_output=True)
        shas.append(subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip())

    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "regex.toml").write_text((ROOT / "projects" / "regex.toml").read_text(encoding="utf-8"), encoding="utf-8")

    class _StepWithOneBuildFail(BaseAdapter):
        def list_benchmarks(self) -> List[str]:
            return ["compile_moderate"]

        def build(self, commit_ref: str, workdir: Optional[Path] = None) -> BuildResult:
            if commit_ref == shas[5]:
                return BuildResult(ok=False, seconds=0.1, log_tail="compile error")
            return BuildResult(ok=True, seconds=0.1, artifact=commit_ref)

        def run(self, bench_name: str, iters: int, warmup: int, inject_ns: int = 0, artifact: Optional[str] = None) -> List[float]:
            idx = shas.index(artifact)  # type: ignore[arg-type]
            val = 3000.0 if idx >= 6 else 1000.0
            return [val] * max(1, iters)

    summary = run_continuous_collection(
        project="regex",
        dataset_arg="auto",
        db_path=tmp_path / "c.db",
        out_dataset=tmp_path / "out.json.gz",
        repo_dir=repo,
        fetch=False,
        since_sha=shas[0],
        benchmarks_override=["compile_moderate"],
        reps=6,
        iters=5,
        warmup=0,
        canary_reps=0,
        workdir=tmp_path / "builds",
        cleanup_worktrees=False,
        adapter=_StepWithOneBuildFail(),
        root_dir=tmp_path,
    )
    assert summary["commits_build_failed"] == 1
    assert len(summary["changepoints"]) >= 1
    assert summary["changepoints"][0]["shift_pct"] == pytest.approx(200.0, abs=1.0)


def test_batch_rolling_window_flags_after_failed_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI-02: batch --rolling-window K evaluates candidates immediately after a failed commit."""
    db_path = tmp_path / "roll.db"
    commits = [
        {"sha": "a" * 40, "short_sha": "aaaaaaa", "base_ns": 1000.0, "run_started_utc": "2026-01-01T00:00:00+00:00", "run_finished_utc": "2026-01-01T00:01:00+00:00"},
        {"sha": "b" * 40, "short_sha": "bbbbbbb", "base_ns": 1000.0, "run_started_utc": "2026-01-01T00:02:00+00:00", "run_finished_utc": "2026-01-01T00:03:00+00:00"},
        {"sha": "c" * 40, "short_sha": "ccccccc", "base_ns": 1000.0, "run_started_utc": "2026-01-01T00:04:00+00:00", "run_finished_utc": "2026-01-01T00:05:00+00:00"},
        {"sha": "d" * 40, "short_sha": "ddddddd", "base_ns": 5000.0, "run_started_utc": "2026-01-01T00:06:00+00:00", "run_finished_utc": "2026-01-01T00:07:00+00:00"},
    ]
    db, pid, _ = seed_project_db(db_path, commits=commits, benchmarks=("b1",), reps=6)
    c3_id = db.get_project_commits(pid)[2]["id"]
    with db.get_conn() as conn:
        conn.execute("DELETE FROM runs WHERE commit_id = ?", (c3_id,))

    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(db_path), "batch", "demo", "--rolling-window", "3"])
    assert regressor.main() == 0
    cmps = db.get_project_comparisons(pid)
    assert len(cmps) == 2
    assert any(c["cand_sha"] == "ddddddd" and c["verdict"] == "flag" and c["fdr_significant"] for c in cmps)


def test_changepoint_rejects_empty_series_and_cli_skips_empty_commits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """STAT-03 + CLI-03: E-Divisive rejects empty inner lists; CLI changepoint filters empty commits cleanly."""
    with pytest.raises(ValueError, match="non-empty finite"):
        detect_series_changepoints_edivisive(["c0", "c1", "c2", "c3", "c4", "c5"], [[100.0], [100.0], [], [100.0], [100.0], [100.0]])

    db_path = tmp_path / "cp.db"
    commits = [{"sha": f"{chr(97 + i)}" * 40, "short_sha": f"{chr(97 + i)}" * 7, "base_ns": 1000.0} for i in range(7)]
    db, pid, _ = seed_project_db(db_path, commits=commits, benchmarks=("b1",), reps=6)
    mid_id = db.get_project_commits(pid)[3]["id"]
    with db.get_conn() as conn:
        conn.execute("DELETE FROM runs WHERE commit_id = ?", (mid_id,))

    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(db_path), "changepoint", "demo", "--benchmark", "b1"])
    assert regressor.main() == 0
    out = capsys.readouterr().out
    assert "nan%" not in out.lower()


def test_flamegraph_keeps_baseline_only_frames_and_64ad0b6_svg_shows_reverse_inner() -> None:
    """NB-01: differential flamegraph renders baseline-only (100% cooled) frames and 64ad0b6 SVG includes ReverseInner."""
    fg = _load_module("fg_mod", "noise-bench/analyze/flamegraph.py")
    svg, count = fg.generate_diff_svg({"main;cooled_fn": 100}, 100, {"main;hot_fn": 100}, 100)
    assert count >= 3
    assert "cooled_fn" in svg
    assert "hot_fn" in svg

    svg_64 = (ROOT / "assets" / "flamegraphs" / "flamegraph_diff_64ad0b6.svg").read_text(encoding="utf-8")
    assert "hybrid_try_search_half_fwd" in svg_64
    assert "ReverseInner" in svg_64


# ---------------------------------------------------------------------------
# Medium / Low Fixes
# ---------------------------------------------------------------------------


def test_stats_core_edge_hardening() -> None:
    """STAT-01, STAT-02, STAT-04, STAT-06, STAT-08, STAT-12, STAT-13, and Canary coverage."""
    fdr_nan = bh_fdr_correct([{"p_value": 0.001}, {"p_value": float("nan")}, {"p_value": 0.002}])
    assert [c["fdr_significant"] for c in fdr_nan] == [True, False, True]
    for bad_p in (-0.1, 1.5, float("inf")):
        with pytest.raises(ValueError):
            bh_fdr_correct([{"p_value": bad_p}])

    with pytest.raises(ValueError):
        compare_distributions([], [])
    with pytest.raises(ValueError):
        sample_cv([1.0, float("nan")])

    # STAT-02: unanimous tied pairs at N=20 and N=60 report exact floor p
    res20 = analyze_paired([100.0] * 20, [105.0] * 20)
    assert res20["p_at_floor"] is True
    assert res20["p_value"] == pytest.approx(min_wilcoxon_p(20))

    res60 = analyze_paired([100.0 + i for i in range(60)], [105.0 + i for i in range(60)])
    assert res60["p_at_floor"] is True
    assert res60["p_value"] == pytest.approx(min_wilcoxon_p(60))

    with pytest.raises(ValueError):
        analyze_paired([[100.0, 101.0], [102.0, 103.0]], [[105.0, 106.0], [107.0, 108.0]])  # type: ignore[arg-type]

    # STAT-04: mixed naive/aware timestamps do not raise TypeError
    gap = session_gap_minutes(
        {"run_finished_utc": "2026-01-01T12:00:00Z"},
        {"run_started_utc": "2026-01-01T12:20:00"},
    )
    assert gap == 20.0

    # STAT-06: cancel-free _split_stats matches energy_distance_1d under extreme outlier
    seg = np.array([1e16, 100.0, 100.0, 100.0, 100.0, 100.0], dtype=np.float64)
    dist = np.abs(seg[:, None] - seg[None, :])
    got = float(_split_stats(dist, 3)[0])
    expected = (3 * 3 / 6.0) * energy_distance_1d(seg[:3], seg[3:])
    assert got == pytest.approx(expected, rel=1e-12)

    # STAT-08 & Canary coverage
    with pytest.raises(ValueError):
        CanaryBenchmark.evaluate_drift([], [1.0])
    with pytest.raises(ValueError):
        CanaryBenchmark.evaluate_drift([float("nan"), 100.0], [100.0, 100.0])

    reps = CanaryBenchmark.run_reps(reps=3, iters=50, warmup=1)
    assert len(reps) == 3 and all(r > 0 for r in reps)
    assert isinstance(validate_canary_synthetic(reps=5), bool)


def test_data_and_reporting_hardening(tmp_path: Path) -> None:
    """DATA-01, DATA-02, DATA-03, DATA-04, DATA-05, read_sample_median."""
    # DATA-05: :memory: DB retains tables across connections
    mem_db = Database(":memory:")
    pid = mem_db.register_project("demo", "", "", "PyMicroAdapter", "")
    assert mem_db.get_project_id("demo") == pid

    # DATA-01: dedupe with FK comparisons and NULL sha commits
    db_file = tmp_path / "dup_fk.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT UNIQUE, repo_url TEXT, build_cmd TEXT, adapter TEXT, config_toml TEXT);
        CREATE TABLE commits (id INTEGER PRIMARY KEY, project_id INTEGER, sha TEXT, short_sha TEXT, author_date TEXT, subject TEXT,
            build_ok BOOLEAN, build_seconds REAL, cpu_model TEXT, rustc_version TEXT, run_started_utc TEXT, run_finished_utc TEXT);
        CREATE TABLE runs (id INTEGER PRIMARY KEY, commit_id INTEGER, benchmark TEXT, rep_index INTEGER, sample_file_path TEXT,
            median_ns REAL, pmu_json TEXT);
        CREATE TABLE comparisons (id INTEGER PRIMARY KEY, project_id INTEGER, base_commit_id INTEGER, cand_commit_id INTEGER,
            benchmark TEXT, p_value REAL, shift_pct REAL, noise_floor_pct REAL, verdict TEXT, fdr_significant BOOLEAN,
            resolution_note TEXT, resolution_status TEXT, canary_status TEXT, pmu_status TEXT, session_gap_min REAL);
        INSERT INTO projects VALUES (1,'p','','','A','');
        INSERT INTO commits (id, project_id, sha, short_sha) VALUES (1,1,'aaa','aaa'),(2,1,'aaa','aaa'),(3,1,'bbb','bbb'),(4,1,NULL,NULL);
        INSERT INTO runs (commit_id, benchmark, rep_index, median_ns) VALUES (2,'b',1,10.0),(3,'b',1,20.0);
        INSERT INTO comparisons (project_id, base_commit_id, cand_commit_id, benchmark, p_value, shift_pct, noise_floor_pct, verdict, fdr_significant)
            VALUES (1,2,3,'b',0.001,100.0,1.0,'flag',1);
        """
    )
    conn.commit()
    conn.close()
    db = Database(str(db_file))
    res = db.dedupe()
    assert res["commits_removed"] == 1
    assert db.get_commit_runs(1, "b") == [10.0]
    with db.get_conn() as c:
        assert c.execute("SELECT base_commit_id FROM comparisons").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM commits WHERE sha IS NULL").fetchone()[0] == 1

    # DATA-02: _is_borderline
    assert _is_borderline({"verdict": "flag", "shift_pct": 100.0, "p_value": 0.0078125, "p_at_floor": True, "ci_clears_min_effect": True}, 0.01, 1.0) is False
    assert _is_borderline({"verdict": "flag", "shift_pct": 10.0, "p_value": 0.0001}, 0.01, 1.0) is True  # missing ci_clears_min_effect -> conservative True
    assert _is_borderline({"verdict": "ok", "shift_pct": 5.0, "p_value": 0.12}, 0.10, 1.0) is True

    # DATA-03 & DATA-04
    assert _sha_matches("abcd1111cafebabe", "abcd1111deadbeef", "abcd111") == 0
    s = compute_summary_from_records(
        project="demo",
        commits=[
            {"id": 1, "sha": "000011112222", "short_sha": "0000111"},
            {"id": 2, "sha": "aaaa11112222", "short_sha": "aaaa111"},
        ],
        comparisons=[
            {"base_sha": "0000111", "cand_commit_id": 2, "cand_sha": "aaaa111", "benchmark": "b1", "shift_pct": None, "p_value": None, "noise_floor_pct": None, "verdict": "flag", "fdr_significant": True},
            {"base_sha": "0000111", "cand_commit_id": 2, "cand_sha": "aaaa111", "benchmark": "b_other", "shift_pct": 5.0, "p_value": 0.001, "noise_floor_pct": 1.0, "verdict": "flag", "fdr_significant": True},
        ],
        triage_entries=[{"benchmark": "b1", "commit": "0000111", "status": "confirmed", "note": "anchor from prior study"}],
        benchmarks=["b1"],
        flamegraphs=[],
        study="db",
    )
    assert s["comparisons"] == 1
    assert s["confirmed_real"] == 0

    sample_file = tmp_path / "s.txt"
    sample_file.write_text("100\n200\n300\n", encoding="utf-8")
    assert read_sample_median(sample_file) == 200.0


def test_cli_and_server_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """CLI-04, CLI-05, CLI-07, CLI-09, CLI-10, WEB-01, WEB-02, WEB-03, WEB-04."""
    # CLI-09: missing DB is not created on disk by read-only summary / dedupe / export-site
    ghost_db = tmp_path / "ghost.db"
    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(ghost_db), "summary", "regex"])
    assert regressor.main() == 1
    assert not ghost_db.exists()
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(ghost_db), "dedupe"])
    assert regressor.main() == 1
    assert not ghost_db.exists()
    capsys.readouterr()

    # CLI-05: corrupt --study archive returns 1 cleanly
    bad_gz = tmp_path / "bad.json.gz"
    bad_gz.write_bytes(b"corrupt")
    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(ghost_db), "summary", "regex", "--study", str(bad_gz)])
    assert regressor.main() == 1
    assert "Error: cannot load study" in capsys.readouterr().err

    # CLI-07: evaluate-power with < 10 runs prints message instead of StopIteration
    sess_dir = tmp_path / "sess"
    sess_dir.mkdir()
    for i in range(6):
        (sess_dir / f"compile_moderate_rep{i + 1:02d}.txt").write_text("1000\n1010\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["regressor.py", "--db", str(ghost_db), "evaluate-power", "regex", "--session-dir", str(sess_dir), "--trials", "10", "--power-trials", "10"])
    assert regressor.main() == 0
    assert "Need at least 10 baseline repetitions" in capsys.readouterr().out
    assert not ghost_db.exists()

    # CLI-10: REGRESSOR_DB env var honored by --db default
    env_db = tmp_path / "env.db"
    monkeypatch.setenv("REGRESSOR_DB", str(env_db))
    parser = regressor.build_parser()
    assert parser.parse_args(["init"]).db == str(env_db)

    # WEB-01, WEB-02, WEB-03, WEB-04
    db1 = tmp_path / "one.db"
    db2 = tmp_path / "two.db"
    seed_project_db(db1, project_name="proj1", commits=[{"sha": "aaaa11110000", "short_sha": "aaaa111"}, {"sha": "aaaa22220000", "short_sha": "aaaa222"}])
    seed_project_db(db2, project_name="proj2")
    monkeypatch.setenv("REGRESSOR_DB", str(db1))
    assert TestClient(server_app.app).get("/api/projects").json()[0]["name"] == "proj1"
    monkeypatch.setenv("REGRESSOR_DB", str(db2))
    assert TestClient(server_app.app).get("/api/projects").json()[0]["name"] == "proj2"

    client = make_test_client(db1)
    assert client.get("/api/commits/aaaa/distribution?project=proj1").status_code == 400
    assert client.get("/api/projects/proj1%0A/series").status_code == 400


def test_adapters_and_noise_bench_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PLAT-03, PLAT-04, PLAT-05, PLAT-06, NB-02, NB-03, NB-07, NB-08, NB-09."""
    # PLAT-03 & PLAT-04 & PLAT-06
    ra = RegexAdapter(noise_bench_dir=str(tmp_path), regex_repo_dir=str(tmp_path))

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=1, output="part")

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    rc, out = ra._sh(["git", "status"], cwd=tmp_path, timeout=1)
    assert rc == 124 and "timed out" in out

    with pytest.raises(ValueError, match="Invalid benchmark name"):
        ra.run("--help")
    with pytest.raises(ValueError):
        PyMicroAdapter().run("json_loads", iters=0)
    with pytest.raises(ValueError):
        PyMicroAdapter().run("json_loads", iters=10, inject_ns=-5)

    # PLAT-05: resolve_dataset_path("auto", project=...) scopes to project
    assert resolve_dataset_path("auto", root_dir=ROOT, project="other_proj") is None

    # NB-03: changepoint.compare_dual handles speedups
    cp_mod = _load_module("nb_cp", "noise-bench/analyze/changepoint.py")
    res_speedup = cp_mod.compare_dual([1000.0] * 8, [700.0] * 8, pmu_base=[1000.0] * 8, pmu_cand=[700.0] * 8)
    assert res_speedup["attribution"] == "CONFIRMED_OPTIMIZATION"

    # NB-07: stamp_repro rejects '"#' delimiter
    sr_mod = _load_module("nb_sr", "noise-bench/analyze/stamp_repro.py")
    with pytest.raises(ValueError, match='pattern cannot contain'):
        sr_mod.stamp_repro(tmp_path / "r", "a", "b", 'foo"#bar', "seed", 10, 1, "find_iter")

    # NB-08: run_repro exact small-N fallback matches scipy for [1,2,3,4,5] (0.0625)
    rr_mod = _load_module("nb_rr", "reports/upstream/64ad0b6/repro/run_repro.py")
    assert rr_mod.wilcoxon_p([1.0, 2.0, 3.0, 4.0, 5.0]) == pytest.approx(0.0625)
    with pytest.raises(ValueError):
        rr_mod.bootstrap_ci([])

    # NB-09: analyze_noise even-length median & empty last rep
    an_mod = _load_module("nb_an", "noise-bench/analyze_noise.py")
    (tmp_path / "compile_moderate_rep01.txt").write_text("100\n200\n", encoding="utf-8")
    (tmp_path / "compile_moderate_rep02.txt").write_text("", encoding="utf-8")
    st = an_mod.summarize_benchmark(tmp_path, "compile_moderate")
    assert st["mean"] == 150.0
    assert st["iters"] == 2
