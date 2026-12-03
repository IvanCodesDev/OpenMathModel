"""Compare plan pairs in both presentation orders and retain their grounded ballots."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from functools import partial
from itertools import combinations
from typing import Any

PROMPT_ID = "model_planning.tournament"
_FIELDS = ("name", "approach", "steps", "risks", "language")
Judge = Callable[
    [dict[str, str], Callable[[dict[str, Any]], list[str]]],
    tuple[dict[str, Any] | None, int, str | None],
]


def _quote_references(card: Mapping[str, Any], side: str) -> dict[str, str]:
    """References identify an exact passage on one side of this ballot."""
    refs = {}
    for key in ("approach", "steps", "risks"):
        value = card.get(key)
        entries = enumerate(value) if isinstance(value, list) else [(None, value)]
        for index, text in entries:
            if isinstance(text, str) and text.strip():
                suffix = "" if index is None else f"[{index}]"
                refs[f"{side}.{key}{suffix}"] = text.strip()[:160]
    return refs


def _ballot_errors(
    reply: Mapping[str, Any],
    candidates: Sequence[dict[str, Any]],
    refs: Mapping[str, Mapping[str, str]] | None = None,
) -> list[str]:
    if reply.get("choice") not in ("left", "right", "tie"):
        return ["choice must be left, right or tie"]
    reason = reply.get("reason")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        return ["Give a concise reason within 500 characters"]
    for field, card in zip(("left_quote", "right_quote"), candidates, strict=True):
        quote = reply.get(field)
        if refs and isinstance(quote, str):
            quote = refs[field].get(quote.strip(), quote)
        passages = [
            item
            for value in card.values()
            for item in (value if isinstance(value, list) else [value])
            if isinstance(item, str)
        ]
        if (
            not isinstance(quote, str)
            or not 1 <= len(quote.strip()) <= 160
            or not any(quote.strip() in text for text in passages)
        ):
            return [f"{field} must quote a passage from the corresponding candidate"]
    return []


def _cards(plans: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {p["id"]: {k: p[k] for k in _FIELDS if k in p} for p in plans}


def _decision(
    cards: dict[str, dict[str, Any]], original: str, ballots: list[dict[str, Any]]
) -> dict[str, Any]:
    scores: Counter[str] = Counter()
    for first, second in zip(ballots[::2], ballots[1::2], strict=True):
        if {first["outcome"], second["outcome"]} == {"left", "right"}:
            selected_id = first["left_id"] if first["outcome"] == "left" else first["right_id"]
            scores[selected_id] += 1
    winner = next((key for key, wins in scores.items() if wins == len(cards) - 1), None)
    if len(cards) < 2:
        status = "single_candidate"
    elif any(b["outcome"] == "unavailable" for b in ballots):
        status = "incomplete"
    elif winner is None:
        status = "no_consensus"
    else:
        status = "decided"
    return {
        "status": status,
        "original_plan_id": original,
        "recommended_plan_id": winner if status == "decided" else original,
        "ballots": ballots,
    }


def _orders(cards: dict[str, dict[str, Any]]) -> Iterator[tuple[str, str]]:
    for a, b in combinations(cards, 2):
        yield a, b
        yield b, a


def compare_plans(
    plans: Sequence[Mapping[str, Any]], original: str, context: str, judge: Judge
) -> tuple[dict[str, Any], int]:
    cards = _cards(plans)
    ballots = []
    calls = 0
    for left, right in _orders(cards):
        pair = [cards[left], cards[right]]
        refs = {
            f"{side}_quote": _quote_references(card, side)
            for side, card in zip(("left", "right"), pair, strict=True)
        }
        payload = {
            "context": context,
            "candidates": json.dumps({"left": pair[0], "right": pair[1]}, ensure_ascii=False),
        }
        answer, attempts, _ = judge(payload, partial(_ballot_errors, candidates=pair, refs=refs))
        calls += attempts
        ballot: dict[str, Any] = {"left_id": left, "right_id": right, "attempts": attempts}
        if answer is None:
            ballot["outcome"] = "unavailable"
        else:
            ballot.update(
                outcome=answer["choice"],
                reason=answer["reason"].strip(),
                **{
                    field: lookup.get(answer[field].strip(), answer[field].strip())
                    for field, lookup in refs.items()
                },
            )
        ballots.append(ballot)
    return _decision(cards, original, ballots), calls


def verified_ledger(raw: Any, plans: Sequence[Mapping[str, Any]], recommended: str) -> bool:
    """Replay an archived decision against the plan text that was actually reviewed."""
    cards = _cards(plans)
    if not isinstance(raw, dict) or not 1 <= len(cards) == len(plans) <= 3:
        return False
    original = raw.get("original_plan_id")
    ballots = raw.get("ballots")
    orders = list(_orders(cards))
    if (
        not isinstance(original, str)
        or original not in cards
        or not isinstance(ballots, list)
        or len(orders) != len(ballots)
    ):
        return False
    for (left, right), row in zip(orders, ballots, strict=True):
        if not isinstance(row, dict) or (row.get("left_id"), row.get("right_id")) != (left, right):
            return False
        if row.get("outcome") != "unavailable" and _ballot_errors(
            {**row, "choice": row.get("outcome")}, [cards[left], cards[right]]
        ):
            return False
    return raw == _decision(cards, original, ballots) and raw["recommended_plan_id"] == recommended
