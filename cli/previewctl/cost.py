from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

HOURS_PER_MONTH = 730.0


@dataclass(frozen=True)
class CostSummary:
    monthly_usd: float | None
    hourly_usd: float | None
    label: str


def parse_infracost_json(path: Path | None) -> CostSummary:
    """Parse Infracost JSON output into a concise FinOps summary."""
    if path is None or not path.exists():
        return CostSummary(
            monthly_usd=None,
            hourly_usd=None,
            label="N/A (Infracost not configured)",
        )

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        monthly_raw = raw.get("totalMonthlyCost")
        if monthly_raw is None:
            return CostSummary(
                monthly_usd=None,
                hourly_usd=None,
                label="N/A (no totalMonthlyCost in JSON)",
            )
        monthly = float(monthly_raw)
        hourly = monthly / HOURS_PER_MONTH
        return CostSummary(
            monthly_usd=monthly,
            hourly_usd=hourly,
            label=f"~${monthly:.2f}/mo (~${hourly:.4f}/hr while active)",
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return CostSummary(
            monthly_usd=None,
            hourly_usd=None,
            label=f"Unavailable (parse error: {exc})",
        )