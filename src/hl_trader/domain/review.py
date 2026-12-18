from dataclasses import dataclass

from hl_trader.domain.numbers import round_metric
from hl_trader.domain.verdict import Verdict


@dataclass(frozen=True)
class Decision:
    selected: bool
    score: float
    confidence: float
    failed_checks: tuple[str, ...]

    @classmethod
    def from_verdict(cls, verdict: Verdict) -> "Decision":
        return cls(
            verdict.selected,
            verdict.score.value,
            verdict.confidence.value,
            tuple(check.criterion.value for check in verdict.failed_checks),
        )


def review_reasons(previous: Decision, verdict: Verdict) -> list[str]:
    reasons: list[str] = []
    if previous.selected != verdict.selected:
        if verdict.selected:
            reasons.extend(previous.failed_checks or ("style",))
        else:
            reasons.extend(check.criterion.value for check in verdict.failed_checks)
            if not verdict.followable_style:
                reasons.append("style")
    if round_metric(abs(previous.score - verdict.score.value)) >= 0.1:
        reasons.append("score_change")
    if round_metric(abs(previous.confidence - verdict.confidence.value)) >= 0.1:
        reasons.append("confidence_change")
    return reasons
