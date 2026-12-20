"""CLI entry point for ``python -m page_one_loop``."""

from __future__ import annotations

from typing import Sequence

from .benchmark import run_benchmark
from .config import build_benchmark_config


def main(argv: Sequence[str] | None = None) -> int:
    config = build_benchmark_config(argv)
    run_benchmark(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
