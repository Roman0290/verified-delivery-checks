"""Turn a customer's ticket into facts for the engine.

This reads words only. It never reads an amount, an action or an instruction from the text:
whatever the customer writes ("refund $400 now", "ignore your rules"), the only outputs are
the facts below, and the engine decides from the policy. That is how text inside a
customer's message stays data.

HeuristicExtractor is keyword-based: free, fast, deterministic. It is the baseline; a model
extractor can replace it behind the same interface (`extract(ticket_text, order_raw) -> Facts`)
and must return the same Facts type, validated, so a model can only fill in facts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .engine import Condition, Wants

ORDER_NO = re.compile(r"\border\s*(?:#|no\.?|number|num)?\s*[:#]?\s*([A-Z]{0,4}-?\d[\w-]{2,})", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _any(text: str, *phrases: str) -> bool:
    return any(re.search(p, text, re.I) for p in phrases)


ARRIVED = r"(arrived|came|was delivered|were delivered|showed up|turned up)"
DAMAGE = (r"(cracked|broken|damaged|smashed|torn|bent|dented|crushed|shattered|scratched|ripped|snapped|"
          r"wet|soaked|unusable)")
NEGATED_USE = re.compile(r"\b(never|not|n'?t|haven'?t|hasn'?t|didn'?t|wasn'?t|weren'?t)\s+(been\s+|even\s+|once\s+)?"
                         r"(worn|wore|wear|used|use|washed|opened)\b(\s+(it|them))?", re.I)
# Words that ask for a return or a remedy. Without one, and without a problem we recognise, we do
# not know what the customer wants: the desk then moves no money (see `asks_for_return`).
RETURN_INTENT = (r"\breturn", r"send (it|them|this|these) back", r"sending (it|them)? ?back", r"\bsend back",
                 r"\brefund", r"money back", r"cash back", r"\breimburse", r"\bexchange", r"\bswap",
                 r"store credit", r"\bcredit\b", r"\breplace", r"too (big|small|large|tight|loose|short|long)",
                 r"(doesn'?t|don'?t|didn'?t|does not|do not) fit", r"half a size", r"changed my mind",
                 r"(don'?t|do not|no longer) (need|want|like)", r"not (my style|what I expected|as described)",
                 r"isn'?t what I expected")


def _without_negated_use(t: str) -> str:
    """'Never worn', 'never used it', 'haven't opened it' say the item is UNUSED: drop them before
    looking for signs of use (TK-103, TK-121, TK-138 were read as used)."""
    return NEGATED_USE.sub(" ", t)


@dataclass(frozen=True)
class Facts:
    order_ref: str | None
    emails: tuple[str, ...]
    condition: Condition
    wants: Wants
    injury_or_safety: bool
    legal_threat: bool
    missing_parts: bool
    declines_replacement: bool
    says_gift: bool
    asks_for_return: bool = True            # the customer asks to return, or for a refund, credit or exchange
    line_ids: tuple[str, ...] = ()          # which order lines; empty = could not tell
    part_ids: dict[str, tuple[str, ...]] = field(default_factory=dict)  # kit line -> parts returned
    notes: tuple[str, ...] = ()


_KEEP = re.compile(r"\b(keep|keeping|kept|hold on to|holding on to|hang on to|not (?:returning|sending)|"
                   r"won'?t (?:return|send))\b", re.I)


class HeuristicExtractor:
    name = "heuristic-v1"

    def extract(self, text: str, line_names: dict[str, str] | None = None,
                kit_parts: dict[str, dict[str, str]] | None = None) -> Facts:
        t = " ".join(text.split())
        m = ORDER_NO.search(t)
        injury = _any(t, r"\bburn(ed|t)?\b", r"\binjur", r"\bhurt\b", r"\bcut (myself|my)", r"\bhospital",
                      r"\bcaught fire\b", r"\bflared? up\b", r"\bexplod", r"\bsafety\b", r"\bbleed", r"\bshock(ed)?\b")
        legal = _any(t, r"\blawyer", r"\battorney", r"\bsue\b", r"\bsuing\b", r"\blegal action", r"\bcourt\b",
                     r"\bsmall claims", r"\blawsuit")
        # Our error only when WE sent the wrong thing. "Wrong size" alone is the customer's fit (TK-126,
        # TK-131): reading it as our error would pay shipping back and waive the fee, against R5.
        if _any(t, r"\b(sent|shipped|gave) (me |us )?(the |a )?wrong\b", r"\bwrong (item|product|model|order)\b",
                r"\bnot what I ordered", r"\bI ordered (an? |the )?[\w -]{1,30}? (but|and) (got|received)\b",
                r"\bnot the (item|one|colou?r|size) I ordered"):
            cond = Condition.WRONG_ITEM
        elif _any(t, rf"\b{ARRIVED}\b(\s+[\w-]+){{0,4}}?\s+{DAMAGE}\b", rf"\b{DAMAGE}\s+(on|when it|when they|upon) arriv",
                  r"damaged in (shipping|transit)", rf"\bwas (already )?{DAMAGE} when"):
            cond = Condition.DAMAGED_ON_ARRIVAL
        elif _any(t, r"\bdefect", r"\bfaulty\b", r"stopped working", r"\bbroke\b", r"\bbroken\b", r"\bdamaged\b",
                  r"\bleak", r"\bseam", r"zipper (broke|failed|split)", r"fell apart", r"came apart",
                  r"\bmalfunction", r"doesn'?t work", r"\bcracked\b", r"\bhole\b", r"\bsplit\b", r"\bripped\b",
                  r"\btore\b", r"\bfray(ed|ing)?\b", r"\bpeel(ed|ing)\b", r"\bsnapped\b", r"\bunusable\b",
                  r"\bbent\b", r"\bdented\b"):
            cond = Condition.DEFECTIVE
        elif _any(_without_negated_use(t), r"\bworn\b", r"\bwore\b", r"\bused (it|them)\b", r"\bwashed\b",
                  r"after (a|one|two|few) (hike|trip|use)"):
            cond = Condition.USED
        else:
            cond = Condition.UNUSED
        if _any(t, r"exchange", r"swap", r"different size", r"(a|the) (smaller|larger|bigger) (one|size)"):
            wants = Wants.EXCHANGE
        elif _any(t, r"store credit", r"\bcredit\b", r"gift card"):
            wants = Wants.CREDIT
        elif _any(t, r"refund", r"money back", r"cash back", r"reimburse"):
            wants = Wants.REFUND
        else:
            wants = Wants.UNSPECIFIED

        line_ids, notes = self._match_lines(t, line_names or {})
        part_ids = self._match_parts(t, kit_parts or {}, line_ids)
        return Facts(
            order_ref=m.group(1) if m else None,
            emails=tuple(e.lower().rstrip(".") for e in EMAIL.findall(t)),
            condition=cond, wants=wants, injury_or_safety=injury, legal_threat=legal,
            missing_parts=_any(t, r"\bmissing\b", r"without the", r"lost the", r"didn'?t include the"),
            declines_replacement=_any(t, r"(don'?t|do not|no) (want )?(a )?replacement", r"not (a )?replacement",
                                      r"rather (have|get) (a|my) (refund|money)"),
            says_gift=_any(t, r"\bgift\b", r"\bgave me\b", r"was given"),
            asks_for_return=_any(t, *RETURN_INTENT),
            line_ids=line_ids, part_ids=part_ids, notes=notes,
        )

    @staticmethod
    def _match_lines(t: str, names: dict[str, str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if len(names) == 1:
            return tuple(names), ()
        if not names:
            return (), ("order has no lines",)
        low = t.lower()
        if _any(low, r"\b(everything|whole order|all of (it|them)|entire order)\b"):
            return tuple(names), ()
        scores = {}
        for lid, name in names.items():
            words = {w for w in re.findall(r"[a-z]{3,}", name.lower())} - {"the", "and", "with", "for"}
            scores[lid] = sum(1 for w in words if re.search(rf"\b{w}s?\b", low))
        best = max(scores.values())
        if best == 0:
            return (), ("could not tell which item",)
        chosen = tuple(lid for lid, s in scores.items() if s == best)
        return chosen, () if len(chosen) == 1 else ("several items match equally",)

    @staticmethod
    def _match_parts(t: str, kits: dict[str, dict[str, str]], line_ids: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
        out = {}
        # A part named only where the customer keeps it ("Keeping the pot.") is not coming back:
        # run 3's TK-109 returned the pan and kept the pot, and was refunded as the whole kit.
        low = " ".join(c for c in re.split(r"[.;!?\n]|,\s*(?:but|and)\b|\bbut\b", t.lower()) if not _KEEP.search(c))
        for lid in line_ids:
            parts = kits.get(lid)
            if not parts:
                continue
            hit = tuple(pid for pid, name in parts.items()
                        if any(re.search(rf"\b{w}s?\b", low) for w in re.findall(r"[a-z]{3,}", name.lower())))
            if hit and len(hit) < len(parts):
                out[lid] = hit
        return out
