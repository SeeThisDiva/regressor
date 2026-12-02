"""
tests/test_api_and_doc_hygiene.py
Tests for API input validation and security headers, CLI/import validation,
packaging and Dockerfile configuration, SVG/Markdown XSS sanitization, POSIX
script compatibility, and documentation/artifact invariants.
"""

import gzip
import json
import re
import shlex
import sys
import tomllib
from pathlib import Path

import pytest

import regressor
from regressor.core.report import render_markdown
from regressor.core.session import SESSION_BREAK_MIN
from tests.helpers import assert_no_local_paths_or_placeholders, make_test_client, seed_project_db


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "t.db"
    commits = [
        {
            "short_sha": sha,
            "run_started_utc": "2026-01-01T10:00:00+00:00",
            "run_finished_utc": "2026-01-01T10:10:00+00:00",
            "base_ns": base - 1.0,
        }
        for sha, base in (("aaaaaaa", 1000.0), ("bbbbbbb", 1100.0))
    ]
    seed_project_db(
        db_path,
        repo_url="https://example.invalid/demo.git",
        commits=commits,
        benchmarks=("b",),
        reps=6,
    )
    return make_test_client(db_path)


def _post(client, base, cand):
    return client.post("/api/compare", json={"project": "demo", "base_sha": base, "cand_sha": cand})


def test_compare_rejects_short_or_empty_prefixes(client):
    assert _post(client, "", "bbbbbbb").status_code == 400
    assert _post(client, "aaaaaaa", "b").status_code == 400
    assert _post(client, "aaa", "bbbbbbb").status_code == 400


def test_compare_rejects_same_commit(client):
    r = _post(client, "aaaa", "aaaaaaa")
    assert r.status_code == 400
    assert "same commit" in r.json()["detail"]


def test_compare_valid_pair_still_works(client):
    r = _post(client, "aaaa", "bbbb")
    assert r.status_code == 200
    comp = r.json()["comparisons"]
    assert len(comp) == 1 and comp[0]["verdict"] == "flag"


def test_import_data_rejects_corrupt_or_malformed_files_cleanly(tmp_path, monkeypatch, capsys):
    db_path = str(tmp_path / "imp.db")

    # 1. Corrupt gzip
    bad_gz = tmp_path / "bad.json.gz"
    bad_gz.write_bytes(b"not a gzip stream")
    monkeypatch.setattr(sys, "argv", ["regressor", "--db", db_path, "import-data", str(bad_gz)])
    assert regressor.main() == 1
    assert "Error: cannot read" in capsys.readouterr().err

    # 2. Wrong JSON schema
    bad_shape = tmp_path / "shape.json.gz"
    with gzip.open(bad_shape, "wt", encoding="utf-8") as f:
        json.dump({"hello": "world"}, f)
    monkeypatch.setattr(sys, "argv", ["regressor", "--db", db_path, "import-data", str(bad_shape)])
    assert regressor.main() == 1
    assert "not a regressor export file" in capsys.readouterr().err

    # 3. Non-positive run median inside commit
    bad_med = tmp_path / "med.json.gz"
    with gzip.open(bad_med, "wt", encoding="utf-8") as f:
        json.dump({
            "project": "regex",
            "commits": [{
                "sha": "16d47c523964", "short_sha": "16d47c5", "author_date": "2023-11-22",
                "subject": "test", "build_ok": True, "build_seconds": 1.0,
                "cpu_model": "x", "rustc_version": "1.82",
                "run_started_utc": "", "run_finished_utc": "",
                "runs": {"compile_moderate": [100.0, 0.0, 105.0]},
            }],
        }, f)
    monkeypatch.setattr(sys, "argv", ["regressor", "--db", db_path, "import-data", str(bad_med)])
    assert regressor.main() == 1
    assert "invalid median" in capsys.readouterr().err


def test_cli_rejects_non_positive_counts_and_unknown_changepoint_benchmark(tmp_path, monkeypatch, capsys):
    for bad_argv in (
        ["regressor", "batch", "regex", "--rolling-window", "0"],
        ["regressor", "compare-interleaved", "--base", "a", "--cand", "b", "--pairs", "0"],
        ["regressor", "compare-interleaved", "--base", "a", "--cand", "b", "--iters", "-5"],
    ):
        monkeypatch.setattr(sys, "argv", bad_argv)
        with pytest.raises(SystemExit) as exc:
            regressor.main()
        assert exc.value.code == 2

    data = Path(__file__).resolve().parent.parent / "data" / "regex_history.json.gz"
    db_path = str(tmp_path / "cp.db")
    monkeypatch.setattr(sys, "argv", ["regressor", "--db", db_path, "import-data", str(data)])
    assert regressor.main() == 0
    monkeypatch.setattr(sys, "argv", ["regressor", "--db", db_path, "changepoint", "regex", "--benchmark", "no_such_bench"])
    assert regressor.main() == 1
    assert "has no runs" in capsys.readouterr().err


def test_packaging_and_dockerfile_configuration():
    root = Path(__file__).resolve().parent.parent
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject.get("project", {}).get("scripts", {})
    assert scripts.get("regressor") == "regressor.cli:main"

    st = pyproject.get("tool", {}).get("setuptools", {})
    assert "py-modules" not in st
    assert st.get("packages", {}).get("find", {}).get("include") == ["regressor*"]

    assert (root / "regressor" / "__init__.py").is_file()
    assert (root / "regressor" / "__main__.py").is_file()
    assert (root / "regressor" / "cli.py").is_file()
    assert not (root / "regressor.py").exists()
    assert not (root / "regressor.bat").exists()

    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "/work/regressor/regex" in dockerfile
    assert "pip3 install --no-cache-dir --break-system-packages -e /work/regressor" in dockerfile


def test_security_headers_and_csp_present(client):
    for path in ("/", "/api/projects"):
        r = client.get(path)
        assert r.status_code == 200
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "SAMEORIGIN"
        assert r.headers.get("referrer-policy") == "same-origin"
        assert "geolocation=()" in r.headers.get("permissions-policy", "")
        csp = r.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'self'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'self'" in csp


def test_compare_rejects_mass_assignment_and_oversized_fields(client):
    # Extra unexpected fields rejected by ConfigDict(extra="forbid")
    r_extra = client.post(
        "/api/compare",
        json={"project": "demo", "base_sha": "aaaa", "cand_sha": "bbbb", "role": "admin"},
    )
    assert r_extra.status_code == 422

    # Oversized SHA prefix (> 64 chars) rejected with 400 on both /api/compare and /distribution
    assert _post(client, "a" * 65, "bbbbbbb").status_code == 400
    assert client.get(f"/api/commits/{'a' * 65}/distribution").status_code == 400
    assert client.get(f"/api/commits/aaaaaaa/distribution?project={'p' * 65}").status_code == 400


def test_flamegraph_svgs_guard_prototype_pollution_and_selector_injection():
    fg_dir = Path(__file__).resolve().parent.parent / "assets" / "flamegraphs"
    for svg_path in fg_dir.glob("*.svg"):
        text = svg_path.read_text(encoding="utf-8")
        assert "Object.create(null)" in text
        assert "__proto__" in text
        assert "/^[0-9.]+$/.test(params.x)" in text


def test_markdown_report_sanitizes_html_and_table_injection():
    results = [{
        "benchmark": "bench|name`<script>alert(1)</script>",
        "baseline_median_ns": 1000.0,
        "candidate_median_ns": 1050.0,
        "shift_pct": 5.0,
        "shift_ci95_pct": [3.0, 7.0],
        "p_value": 1e-4,
        "final_verdict": "flag",
        "pairs": 20,
        "alpha": 0.01,
        "min_effect_pct": 1.0,
    }]
    md = render_markdown(
        base="a`<img src=x>",
        cand="b|table",
        results=results,
        env={"platform": "Linux<script>", "cpu": "x86|64"},
        canary={"shift_pct": 0.5, "status": "OK<bold>", "is_drifted": False},
    )
    assert "<script>" not in md
    assert "<img" not in md
    assert "&lt;script&gt;" in md
    assert "\\|" in md


def test_markdown_docs_contain_no_local_file_urls_or_author_paths():
    assert {p.name for p in Path(".").glob("*.md")} == {"README.md"}
    assert not Path("reports/upstream/64ad0b6/ISSUE.md").exists()

    doc_paths = (
        "README.md",
        "docs/PROJECT_EXPLANATION.md",
        "docs/SETUP.md",
        "docs/BUILD_LOG.md",
        "docs/CONTRIBUTING.md",
        "noise-bench/REPORT.md",
        "noise-bench/BENCHMARKS.md",
        "noise-bench/profiles/PROFILING.md",
        "reports/upstream/64ad0b6/CASE_STUDY.md",
    )
    checked_paths = (
        *doc_paths,
        "LICENSE",
        "pyproject.toml",
        "Dockerfile",
        "action.yml",
        ".github/workflows/tests.yml",
        "examples/perf-check.yml",
        "noise-bench/results/ablation_8f5d947_instructions.json",
        "noise-bench/results/study2_analysis.json",
        "noise-bench/results/study3_analysis.json",
        "assets/flamegraphs/flamegraph_diff_8f5d947.svg",
    )
    for rel_path in checked_paths:
        p = Path(rel_path)
        assert p.exists(), f"{rel_path} is missing"
        text = p.read_text(encoding="utf-8")
        assert_no_local_paths_or_placeholders(text, rel_path)

    # Verify "publishable" framing is absent from docs, UI, and package code.
    for rel_path in (*doc_paths, "ui/index.html"):
        assert "publishable" not in Path(rel_path).read_text(encoding="utf-8").lower(), (
            f"{rel_path} still uses 'publishable' framing"
        )
    for py_file in Path("regressor").rglob("*.py"):
        assert "publishable" not in py_file.read_text(encoding="utf-8").lower(), (
            f"{py_file} still uses 'publishable' framing"
        )

    # Verify all relative Markdown links across documentation resolve to real files.
    for rel_doc in doc_paths:
        doc_path = Path(rel_doc)
        text = doc_path.read_text(encoding="utf-8")
        for m in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", text):
            target = m.group(1)
            if target.startswith(("http://", "https://", "#")):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue
            resolved = (doc_path.parent / path_part).resolve()
            assert resolved.exists(), f"Broken link in {rel_doc}: {target!r}"


def _extract_cli_commands(md_path: Path) -> list[str]:
    """Extract CLI invocations inside fenced bash blocks from a Markdown doc."""
    lines = md_path.read_text(encoding="utf-8").splitlines()
    cmds: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            i += 1
            continue
        if in_fence:
            prefix = None
            for cand in ("regressor ", "python -m regressor ", "python3 -m regressor "):
                if stripped.startswith(cand):
                    prefix = cand
                    break
            if prefix is not None:
                full = stripped
                while full.endswith("\\") and i + 1 < len(lines):
                    i += 1
                    full = full[:-1].strip() + " " + lines[i].strip()
                if " #" in full:
                    full = full.split(" #", 1)[0].strip()
                cmds.append(full[len(prefix):])
        i += 1
    return cmds


def test_docs_invariants_and_cli_commands_match_codebase(tmp_path: Path, monkeypatch):
    readme_text = Path("README.md").read_text(encoding="utf-8")
    explanation_text = Path("docs/PROJECT_EXPLANATION.md").read_text(encoding="utf-8")
    report_text = Path("noise-bench/REPORT.md").read_text(encoding="utf-8")

    # 1. Verify true baseline flags, 201-min gap, and 15-min session threshold are consistent
    assert SESSION_BREAK_MIN == 15.0
    for sha in ("16d47c5", "0a446ec", "dd96592"):
        assert sha in report_text
        assert sha in explanation_text
    assert "201 min" in readme_text
    for doc_name, text in (
        ("README.md", readme_text),
        ("docs/PROJECT_EXPLANATION.md", explanation_text),
        ("noise-bench/REPORT.md", report_text),
    ):
        for fabricated in ("compile_simple", "a41df97", "309-minute", "309 min"):
            assert fabricated not in text, f"Fabricated token {fabricated!r} found in {doc_name}"

    # 2. Extract every `regressor ...` / `python -m regressor ...` command from docs
    cmds = []
    for md_name in ("README.md", "docs/PROJECT_EXPLANATION.md", "docs/SETUP.md"):
        for args_str in _extract_cli_commands(Path(md_name)):
            cmds.append((md_name, args_str))

    assert len(cmds) >= 15
    db_file = tmp_path / "doc_verify.db"

    # Run every documented command through the real CLI parser (and execute safe/fast ones end to end)
    for md_name, args_str in cmds:
        tokens = shlex.split(args_str)
        assert tokens, f"Empty command in {md_name}: {args_str}"
        subcmd = tokens[0]
        monkeypatch.setattr("sys.argv", ["regressor", "--db", str(db_file), *tokens])
        if subcmd in ("init", "import-data", "batch", "analyze", "changepoint", "dedupe"):
            rc = regressor.main()
            assert rc == 0, f"Documented command failed ({rc}) in {md_name}: {args_str}"
        elif subcmd == "export-data":
            out_file = tmp_path / "exp.json.gz"
            monkeypatch.setattr("sys.argv", ["regressor", "--db", str(db_file), "export-data", "regex", "--out", str(out_file)])
            assert regressor.main() == 0
        else:
            called = []
            monkeypatch.setattr(
                regressor,
                f"cmd_{subcmd.replace('-', '_')}",
                lambda args, _called=called: (_called.append(args), 0)[1],
            )
            assert regressor.main() == 0, f"Parser rejected command in {md_name}: {args_str}"
            assert len(called) == 1


def test_verify_sh_is_posix_sh_compatible():
    sh_text = Path("scripts/verify.sh").read_text(encoding="utf-8")
    assert "pipefail" not in sh_text


def test_docs_and_container_paths_and_study_counts_agree():
    readme = Path("README.md").read_text(encoding="utf-8")
    report = Path("noise-bench/REPORT.md").read_text(encoding="utf-8")
    setup = Path("docs/SETUP.md").read_text(encoding="utf-8")
    explanation = Path("docs/PROJECT_EXPLANATION.md").read_text(encoding="utf-8")
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    run_batch = Path("noise-bench/run_batch.sh").read_text(encoding="utf-8")

    # README stays concise (< 8 KB) with required structure and no "Key Innovations" section
    assert len(Path("README.md").read_bytes()) < 8192
    for heading in ("## Problem", "## Quickstart", "## Limits"):
        assert heading in readme
    assert "Key Innovations" not in readme

    assert Path("docs/BUILD_LOG.md").exists()
    assert Path("assets/flamegraphs/flamegraph_diff_8f5d947.svg").exists()
    assert Path("noise-bench/results/ablation_8f5d947_instructions.json").exists()
    assert Path("data/regex_study2_history.json.gz").exists()
    assert Path("data/regex_baseline_session.json.gz").exists()
    assert Path("noise-bench/results/study2_analysis.json").exists()

    # Span & sub-threshold candidate consistency across REPORT.md and docs/PROJECT_EXPLANATION.md
    for name, text in (("REPORT.md", report), ("docs/PROJECT_EXPLANATION.md", explanation)):
        assert "12 months" not in text, f"{name} still claims 12 months"
        assert "14 Aug 2025" in text and "27 Jan 2026" in text, f"{name} missing real commit span"
        assert "62 commits" in text, f"{name} missing source-range commit count (62)"
        assert "8f5d947" in text and "under investigation" in text.lower(), f"{name} missing 8f5d947 candidate status"

    # Container paths agree across Dockerfile, docs/SETUP.md, and run_batch.sh
    assert "/work/regressor/noise-bench/results" in dockerfile
    assert "CARGO_HOME" in dockerfile
    for name, text in (("docs/SETUP.md", setup), ("run_batch.sh", run_batch)):
        assert "/work/noise-bench" not in text, f"{name} still uses old /work/noise-bench path"
        assert "/work/regex" not in text, f"{name} still uses old /work/regex path"
        assert "/work/regressor/noise-bench" in text, f"{name} missing /work/regressor/noise-bench"
        assert "/work/regressor/regex" in text, f"{name} missing /work/regressor/regex"
