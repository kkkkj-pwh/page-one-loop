"""Seeded deterministic generator for realistic release-note entries."""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

_CATEGORIES = (
    "feature",
    "fix",
    "performance",
    "security",
    "observability",
    "deprecation",
)

_COMPONENTS = (
    "telemetry pipeline",
    "batch indexer",
    "cursor pagination API",
    "token budget guard",
    "webhook dispatcher",
    "trace exporter",
    "query planner",
    "span attribute sanitizer",
    "artifact cache",
    "schema validator",
    "retry scheduler",
    "ingestion gateway",
)

_VERBS = (
    "Eliminated",
    "Hardened",
    "Reduced",
    "Introduced",
    "Streamlined",
    "Stabilized",
    "Refactored",
    "Automated",
    "Standardized",
    "Tightened",
)

_OUTCOMES = (
    "tail latency under burst traffic",
    "silent contract drift between client and server",
    "memory pressure during wide historical backfills",
    "duplicate event delivery during rolling restarts",
    "unbounded context expansion in multi-step workflows",
    "cold-start overhead across regional collectors",
    "false-positive alerts during schema migrations",
    "serialization cost on nested diagnostic payloads",
    "ambiguity in error classification for downstream tooling",
    "throughput bottlenecks on concurrent archive reads",
)

_IMPACTS = (
    "Operators can now inspect exact request metadata and correlation identifiers without enabling raw payload capture in restricted environments.",
    "Integration tests verify backward compatibility across rolling deployments while rejecting unknown parameters when strict validation mode is enabled.",
    "Benchmarks across staging workloads showed more predictable memory bounds, faster convergence on multi-page reads, and cleaner retry telemetry.",
    "Migration notes recommend reviewing custom client wrappers and confirming that canonical field names are used before the next minor release.",
    "Diagnostic attributes now record pagination state, schema mismatches, and item deduplication ratios directly on the enclosing execution span.",
)

_ROLLOUT_NOTES = (
    "Rollout completed progressively across canary, regional, and global cohorts with automatic rollback thresholds monitoring error rate and latency.",
    "Feature flags default to enabled for new deployments while legacy workspaces retain existing behavior until the scheduled opt-in review completes.",
    "Documentation examples, SDK snippets, and alert runbooks have been updated to match the validated request contract and expected response shapes.",
    "Follow-up telemetry audits confirmed stable serialization overhead, consistent ordering across page boundaries, and zero regressions in archive fidelity.",
)


@dataclass(frozen=True)
class ReleaseNote:
    """A single release-note record in the synthetic archive corpus."""

    id: str
    version: str
    released_at: str
    category: str
    title: str
    summary: str
    body: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "released_at": self.released_at,
            "category": self.category,
            "title": self.title,
            "summary": self.summary,
            "body": self.body,
        }

    def compact(self) -> dict[str, str]:
        """Minimal representation stored in compacted LLM context."""
        return {"id": self.id, "title": self.title}


def generate_release_notes(size: int = 30, seed: int = 42) -> list[ReleaseNote]:
    """Generate `size` deterministic release notes (~850-900 chars each when serialized)."""
    if size < 0:
        raise ValueError("size must be >= 0")

    rng = random.Random(seed)
    base_date = date(2026, 12, 1)
    notes: list[ReleaseNote] = []

    for idx in range(size):
        major = 2 + (idx // 20)
        minor = (idx // 5) % 4
        patch = idx % 5
        version = f"v{major}.{minor}.{patch}"
        released_at = (base_date - timedelta(days=idx * 4)).isoformat()
        category = _CATEGORIES[rng.randrange(len(_CATEGORIES))]
        component = _COMPONENTS[rng.randrange(len(_COMPONENTS))]
        verb = _VERBS[rng.randrange(len(_VERBS))]
        outcome = _OUTCOMES[rng.randrange(len(_OUTCOMES))]
        impact_a = _IMPACTS[rng.randrange(len(_IMPACTS))]
        impact_b = _IMPACTS[rng.randrange(len(_IMPACTS))]
        while impact_b == impact_a:
            impact_b = _IMPACTS[rng.randrange(len(_IMPACTS))]
        rollout = _ROLLOUT_NOTES[rng.randrange(len(_ROLLOUT_NOTES))]
        ticket = rng.randint(1000, 9999)

        title = f"{verb} {component} ({version})"
        summary = (
            f"{verb} {component} to address {outcome}; tracked under REL-{ticket}."
        )
        body = (
            f"This {category} release updates the {component} subsystem to reduce "
            f"{outcome} across sustained production workloads. {impact_a} "
            f"{impact_b} {rollout} Verification suite REL-{ticket} covered "
            f"boundary pagination, deterministic replay, and structured trace "
            f"emission under synthetic load."
        )
        notes.append(
            ReleaseNote(
                id=f"rn-{idx + 1:03d}",
                version=version,
                released_at=released_at,
                category=category,
                title=title,
                summary=summary,
                body=body,
            )
        )

    return notes
