"""
core/models.py
Data models and typed contracts for the Generalized Performance Regression Framework.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class BuildResult:
    """Outcome of building a commit or variant for benchmarking."""

    ok: bool
    seconds: float
    log_tail: str = ""
    artifact: Optional[str] = None  # path or identifier of the built benchmark binary


@dataclass
class ProjectConfig:
    """Project configuration loaded from ``projects/<name>.toml``."""

    name: str
    repo_url: str
    adapter_name: str
    build_cmd: str
    benchmarks: List[str]
    source_paths: List[str] = field(default_factory=lambda: ["src/**"])
    noise_floor_multiplier: float = 3.0
    canary_threshold_pct: float = 2.5
    raw_config: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SyntheticValidationResult:
    """Outcome of the 3-point synthetic injection gate for an adapter."""

    adapter_name: str
    benchmark: str
    true_negative_ok: bool
    true_negative_p_value: float
    large_injection_flagged: bool
    large_injection_p_value: float
    large_injection_shift_pct: float
    small_injection_gated: bool
    small_injection_p_value: float
    small_injection_shift_pct: float
    noise_floor_pct: float
    all_passed: bool
