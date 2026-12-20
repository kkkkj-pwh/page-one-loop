"""Configuration dataclasses, .env loading, and CLI parsing."""

from __future__ import annotations

import argparse
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Sequence

RunMode = Literal["before", "after"]
BenchmarkMode = Literal["both", "before", "after"]


def load_env_file(path: Path = Path(".env")) -> None:
    """Populate os.environ from a simple KEY=VALUE .env file without overriding existing vars."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _clean_env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def generate_run_id() -> str:
    """Return a short unique identifier for tracing conversation correlation."""
    return uuid.uuid4().hex[:8]


@dataclass(frozen=True)
class RunConfig:
    """Configuration for a single agent execution ('before' or 'after')."""

    mode: RunMode
    seed: int = 42
    dataset_size: int = 30
    page_size: int = 5
    max_steps: int = 20
    circuit_breaker_threshold: int = 2
    sentry_dsn: str | None = None
    sentry_environment: str = "development"
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    model_name: str | None = None
    run_id: str = field(default_factory=generate_run_id)

    @property
    def conversation_id(self) -> str:
        return f"page-one-loop-{self.mode}-{self.run_id}"

    @property
    def uses_openai_planner(self) -> bool:
        return bool(self.openai_api_key and self.openai_base_url and self.model_name)


@dataclass(frozen=True)
class BenchmarkConfig:
    """Configuration for running the benchmark CLI."""

    mode: BenchmarkMode = "both"
    seed: int = 42
    dataset_size: int = 30
    page_size: int = 5
    max_steps: int = 20
    circuit_breaker_threshold: int = 2
    output_path: Path = Path("results.json")
    sentry_dsn: str | None = None
    sentry_environment: str = "development"
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    model_name: str | None = None

    def to_run_config(self, mode: RunMode, *, run_id: str | None = None) -> RunConfig:
        return RunConfig(
            mode=mode,
            seed=self.seed,
            dataset_size=self.dataset_size,
            page_size=self.page_size,
            max_steps=self.max_steps,
            circuit_breaker_threshold=self.circuit_breaker_threshold,
            sentry_dsn=self.sentry_dsn,
            sentry_environment=self.sentry_environment,
            openai_api_key=self.openai_api_key,
            openai_base_url=self.openai_base_url,
            model_name=self.model_name,
            run_id=run_id or generate_run_id(),
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="page_one_loop",
        description=(
            "Run the Release-Notes Archivist Agent benchmark comparing the buggy "
            "'page_token' loop (before) against the validated, compacted fix (after)."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("both", "before", "after"),
        default="both",
        help="Which agent mode(s) to execute (default: both).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for deterministic dataset generation (default: 42).",
    )
    parser.add_argument(
        "--dataset-size",
        type=int,
        default=30,
        help="Number of synthetic release notes in the corpus (default: 30).",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=5,
        help="Number of release notes returned per page (default: 5).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=20,
        help="Maximum model/tool iterations before aborting (default: 20).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("results.json"),
        help="Output path for benchmark JSON results (default: results.json).",
    )
    return parser


def build_benchmark_config(argv: Sequence[str] | None = None) -> BenchmarkConfig:
    """Load optional .env variables, parse CLI flags, and build a BenchmarkConfig."""
    load_env_file()
    args = build_parser().parse_args(argv)
    if args.dataset_size < 1:
        raise ValueError("--dataset-size must be >= 1")
    if args.page_size < 1:
        raise ValueError("--page-size must be >= 1")
    if args.max_steps < 1:
        raise ValueError("--max-steps must be >= 1")

    return BenchmarkConfig(
        mode=args.mode,
        seed=args.seed,
        dataset_size=args.dataset_size,
        page_size=args.page_size,
        max_steps=args.max_steps,
        output_path=args.output,
        sentry_dsn=_clean_env("SENTRY_DSN"),
        sentry_environment=_clean_env("SENTRY_ENVIRONMENT") or "development",
        openai_api_key=_clean_env("OPENAI_API_KEY"),
        openai_base_url=_clean_env("OPENAI_BASE_URL"),
        model_name=_clean_env("MODEL_NAME"),
    )
