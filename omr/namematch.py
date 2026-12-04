"""Decide what goes in the Name column, and cross-check the symbol number.

A machine read of handwriting is never authority here. What it is good for is
two things the scanner could not do before:

* **Choosing among names that already exist.** Matching a noisy read against a
  known roster of a few hundred names is a far easier problem than reading it
  cold - one wrong character out of fifteen still lands on the right candidate
  by a wide margin - so with a roster loaded the published name stays the
  roster's spelling and the read only picks the row.
* **Catching a mis-read symbol number.** The symbol number and the name are
  written independently by the same candidate. If the bubbles say 12345678 but
  the name row reads nothing like the roster's name for 12345678, then one of
  the two was read wrong, and that is exactly the failure that silently
  attaches a score to the wrong person. Nothing else in the pipeline can see
  it, because a mis-read digit still produces a perfectly valid symbol number.

Without a roster the read is still reported, in its own column, marked as a
machine read with its shaky characters bracketed - never as the candidate's
confirmed name.
"""
from __future__ import annotations

from dataclasses import dataclass

# Below this similarity the name on the sheet is treated as disagreeing with
# the roster. Set from what a bad-but-correct read looks like: around three
# wrong characters in a fifteen-character name still scores about 0.80, while
# two genuinely different Nepali names rarely reach 0.60.
AGREE_THRESHOLD = 0.62
# A read has to beat the runner-up by this much before it is allowed to pick a
# roster row on its own, so a name with near-twins on the list is left for a
# human instead of being assigned by a coin toss.
MARGIN = 0.08


@dataclass
class NameResult:
    """What to publish for one sheet, and why."""

    name: str = ""           # the name for the Name column ("" = unknown)
    read: str = ""           # raw transcription of the handwriting
    marked_read: str = ""    # transcription with low-confidence chars bracketed
    source: str = ""         # roster | roster-confirmed | sheet | ""
    similarity: float = 0.0  # read vs the published name, 0-1
    agrees: bool | None = None   # None = nothing to compare against
    note: str = ""           # operator-facing explanation when something is off


def squash(s: str) -> str:
    """Reduce a name to comparable form: uppercase letters only.

    Spaces, dots and initials are dropped because they are exactly what differs
    between a roster ("RAMESH BAHADUR K C") and a boxed name row where the
    candidate ran out of boxes or spaced words differently.
    """
    return "".join(ch for ch in str(s or "").upper() if ch.isalpha())


def similarity(a: str, b: str) -> float:
    """1.0 for identical, 0.0 for nothing in common - normalised edit distance."""
    a, b = squash(a), squash(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return 1.0 - prev[-1] / max(len(a), len(b))


def best_match(read: str, candidates: dict[str, str]) -> tuple[str, str, float, float]:
    """Closest roster entry to a read.

    ``candidates`` maps symbol number -> name. Returns
    ``(symbol, name, score, margin_over_runner_up)``.
    """
    best_sym = best_name = ""
    best = second = 0.0
    for sym, nm in candidates.items():
        sc = similarity(read, nm)
        if sc > best:
            best, second = sc, best
            best_sym, best_name = sym, nm
        elif sc > second:
            second = sc
    return best_sym, best_name, best, best - second


def resolve(symbol: str, read: str, marked_read: str, confidence: float,
            roster_name: str | None,
            roster_all: dict[str, str] | None = None) -> NameResult:
    """Combine the roster and the handwriting read into one answer.

    ``roster_name`` is the roster's name for this sheet's symbol number, or
    None when there is no roster or the number is not on it.
    """
    res = NameResult(read=read, marked_read=marked_read)

    # --- roster has this symbol number: its spelling wins, but check it ----
    if roster_name:
        res.name, res.source = roster_name, "roster"
        if not read:
            return res
        res.similarity = similarity(read, roster_name)
        res.agrees = res.similarity >= AGREE_THRESHOLD
        if res.agrees:
            res.source = "roster-confirmed"
        else:
            res.note = (
                f"the name written on the sheet reads '{read}' but the "
                f"candidate list has '{roster_name}' for symbol {symbol} - "
                f"check the symbol number was read correctly"
            )
        return res

    # --- no roster row for this number ------------------------------------
    if not read:
        return res

    if roster_all:
        sym, nm, score, margin = best_match(read, roster_all)
        if score >= AGREE_THRESHOLD and margin >= MARGIN:
            # The handwriting matches somebody on the list - just not the
            # candidate this sheet's symbol number points at.
            res.name, res.source = "", "sheet"
            res.similarity = score
            res.agrees = False
            res.note = (
                f"symbol {symbol} is not on the candidate list, but the name "
                f"written on the sheet ('{read}') matches '{nm}' at symbol "
                f"{sym} - the symbol number was probably mis-read"
            )
            res.read = read
            return res

    res.name, res.source = read, "sheet"
    res.similarity = confidence
    res.note = "name transcribed from the sheet - not confirmed against a list"
    return res
