"""Accuracy validation harness.

Runs the reader over a set of sheets whose true content is known and reports
per-bubble, per-question and per-sheet accuracy, split by whether the reader
was confident or flagged the item for a human.

The number that matters for a high-stakes exam is **silent error rate**: items
the reader answered confidently *and got wrong*. Flagged items are not errors
- they are routed to a human by design.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .loader import iter_pages
from .pipeline import prepare_sheet
from .score import OK, read_sheet
from .template import Template


@dataclass
class ValidationReport:
    sheets: int = 0
    registered: int = 0
    roll_correct: int = 0
    roll_flagged: int = 0
    roll_wrong: int = 0
    q_total: int = 0
    q_correct: int = 0
    q_flagged: int = 0
    q_wrong: int = 0
    failures: list[str] = field(default_factory=list)

    @property
    def silent_error_rate(self) -> float:
        confident = self.q_correct + self.q_wrong
        return self.q_wrong / confident if confident else 0.0

    @property
    def question_accuracy(self) -> float:
        return self.q_correct / self.q_total if self.q_total else 0.0

    @property
    def roll_accuracy(self) -> float:
        return self.roll_correct / self.sheets if self.sheets else 0.0

    def render(self) -> str:
        L = [
            "=" * 62,
            "OMR READER VALIDATION",
            "=" * 62,
            f"sheets                 : {self.sheets}",
            f"registered ok          : {self.registered}/{self.sheets}",
            "",
            f"symbol numbers correct : {self.roll_correct}/{self.sheets} "
            f"({self.roll_accuracy * 100:.2f}%)",
            f"  flagged for review   : {self.roll_flagged}",
            f"  SILENTLY WRONG       : {self.roll_wrong}",
            "",
            f"questions total        : {self.q_total}",
            f"  read correctly       : {self.q_correct} "
            f"({self.question_accuracy * 100:.3f}%)",
            f"  flagged for review   : {self.q_flagged}",
            f"  SILENTLY WRONG       : {self.q_wrong}",
            "",
            f"silent error rate      : {self.silent_error_rate * 100:.4f}%  "
            f"(target: < 0.05%)",
            "=" * 62,
        ]
        if self.failures:
            L.append("failures:")
            L += [f"  - {f}" for f in self.failures[:20]]
        return "\n".join(L)


def validate(scans: Path, truth_path: Path, tpl: Template, cfg: Config,
             ref=None) -> ValidationReport:
    truth = json.loads(Path(truth_path).read_text(encoding="utf-8"))
    rep = ValidationReport()

    for page in iter_pages(Path(scans), cfg):
        gt = truth.get(page.name)
        if gt is None:
            continue
        rep.sheets += 1
        reg, ink, print_mask = prepare_sheet(page.image, tpl, cfg)
        if reg.failed:
            rep.failures.append(f"{page.name}: registration failed ({reg.score:.2f})")
            continue
        rep.registered += 1
        reading = read_sheet(ink, print_mask, tpl, cfg, ref)

        # --- symbol number ---
        if reading.roll.value is None:
            rep.roll_flagged += 1
        elif reading.roll.value == gt["roll"]:
            rep.roll_correct += 1
        else:
            rep.roll_wrong += 1
            rep.failures.append(
                f"{page.name}: roll read {reading.roll.value} expected {gt['roll']}"
            )

        # --- answers ---
        for q in reading.questions:
            want = gt["answers"][q.index] if q.index < len(gt["answers"]) else None
            rep.q_total += 1
            if q.status != OK:
                # Blank that we called blank is a correct read, not a flag.
                if want is None and q.status == "BLANK":
                    rep.q_correct += 1
                else:
                    rep.q_flagged += 1
                continue
            if q.choice == want:
                rep.q_correct += 1
            else:
                rep.q_wrong += 1
                if len(rep.failures) < 40:
                    rep.failures.append(
                        f"{page.name}: Q{q.index + 1} read {q.choice} expected {want} "
                        f"(fills={[round(f, 2) for f in q.fills]})"
                    )
    return rep
