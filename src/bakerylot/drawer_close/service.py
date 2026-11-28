from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .contracts import SaleSlip, MarkdownWindow, RecordError, Rejection
from .analysis import batch_close, receipt_totals, revision_key


@dataclass(frozen=True, slots=True)
class Intake:
    records: tuple[SaleSlip, ...]
    rejected: tuple[Rejection, ...]
    read_count: int

    @property
    def accepted_count(self) -> int:
        return len(self.records)

    def rejection_counts(self) -> dict[str, int]:
        return dict(sorted(Counter(item.reason for item in self.rejected).items()))

    def evidence(self) -> dict:
        return {
            "read": self.read_count,
            "accepted": self.accepted_count,
            "excluded": len(self.rejected),
            "reason_counts": self.rejection_counts(),
            "rejected": [item.evidence() for item in self.rejected],
        }


def inspect(documents: Iterable[Mapping]) -> Intake:
    accepted: list[SaleSlip] = []
    refused: list[Rejection] = []
    read_count = 0
    for read_count, document in enumerate(documents, start=1):
        try:
            entry = SaleSlip.parse(document)
        except RecordError as exc:
            raw_key = document.get('slip') if isinstance(document, Mapping) else None
            identifier = str(raw_key)[:140] if raw_key is not None else ""
            refused.append(Rejection(read_count, identifier, exc.field, exc.reason))
        else:
            accepted.append(entry)
    return Intake(tuple(accepted), tuple(refused), read_count)


@dataclass(frozen=True, slots=True)
class WindowIntake:
    records: tuple[MarkdownWindow, ...]
    rejected: tuple[Rejection, ...]
    read_count: int

    @property
    def accepted_count(self) -> int:
        return len(self.records)

    def evidence(self) -> dict:
        return {
            "read": self.read_count,
            "accepted": self.accepted_count,
            "excluded": len(self.rejected),
            "rejected": [item.evidence() for item in self.rejected],
        }


def inspect_windows(documents: Iterable[Mapping]) -> WindowIntake:
    accepted: list[MarkdownWindow] = []
    refused: list[Rejection] = []
    read_count = 0
    for read_count, document in enumerate(documents, start=1):
        try:
            entry = MarkdownWindow.parse(document)
        except RecordError as exc:
            raw_key = document.get('lot') if isinstance(document, Mapping) else None
            identifier = str(raw_key)[:140] if raw_key is not None else ""
            refused.append(Rejection(read_count, identifier, exc.field, exc.reason))
        else:
            accepted.append(entry)
    return WindowIntake(tuple(accepted), tuple(refused), read_count)


from .cashbook import rollup, coupon_amounts
from .markdown_net import settle_markdown_lots, net_revenue_summary, select_estimator, lot_markdown
