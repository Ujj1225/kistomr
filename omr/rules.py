"""The marking rules, stated in one auditable place.

For a public entrance examination the rules by which a sheet is read must be
reviewable by people who do not read Python. Everything that decides whether a
mark counts lives here, and nothing else in the codebase makes that decision.

THE RULES
=========

R1. ONE ANSWER PER QUESTION
    A question is answered by darkening exactly one of the four bubbles.

R2. WHAT COUNTS AS A FILLED BUBBLE
    A bubble is filled when more than half of its inner area is darkened
    (>= `decisive_threshold`, default 50%). Only the area *inside* the printed
    ring is measured, and the ink that the sheet itself is printed with is
    subtracted first, so the pre-printed letter (a/b/c/d) is never mistaken
    for the candidate's mark.

R3. EXACTLY ONE BUBBLE OVER HALF -> ACCEPTED
    If one bubble is more than half filled and no other bubble in that row
    even reaches `filled_threshold` (45%), the answer is accepted outright.

R4. TWO OR MORE BUBBLES FILLED -> REJECTED (ZERO)
    If two or more bubbles in a row reach `filled_threshold`, the question is
    treated as over-marked and scores zero. The reader never guesses which one
    the candidate "meant", including when one mark is darker than the other.

R5. NO BUBBLE MARKED -> BLANK (ZERO)
    If no bubble reaches `blank_threshold` (15%), the question is unanswered
    and scores zero.

R6. ANYTHING IN BETWEEN -> FLAGGED, NEVER GUESSED
    A single faint mark, a partial fill, or an incomplete erasure that leaves
    two comparable marks produces no answer. The question is flagged and the
    sheet is routed to a human. A flag is not an error - it is the reader
    refusing to invent an answer it cannot see.

R7. MARGIN TEST
    Below the half-filled line, a mark is only accepted if it beats the next
    darkest bubble in the row by `min_margin` (12 percentage points). This is
    what stops a smudge, a stray dot or a rubbed-out answer from being read as
    a confident choice.

R8. SYMBOL (ROLL) NUMBER
    The same rules apply to each of the 8 columns, which carry digits printed
    1,2,...,9,0 from top to bottom. All 8 columns must resolve cleanly. If any
    column is blank, over-marked or ambiguous, the sheet is sent to manual
    review: a score cannot be published against an unidentified candidate.

R9. SHEETS THAT CANNOT BE ALIGNED ARE NEVER SCORED
    If a sheet cannot be registered against the template with sufficient
    confidence, it is refused and listed for manual handling. It is never
    scored on a best-effort basis.

R10. SCORING
    +1 for a correct answer. 0 for wrong, blank, over-marked or flagged.
    No negative marking. (All four values are configurable.)

R11. DUPLICATE SYMBOL NUMBERS
    If two sheets resolve to the same symbol number, both are flagged. This
    normally means a mis-read digit or a genuinely duplicated sheet, and a
    human must decide before results are published.

R12. THE ANSWER KEY IS HELD TO A STRICTER STANDARD
    Every question on the master key must read cleanly. A key with any
    unreadable question is rejected outright rather than silently scoring 850
    candidates against a hole. A key typed into Excel is held to the same
    standard: every question from 1 to N exactly once, each a valid letter.

R13. EXAMS SHORTER THAN THE SHEET
    If the key covers only questions 1..N of a longer sheet, the exam is N
    questions long: bubbles after N are ignored and never send a sheet to
    review. The operator must confirm N before a batch runs.
"""
from __future__ import annotations

import numpy as np

from .config import Config

# Outcome labels shared with omr.score
OK = "OK"
BLANK = "BLANK"
MULTI = "MULTI"
AMBIGUOUS = "AMBIGUOUS"


def classify(fills: np.ndarray, cfg: Config) -> tuple[int | None, str, float]:
    """Apply R2-R7 to one row of bubble fill ratios.

    Returns (chosen index or None, status, margin).
    """
    order = np.argsort(fills)[::-1]
    top_i = int(order[0])
    top = float(fills[top_i])
    second = float(fills[int(order[1])]) if len(fills) > 1 else 0.0
    margin = top - second

    n_filled = int((fills >= cfg.filled_threshold).sum())

    # R4: over-marked -> rejected, no guessing.
    if n_filled > 1:
        min_fill = getattr(cfg, "multi_min_fill", None)
        if min_fill is not None and second < min_fill:
            # One clear mark and a weaker one: not two answers for certain.
            return None, AMBIGUOUS, margin
        return None, MULTI, margin

    # R3: exactly one bubble more than half filled -> accepted outright.
    if top >= cfg.decisive_threshold and n_filled == 1:
        return top_i, OK, margin

    # R5: nothing marked.
    if top < cfg.blank_threshold:
        return None, BLANK, margin

    # R7: accept only with a clear margin over the runner-up.
    if top >= cfg.filled_threshold and margin >= cfg.min_margin:
        return top_i, OK, margin

    # R6: everything else goes to a human.
    return None, AMBIGUOUS, margin


def rule_summary() -> list[tuple[str, str]]:
    """(id, one-line description) pairs, for the GUI and the README."""
    return [
        ("R1", "One answer per question."),
        ("R2", "A bubble counts as filled when more than half of it is darkened."),
        ("R3", "Exactly one bubble over half filled is accepted outright."),
        ("R4", "Two or more bubbles filled: question rejected, scores zero."),
        ("R5", "No bubble marked: blank, scores zero."),
        ("R6", "Faint or contested marks are flagged for a human, never guessed."),
        ("R7", "Below the half line, a mark must beat the runner-up by 12 points."),
        ("R8", "All 8 symbol-number columns must read cleanly or the sheet is reviewed."),
        ("R9", "A sheet that cannot be aligned is never scored."),
        ("R10", "+1 correct; 0 for blank, over-marked or flagged; wrong = 0 unless negative marking is set in Settings."),
        ("R11", "Duplicate symbol numbers are flagged for a human."),
        ("R12", "The answer key must read perfectly or it is rejected."),
        ("R13", "A key for questions 1..N marks only those N; the rest of the sheet is ignored."),
    ]
