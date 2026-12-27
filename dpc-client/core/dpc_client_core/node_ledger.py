"""The node ledger: one usage row per model call, written by the node that ran it.

ADR-041 D3. An agent's call, a peer's call and a gateway client's call all spend
the same node's card and the same node's vendor key, so the record of a call is
kept by the node, not by the caller. A row says who called (`caller`,
`caller_kind`), what ran (`alias`, `model`, `route`), what it took
(`prompt_tokens`, `completion_tokens`, `thinking_tokens`, `duration_s`), whose
numbers those are (`counts_source`), whether `completion_tokens` already holds
the reasoning (`output_includes_thinking`: `includes` | `excludes` | `unknown`,
set where the count was made; a row written before the column reads as
`unknown`), where the thinking count came from (`thinking_source`: `engine` |
`estimated` | null for a node that said nothing; under `includes` the count is
clamped to `completion_tokens` and marked `estimated` rather than written
larger than the total it is inside), at which reasoning effort the call actually ran (`served_effort`:
one word of the shared scale off/low/medium/high/max, the host's word after its
clamp — on the host's own row from the clamp, on the requester's row from the
wire; None means no effort control was applied, which is not `off`, and a row
written before the column reads as None), whether the node at the other end of
the call had its key proved and over which tier (`peer_proved`,
`peer_connection_type`; see `usage_row` for what «proved» means on each side),
what the engine said about the round (`ENGINE_FIELDS`, null where it said nothing;
a vendor's prompt cache split lands in two of them)
and what it cost (`billing`, `cost_amount` in `cost_currency` on a
`cost_basis`, and `cost_unpriced_reason` where nobody could price it) —
priced at `started_at` by the node that made the call and never re-priced,
which is the invariant `dpc_agent/pricing.py` states for itself. A null
`cost_amount` is a call nobody priced; a zero is a price. Until 2026-09-28 the
column was `cost_usd`, which no writer fills any more; `NodeLedger.rows()` reads
an older row's `cost_usd` as a charged amount in USD, or as free where it was
the zero a local card was written with (`_read_cost`).

Two columns beyond D3's list, both optional: `task_id` and `conversation_id`.
D3's own consistency rule — the sum of a task's rows equals the
`task_complete` cost the burn series already carries — needs a join key,
and the task id is it. One caveat on today's value rather than on the column:
`agent.py` hands `run_llm_loop` the conversation id as its `task_id`, so on the
chat path a row's `task_id` is the conversation, and the join to
`task_complete` goes through `conversation_id` and the task's start and
completion timestamps until that call passes the id it minted.

Four more, optional and travelling as one group, with a fifth beside them:
`tariff_in`, `tariff_out`, `tariff_currency`, `tariff_at` — the applied values of the owner's tariff
(`compute.serving_tariff`) at the moment of the call, frozen with their
currency, because rows are forever and the declaration is not: the rates per
1M tokens, the ISO 4217 unit they are in, and the `from` day of the entry that
applied. Absent is «not declared», the gift; zero is «declared free»; more is
paid (ADR-041 D3, amendment). `cost_amount` beside them is the host's own
cost in its vendor's currency — what the call cost this node, not what it
charges for it.
`tariff_amount` is what those rates came to on this call's own counts, in
`tariff_currency` — computed by `tariff_amount_for` at write time and never
again — or null where the counts' convention is unknown and nothing may be
billed from them.

Storage is `<DPC_HOME>/ledger/usage-YYYY-MM.jsonl`, one partition per month of
`started_at`. Not `dpc_agent.utils.append_jsonl`: that rotates at 5 MB by
renaming the file to `.1` and deleting the previous `.1`, and a financial
record must never lose rows that way. Nothing here renames or deletes a
partition. What is copied from it is the lock discipline — a `.lock` sibling
taken with O_CREAT|O_EXCL, stale after 10 s — and the
O_WRONLY|O_CREAT|O_APPEND write.

Append-only never truncates, so a process killed mid-write leaves at most one
torn last line. The next append starts on a fresh line so the torn one cannot
swallow it, and the reader skips a line it cannot parse rather than failing.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

from .firewall import ISO_4217_CODES, parse_iso_date

log = logging.getLogger(__name__)

# `owner`: this node's own person, as a music job they asked for run on another node (ADR-054 S2);
# a job records that person as `person`, its row as `owner`.
OWNER_CALLER_KIND = "owner"
CALLER_KINDS = ("agent", "peer", "gateway", OWNER_CALLER_KIND)
ROUTES = ("local", "peer")
COUNTS_SOURCES = ("ours", "engine")
OUTPUT_INCLUDES_THINKING = ("includes", "excludes", "unknown")
# Where `thinking_tokens` came from: the engine reported the split, or the node
# that wrote the row estimated it from the reasoning text. None is «nobody said»
# — an older row, a node with no word for it, or a call with no reasoning at all.
THINKING_SOURCES = ("engine", "estimated")
# The tariff as it travels: four applied values that go together and the amount
# they came to. Named once here, where the columns live, and read by every site
# that copies the group from the wire onto a row.
TARIFF_FIELDS = ("tariff_in", "tariff_out", "tariff_currency", "tariff_at", "tariff_amount")


def stated_output_includes_thinking(value: Any, *, peer: str, log: logging.Logger) -> str:
    """The word a peer sent, when it is one of the three; `unknown` for anything
    else, with one WARNING naming the peer and the value. Checked where the wire
    is read: `usage_row` refuses a fourth word, and a refusal there would cost the
    requester its row on every call while the answer was still delivered."""
    if value in OUTPUT_INCLUDES_THINKING:
        return value
    log.warning(
        "Peer %s sent output_includes_thinking=%r, which is none of %s; the row says unknown",
        peer, value, "/".join(OUTPUT_INCLUDES_THINKING),
    )
    return "unknown"


def stated_thinking_source(value: Any, *, peer: str, log: logging.Logger) -> Optional[str]:
    """The word a peer sent for the provenance of its thinking count, when it is
    one of the two; None for anything else, with one WARNING naming the peer and
    the value. Absent stays absent: an older host says nothing about provenance,
    and None is that silence, not a claim that the engine counted."""
    if value is None or value in THINKING_SOURCES:
        return value
    log.warning(
        "Peer %s sent thinking_source=%r, which is neither of %s; the row says nothing",
        peer, value, "/".join(THINKING_SOURCES),
    )
    return None
BILLINGS = ("subscription", "pay_per_use")
# What a `cost_amount` is — the words of `pricing.COST_BASES`, named here where
# the column lives. A daily ceiling counts every basis but the reference one.
COST_BASES = ("charged", "list_price_reference", "unknown")
#: The basis a daily ceiling leaves out: a price quoted for a call a
#: subscription covered. `unknown` counts — fail-closed (Mike's call, 2026-09-28).
NOT_DEBITED_BASIS = "list_price_reference"

LOCK_TIMEOUT_S = 2.0
LOCK_STALE_S = 10.0
LOCK_SLEEP_S = 0.01


def ledger_dir() -> Path:
    """Where this node keeps its ledger; `DPC_HOME` is honoured as elsewhere."""
    from dpc_protocol.paths import dpc_home
    return dpc_home() / "ledger"


def _count(value: Any) -> Optional[int]:
    return None if value is None else int(value)


def usage_row(
    *,
    request_id: str,
    caller: Optional[str],
    caller_kind: str,
    alias: Optional[str],
    model: Optional[str],
    route: str,
    prompt_tokens: Any,
    completion_tokens: Any,
    thinking_tokens: Any,
    counts_source: str,
    started_at: datetime,
    duration_s: float,
    billing: str,
    cost_amount: Any = None,
    cost_currency: Optional[str] = None,
    cost_basis: Optional[str] = None,
    cost_unpriced_reason: Optional[str] = None,
    task_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    tariff_in: Any = None,
    tariff_out: Any = None,
    tariff_currency: Optional[str] = None,
    tariff_at: Any = None,
    tariff_amount: Any = None,
    output_includes_thinking: str = "unknown",
    thinking_source: Optional[str] = None,
    served_effort: Optional[str] = None,
    served_by: Optional[str] = None,
    peer_proved: Optional[bool] = None,
    peer_connection_type: Optional[str] = None,
    content_chars: Any = None,
    tool_calls: Any = None,
    finish_reason: Optional[str] = None,
    max_tokens: Any = None,
    prefilled_tokens: Any = None,
    cached_tokens: Any = None,
    prompt_ms: Any = None,
    predicted_ms: Any = None,
) -> Dict[str, Any]:
    """One row in D3's column order.

    `ENGINE_FIELDS` are the engine's own word on the round, named as the
    provider's usage dict names them: why it stopped, the ceiling the request
    carried, the prompt tokens re-read and reused, and each phase's raw clock.
    Counters and milliseconds, never a rate; None is «not reported». A vendor
    fills only the middle two, from the cache split it priced the call on
    (`prompt_cache_split`).

    `content_chars` and `tool_calls` say what the model left visible: the
    length of its stripped assistant text and the number of tool calls in the
    response, the words `eval/loop/round_metrics.py` already uses for them.
    A round the server cut inside its reasoning budget then reads 0 and 0 (or
    0 and 1) beside its thinking count, which a long answer never does. They
    come from `response_counts`, and None is «the writer did not see that half
    of the response», never 0, which is «measured, and empty».

    A value outside the vocabulary is refused here rather than written: a row
    saying `caller_kind=stranger` would be read by nothing. `gateway` is
    accepted, and emitted by `gateway.py` (its `CALLER_KIND`).

    The four rate columns are written when `tariff_in` is given and
    then all together: half a tariff would be a price to one reader and a
    gift to another, so a group with a member missing is refused.
    `tariff_amount` is written beside them — null when the counts' convention
    is `unknown` and the arithmetic may not be done — and is refused without
    them, because its unit is `tariff_currency` and its basis is those rates.

    `thinking_source` says where `thinking_tokens` came from — `engine` when the
    vendor reported the split, `estimated` when a node derived it from the
    reasoning text — and None when nobody said, which a row written before the
    column also reads as. It is provenance, not arithmetic: `counts_source`
    already says who produced `prompt_tokens` and `completion_tokens`, and a
    provider can report exact totals with an estimated split inside them.

    Under `includes` the reasoning is inside the output count, so
    `thinking_tokens <= completion_tokens` is the arithmetic every reader does.
    An estimate is not bounded by the engine's exact total, and one that
    overflowed it reached this function from a peer on 2026-09-14 (live rows
    ab08ff95: completion 22, thinking 24). Refusing the row would lose the
    record of a call that was made and paid for, so the count is clamped to the
    completion it is inside, marked `estimated`, and the overflow is named in one
    WARNING with the request id. The invariant then holds on disk whatever a
    peer's provider does.

    `peer_proved` is what ADR-041 D2 draws its line on, written by whoever
    knows the connection this call travelled over. True means the far end's
    key was proved on that connection, and that is two different checks:
    inbound, `P2PManager._verify_hello_identity` required the certificate's CN
    to be the claimed node_id, its public key to hash to that node_id, and a
    signature over the HELLO preimage (a nonce this node chose, this node's id
    and the claimed one) to verify under it;
    outbound, `_validate_peer_certificate` required the same CN and the same
    key hash, TLS having already made the far end prove it holds the private
    half. False means a tier that runs neither — the name is then the Hub's
    assertion, this node's own intention or an envelope field. None means
    there is no far end to prove: an agent or a gateway client on this machine
    is not reached over a tier, and a row written before the column reads the
    same way. `peer_connection_type` is the connection's own word for its
    tier, which is where the answer came from.

    `cost_amount` is what the call cost this node, in `cost_currency` (ISO
    4217) on a `cost_basis` from `COST_BASES`. A non-zero amount needs its
    currency and a null amount may carry none: half a price is read as dollars
    by one reader and as nothing by another. A zero may stand without one — a
    local card's call costs nothing in no currency.

    `served_by` is the node that ran a call this node only consumed: the host
    id on a `route=peer` row, written beside the tariff group because the two
    answer one question together — what this call was charged and by whom. It
    is optional and written only when given, like `task_id`: on a row this node
    ran itself there is no other node to name, and a null there would read as
    «served by nobody» rather than «served here». `alias` stays what it always
    was, the name the host was asked for, which is unique only under its host.
    """
    if not request_id:
        raise ValueError("a usage row needs a request_id")
    tariff = _tariff_columns(tariff_in, tariff_out, tariff_currency, tariff_at)
    if tariff:
        tariff["tariff_amount"] = _tariff_amount_column(tariff_amount)
    elif tariff_amount is not None:
        raise ValueError(
            f"tariff_amount={tariff_amount!r} without a tariff: the amount is in the row's "
            "tariff_currency and comes from its rates, so it cannot stand without them"
        )
    for name, value, allowed in (
        ("caller_kind", caller_kind, CALLER_KINDS),
        ("route", route, ROUTES),
        ("counts_source", counts_source, COUNTS_SOURCES),
        ("output_includes_thinking", output_includes_thinking, OUTPUT_INCLUDES_THINKING),
        ("billing", billing, BILLINGS),
    ):
        if value not in allowed:
            raise ValueError(f"{name}={value!r} is not one of {allowed}")
    if started_at.tzinfo is None:
        raise ValueError("started_at must carry a timezone; the row is priced by the UTC hour")
    if thinking_source is not None and thinking_source not in THINKING_SOURCES:
        raise ValueError(f"thinking_source={thinking_source!r} is not one of {THINKING_SOURCES}")
    thinking_tokens, thinking_source = _thinking_inside_the_output(
        request_id=request_id,
        completion_tokens=completion_tokens,
        thinking_tokens=thinking_tokens,
        output_includes_thinking=output_includes_thinking,
        thinking_source=thinking_source,
    )
    if served_effort is not None and not isinstance(served_effort, str):
        raise ValueError(f"served_effort={served_effort!r} is not a word of the effort scale")
    if served_by is not None and not isinstance(served_by, str):
        raise ValueError(f"served_by={served_by!r} is not the node id of the host that served the call")
    if peer_proved is not None and not isinstance(peer_proved, bool):
        raise ValueError(f"peer_proved={peer_proved!r} is not True, False or None")
    if peer_connection_type is not None and not isinstance(peer_connection_type, str):
        raise ValueError(f"peer_connection_type={peer_connection_type!r} is not a connection's word for itself")
    for name, value in (("content_chars", content_chars), ("tool_calls", tool_calls)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError(f"{name}={value!r} is not a non-negative int or None")
    engine = _engine_columns(
        finish_reason, max_tokens, prefilled_tokens, cached_tokens, prompt_ms, predicted_ms,
    )
    cost = _cost_columns(cost_amount, cost_currency, cost_basis, cost_unpriced_reason)
    row: Dict[str, Any] = {
        "request_id": str(request_id),
        "caller": caller,
        "caller_kind": caller_kind,
        "alias": alias,
        "model": model,
        "route": route,
        "prompt_tokens": _count(prompt_tokens),
        "completion_tokens": _count(completion_tokens),
        "thinking_tokens": _count(thinking_tokens),
        "counts_source": counts_source,
        "output_includes_thinking": output_includes_thinking,
        "thinking_source": thinking_source,
        "content_chars": content_chars,
        "tool_calls": tool_calls,
        **engine,
        "served_effort": served_effort,
        "peer_proved": peer_proved,
        "peer_connection_type": peer_connection_type,
        "started_at": started_at.astimezone(timezone.utc).isoformat(),
        "duration_s": round(float(duration_s), 3),
        "billing": billing,
        **cost,
    }
    if billing == "pay_per_use" and cost["cost_amount"] is None:
        log.warning("Usage row %s is pay_per_use with no cost: the price was not computed", request_id)
    row.update(tariff)
    if served_by:
        row["served_by"] = served_by
    if task_id:
        row["task_id"] = task_id
    if conversation_id:
        row["conversation_id"] = conversation_id
    return row


def response_counts(text: Any, tool_calls: Any) -> Dict[str, Optional[int]]:
    """`content_chars` and `tool_calls` for `usage_row`, from what the writer saw.

    `text` is the visible assistant text and `tool_calls` the list of calls in
    the response; either one None is a half the writer did not see, and its
    column is then None rather than a 0 nobody measured.
    """
    return {
        "content_chars": None if text is None else len(str(text).strip()),
        "tool_calls": None if tool_calls is None else len(tool_calls),
    }


#: The engine's own word on a round, in the row's column order (`usage_row`).
ENGINE_FIELDS = (
    "finish_reason", "max_tokens", "prefilled_tokens", "cached_tokens", "prompt_ms", "predicted_ms",
)


def _whole(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


#: The rates of a usage dict's `speed` that cross the wire (DPTP v1.25). The rest
#: of that dict is the host's own: its alias, its speculation counters.
WIRE_SPEED_FIELDS = ("prefill_tok_s", "decode_tok_s", "total_tok_s", "elapsed_s")


def stated_speed(value: Any) -> Dict[str, Any]:
    """The rates in a provider's or a peer's `speed`, each a finite number above
    zero, or an empty dict. Prefill and decode are read as a pair: the header
    shows them together, and one without the other would print a gap."""
    if not isinstance(value, dict):
        return {}
    out = {
        name: value[name] for name in WIRE_SPEED_FIELDS
        if isinstance(value.get(name), (int, float)) and not isinstance(value[name], bool)
        and 0 < value[name] < float("inf")
    }
    if not ("prefill_tok_s" in out and "decode_tok_s" in out):
        out.pop("prefill_tok_s", None)
        out.pop("decode_tok_s", None)
    return out


def stated_cached_tokens(value: Any, prompt_tokens: Any) -> Optional[int]:
    """A reused count that fits inside its prompt, or None."""
    cached, prompt = _whole(value), _whole(prompt_tokens)
    return cached if cached is not None and prompt and cached <= prompt else None


def prompt_cache_split(usage: Dict[str, Any]) -> Dict[str, Optional[int]]:
    """`prefilled_tokens` and `cached_tokens` from a provider's usage dict.

    A local engine names the two itself, and its words are kept. A vendor's
    split goes into the same columns: the cache hit (`prompt_cache_hit_tokens`,
    else `cache_read_input_tokens`) is `cached_tokens`, and the prompt read
    fresh — `prompt_cache_miss_tokens`, else the rest of `prompt_tokens` — is
    `prefilled_tokens`. Anthropic's `cache_creation_input_tokens` falls in that
    rest: written into the cache, but read fresh on this call. No split
    reported, or a hit larger than its prompt, leaves both None.
    """
    if usage.get("cached_tokens") is not None or usage.get("prefilled_tokens") is not None:
        return {"prefilled_tokens": usage.get("prefilled_tokens"), "cached_tokens": usage.get("cached_tokens")}
    if usage.get("prompt_cache_hit_tokens") is not None:
        hit, fresh = _whole(usage["prompt_cache_hit_tokens"]), _whole(usage.get("prompt_cache_miss_tokens"))
    elif usage.get("cache_read_input_tokens") is not None:
        hit, fresh = _whole(usage["cache_read_input_tokens"]), None
    else:
        return {"prefilled_tokens": None, "cached_tokens": None}
    prompt = _whole(usage.get("prompt_tokens"))
    if hit is None or (prompt is not None and hit > prompt):
        return {"prefilled_tokens": None, "cached_tokens": None}
    if fresh is None and prompt is not None:
        fresh = prompt - hit
    return {"prefilled_tokens": fresh, "cached_tokens": hit}


def _engine_columns(
    finish_reason: Any, max_tokens: Any, prefilled_tokens: Any, cached_tokens: Any,
    prompt_ms: Any, predicted_ms: Any,
) -> Dict[str, Any]:
    """The six engine columns, None where the provider reported nothing, or a
    ValueError naming the one whose type is wrong."""
    if finish_reason is not None and not isinstance(finish_reason, str):
        raise ValueError(f"finish_reason={finish_reason!r} is not the engine's word for why it stopped")
    # A ceiling is a positive whole number of tokens (`providers.base.positive_ceiling`).
    if max_tokens is not None and (
        isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0
    ):
        raise ValueError(f"max_tokens={max_tokens!r} is not a positive int or None")
    for name, value in (("prefilled_tokens", prefilled_tokens), ("cached_tokens", cached_tokens)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError(f"{name}={value!r} is not a non-negative int or None")
    for name, value in (("prompt_ms", prompt_ms), ("predicted_ms", predicted_ms)):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0
        ):
            raise ValueError(f"{name}={value!r} is not a finite, non-negative number of milliseconds")
    return {
        "finish_reason": finish_reason,
        "max_tokens": max_tokens,
        "prefilled_tokens": prefilled_tokens,
        "cached_tokens": cached_tokens,
        "prompt_ms": None if prompt_ms is None else float(prompt_ms),
        "predicted_ms": None if predicted_ms is None else float(predicted_ms),
    }


def _cost_columns(amount: Any, currency: Any, basis: Any, reason: Any) -> Dict[str, Any]:
    """The four cost columns, or a ValueError naming what is wrong."""
    if amount is not None:
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            raise ValueError(f"cost_amount={amount!r} is not a number")
        if not math.isfinite(amount) or amount < 0:
            raise ValueError(f"cost_amount={amount!r} is not a finite, non-negative amount")
    if currency is not None and currency not in ISO_4217_CODES:
        raise ValueError(f"cost_currency={currency!r} is not an ISO 4217 code")
    if amount is None and currency is not None:
        raise ValueError(f"cost_currency={currency!r} with no cost_amount: a currency needs an amount")
    if amount and currency is None:
        raise ValueError(f"cost_amount={amount!r} with no cost_currency: an amount needs its currency")
    if basis is not None and basis not in COST_BASES:
        raise ValueError(f"cost_basis={basis!r} is not one of {COST_BASES}")
    if amount is None and basis is not None:
        raise ValueError(f"cost_basis={basis!r} with no cost_amount: a basis says what an amount is")
    return {
        "cost_amount": None if amount is None else float(amount),
        "cost_currency": currency,
        "cost_basis": basis,
        "cost_unpriced_reason": None if reason is None else str(reason),
    }


def _read_cost(row: Dict[str, Any]) -> None:
    """Give a row read from disk the four cost columns. A row written before
    2026-09-28 has only `cost_usd`, and a null there was a call nobody priced.
    A number was a charged amount in USD where the row is `pay_per_use` or the
    number is not zero — only the per-token tables of DeepSeek and Z.AI ever
    produced one. A zero on any other row is the subscription branch's 0.0,
    written for every local card: free, in no currency, on no basis.
    `cost_usd` itself stays on the dict, as read."""
    if "cost_amount" not in row and "cost_usd" in row:
        legacy = row.get("cost_usd")
        priced = isinstance(legacy, (int, float)) and not isinstance(legacy, bool)
        charged = priced and (row.get("billing") == "pay_per_use" or legacy != 0)
        row["cost_amount"] = float(legacy) if priced else None
        row["cost_currency"] = "USD" if charged else None
        row["cost_basis"] = "charged" if charged else None
    for name in ("cost_amount", "cost_currency", "cost_basis", "cost_unpriced_reason"):
        row.setdefault(name, None)


def _thinking_inside_the_output(
    *,
    request_id: Any,
    completion_tokens: Any,
    thinking_tokens: Any,
    output_includes_thinking: str,
    thinking_source: Optional[str],
) -> tuple:
    """`(thinking_tokens, thinking_source)` with the `includes` invariant held.

    A thinking count larger than the output count it sits inside came from an
    estimate over the reasoning text, never from an engine that counted both, so
    it is clamped and marked for what it is. Clamped rather than refused: the row
    records a call already made and paid for, and a peer's arithmetic is not ours
    to reject. A value that will not read as an integer is left to `_count`.
    """
    if output_includes_thinking != "includes":
        return thinking_tokens, thinking_source
    try:
        completion, thinking = int(completion_tokens), int(thinking_tokens)
    except (TypeError, ValueError):
        return thinking_tokens, thinking_source
    if thinking <= completion:
        return thinking_tokens, thinking_source
    log.warning(
        "Usage row %s says completion_tokens=%d with thinking_tokens=%d inside it: "
        "the thinking count is an estimate that overflowed the count it is inside; "
        "the row is written with thinking_tokens=%d and thinking_source=estimated",
        request_id, completion, thinking, completion,
    )
    return completion, "estimated"


def _tariff_columns(tariff_in: Any, tariff_out: Any, tariff_currency: Any, tariff_at: Any) -> Dict[str, Any]:
    """The four tariff columns as a group, or an empty dict when none was given."""
    given = {
        "tariff_in": tariff_in, "tariff_out": tariff_out,
        "tariff_currency": tariff_currency, "tariff_at": tariff_at,
    }
    if all(value is None for value in given.values()):
        return {}
    missing = [name for name, value in given.items() if value is None]
    if missing:
        raise ValueError(f"a tariff is written whole or not at all; missing {missing}")
    for name in ("tariff_in", "tariff_out"):
        rate = given[name]
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate < 0:
            raise ValueError(f"{name}={rate!r} is not a non-negative number per 1M tokens")
        # The rules file refuses a non-finite rate too (`firewall._tariff_errors`);
        # this is the same refusal for a rate that arrived over the wire, where a
        # NaN passes `rate < 0` and would sit in a partition for ever.
        if not math.isfinite(rate):
            raise ValueError(f"{name}={rate!r} is not a finite number per 1M tokens")
    if tariff_currency not in ISO_4217_CODES:
        raise ValueError(f"tariff_currency={tariff_currency!r} is not an ISO 4217 code")
    if isinstance(tariff_at, date) and not isinstance(tariff_at, datetime):
        tariff_at = tariff_at.isoformat()
    if parse_iso_date(tariff_at) is None:
        raise ValueError(f"tariff_at={tariff_at!r} is not an ISO date YYYY-MM-DD")
    return {
        "tariff_in": float(tariff_in),
        "tariff_out": float(tariff_out),
        "tariff_currency": tariff_currency,
        "tariff_at": tariff_at,
    }


def _tariff_amount_column(amount: Any) -> Optional[float]:
    """The amount as it is written, or None; anything unusable is refused.

    None is «not billed» — the `unknown` state, or a call whose numbers nobody
    could price — and is written as a null so a reader can tell it from a
    declared zero. A bool, a string, a negative or a non-finite number is
    refused rather than written: a row is forever and nothing re-derives it.
    """
    if amount is None:
        return None
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        raise ValueError(f"tariff_amount={amount!r} is not a number in the row's tariff_currency")
    if not math.isfinite(amount) or amount < 0:
        raise ValueError(f"tariff_amount={amount!r} is not a finite, non-negative amount")
    return float(amount)


def tariff_amount_for(
    *,
    prompt_tokens: Any,
    completion_tokens: Any,
    thinking_tokens: Any,
    output_includes_thinking: str,
    tariff_in: Any,
    tariff_out: Any,
) -> Optional[float]:
    """What a call's counts come to at the rates applied to it, or None.

    The only place this arithmetic lives, and it is called **once, at write
    time, by the node that made the call** — never again on a stored row: D3
    prices a call at `started_at`, and a reader that recomputed an amount from
    `tariff_in` and `tariff_out` would be answering a different question from
    the one the row answers.

    Reasoning is billable output at `tariff_out` and has no rate of its own
    (ADR-041 D3, amendment of 2026-09-13), so which tokens the output rate
    covers is decided by the convention of the count itself — not by
    `counts_source`, which says who produced the number, not what is inside it:

        includes -> tariff_out x completion_tokens
        excludes -> tariff_out x (completion_tokens + thinking_tokens)
        unknown  -> None: nothing is billed from a count nobody can read

    `unknown` returns None whatever the rates are, zero rates included — one
    rule rather than two. Rates of None are «no tariff declared», the v1 gift,
    and also return None, which is not the statement a declared 0.0 makes.
    The input side is always `tariff_in x prompt_tokens`.
    """
    if tariff_in is None or tariff_out is None:
        return None
    if output_includes_thinking not in ("includes", "excludes"):
        return None
    prompt = max(0, int(prompt_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    thinking = max(0, int(thinking_tokens or 0))
    billable_out = completion if output_includes_thinking == "includes" else completion + thinking
    return (prompt * float(tariff_in) + billable_out * float(tariff_out)) / 1_000_000.0


def _ends_mid_line(path: Path) -> bool:
    """True when the last byte is not a newline: the mark a killed writer leaves."""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return False
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def _partition_lock(path: Path) -> Iterator[None]:
    """The `.lock` sibling, taken as `append_jsonl` takes it: exclusive create,
    a stale one cleared after 10 s, and after 2 s of waiting the append goes
    ahead without it rather than losing the row."""
    lock_path = path.with_name(path.name + ".lock")
    fd = None
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except (FileExistsError, PermissionError):
            # Windows raises PermissionError (Errno 13) when lock_path is delete-pending
            # between os.close and unlink by another concurrent writer.
            try:
                if time.time() - lock_path.stat().st_mtime > LOCK_STALE_S:
                    lock_path.unlink()
                    continue
            except OSError:
                log.debug("Could not read or clear the lock at %s", lock_path, exc_info=True)
            if time.monotonic() >= deadline:
                log.warning(
                    "Lock %s held for over %.0fs; appending without it", lock_path, LOCK_TIMEOUT_S
                )
                break
            time.sleep(LOCK_SLEEP_S)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
            try:
                lock_path.unlink()
            except OSError:
                log.debug("Could not remove the lock at %s", lock_path, exc_info=True)


class NodeLedger:
    """The rows this node has written, one file per month of `started_at`."""

    def __init__(self, directory: Optional[Path] = None):
        self.directory = Path(directory) if directory is not None else ledger_dir()

    def partition_for(self, started_at: str) -> Path:
        """`usage-YYYY-MM.jsonl` for an ISO-8601 `started_at`."""
        return self.directory / f"usage-{started_at[:7]}.jsonl"

    def partitions(self) -> List[Path]:
        return sorted(self.directory.glob("usage-????-??.jsonl"))

    def append(self, row: Dict[str, Any]) -> Optional[Path]:
        """Append one row to its month's partition.

        Never raises: the call this row records has already been made and paid
        for, and a ledger fault must not turn it into a failed call. The loss
        is logged at ERROR with the request id, so it is at least findable.
        """
        try:
            path = self.partition_for(row["started_at"])
            self.directory.mkdir(parents=True, exist_ok=True)
            data = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
            with _partition_lock(path):
                if _ends_mid_line(path):
                    data = b"\n" + data
                # O_BINARY where it exists: without it the Windows CRT turns the
                # newline into CRLF on the way out, and a partition written on one
                # node would not be byte-identical to one written on another.
                # Measured 2026-09-10 on this box; events.jsonl carries the same CRLF.
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
                fd = os.open(str(path), flags, 0o644)
                try:
                    os.write(fd, data)
                finally:
                    os.close(fd)
            return path
        except Exception:
            log.error(
                "Usage row %s was not written to the node ledger",
                row.get("request_id"), exc_info=True,
            )
            return None

    def rows(self, month: Optional[str] = None) -> Iterator[Dict[str, Any]]:
        """Every row, oldest partition first; `month` is `YYYY-MM` for one.

        A line that does not parse is skipped and named in the log — it is the
        torn tail a killed writer left, and it says nothing about the rows
        around it.
        """
        paths = [self.directory / f"usage-{month}.jsonl"] if month else self.partitions()
        for path in paths:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as f:
                    for number, line in enumerate(f, 1):
                        if not line.strip():
                            continue
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            log.warning("%s:%d is not a usage row and was skipped", path, number)
                            continue
                        if isinstance(row, dict):
                            row.setdefault("output_includes_thinking", "unknown")
                            if "tariff_in" in row:
                                # Only where a tariff applied: a row with no
                                # group has no amount column to be missing.
                                row.setdefault("tariff_amount", None)
                            if row.get("route") == "peer":
                                # Only on a consumed row: a row this node ran
                                # itself has no host to name, and the column is
                                # absent there by construction (`usage_row`).
                                # None on an older consumed row is «this node
                                # did not record which host served it».
                                row.setdefault("served_by", None)
                            row.setdefault("thinking_source", None)
                            # A row written before the two columns did not see the response.
                            row.setdefault("content_chars", None)
                            row.setdefault("tool_calls", None)
                            # ... nor the engine's word on the round (2026-10-19).
                            for name in ENGINE_FIELDS:
                                row.setdefault(name, None)
                            row.setdefault("served_effort", None)
                            row.setdefault("peer_proved", None)
                            row.setdefault("peer_connection_type", None)
                            _read_cost(row)
                            yield row
            except FileNotFoundError:
                continue

    def spent_today(
        self,
        alias: str,
        *,
        caller: Optional[str],
        caller_kind: Optional[str] = None,
        now: Optional[datetime] = None,
        currency: str = "USD",
    ) -> float:
        """What this caller has been charged on this alias in the current UTC
        day, in `currency` — the unit of the alias's ceiling.

        The first reader of the ledger, and the one a vendor quota is checked
        against (ADR-041 D5). The ceiling is per caller — each caller's own
        sum, never a total over callers — so the caller is a required
        argument even where it has one value. `caller_kind` narrows further
        when given. Rows in `currency` add whether their `cost_basis` is
        `charged` or `unknown`: a call that may have been debited is counted
        as debited, so a wallet nobody could read does not open the ceiling
        (fail-closed, Mike's call, 2026-09-28). A `list_price_reference` row
        does not add — a subscription covered it — and neither does a row in
        another currency, which is left out without a word rather than
        converted. A null amount is a call nobody priced. The row's
        `started_at` is already UTC, so the day is its first ten characters.
        """
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        day = moment.date().isoformat()
        total = 0.0
        for row in self.rows(month=day[:7]):
            if row.get("alias") != alias or row.get("caller") != caller:
                continue
            if caller_kind is not None and row.get("caller_kind") != caller_kind:
                continue
            if not str(row.get("started_at", "")).startswith(day):
                continue
            if row.get("cost_basis") == NOT_DEBITED_BASIS or row.get("cost_currency") != currency:
                continue
            cost = row.get("cost_amount")
            if cost is not None:
                total += float(cost)
        return total

    def rows_since(
        self, since: datetime, *, until: Optional[datetime] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Every row whose `started_at` falls in `[since, until]` (`until`
        defaults to now), read from every month partition the window can
        touch — never assumes the window sits inside one calendar month
        (ADR-041 D5, amendment 2026-09-29: a guest's request-window count can
        cross a month boundary near the 1st)."""
        since = since.astimezone(timezone.utc)
        until = (until or datetime.now(timezone.utc)).astimezone(timezone.utc)
        months: List[str] = []
        cur = since.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while cur <= until:
            months.append(cur.strftime("%Y-%m"))
            cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        for month in months:
            for row in self.rows(month=month):
                started = row.get("started_at")
                if not started:
                    continue
                try:
                    started_dt = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=timezone.utc)
                if since <= started_dt <= until:
                    yield row

    def count_since(
        self,
        *,
        aliases: Iterable[str],
        since: datetime,
        caller: Optional[str] = None,
        caller_kind: Optional[str] = None,
        until: Optional[datetime] = None,
    ) -> int:
        """How many rows on any of `aliases` fall in the window, optionally
        narrowed to one caller and/or `caller_kind` — the guest-window request
        count of ADR-041 D5's amendment. `aliases` is the called alias plus
        its account siblings (an alias and its -noreason twin share one key),
        because the vendor counts requests against the account, not the
        alias."""
        alias_set = set(aliases)
        n = 0
        for row in self.rows_since(since, until=until):
            if row.get("alias") not in alias_set:
                continue
            if caller is not None and row.get("caller") != caller:
                continue
            if caller_kind is not None and row.get("caller_kind") != caller_kind:
                continue
            n += 1
        return n

    def tokens_since(
        self,
        *,
        aliases: Iterable[str],
        since: datetime,
        caller: Optional[str] = None,
        caller_kind: Optional[str] = None,
        until: Optional[datetime] = None,
    ) -> int:
        """Prompt + completion tokens on any of `aliases` in the window — the
        proxy this ceiling uses for the vendor's own money-based daily gate
        (ADR-041 D5's amendment: `vendor_token_quotas`)."""
        alias_set = set(aliases)
        total = 0
        for row in self.rows_since(since, until=until):
            if row.get("alias") not in alias_set:
                continue
            if caller is not None and row.get("caller") != caller:
                continue
            if caller_kind is not None and row.get("caller_kind") != caller_kind:
                continue
            total += int(row.get("prompt_tokens") or 0) + int(row.get("completion_tokens") or 0)
        return total


def burn_rows(rows: Iterator[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    """Every `route == "local"` row, the calls served to peers included: the
    burn reader's set, and what it wants in place of the provider's own usage
    log line (ADR-041 D3: the ledger is the record).

    One predicate, `route == "local"`: this node made the vendor call itself,
    whoever asked — its own agent, its own gateway client, or a guest this node
    served on its own key (the guest's tokens, this node's money; what the
    guest is charged is `tariff_amount`, not `cost_amount`). `route=peer` is
    excluded regardless of `caller_kind`: the money stayed with the node that
    ran the call. Filtered on `route`, not on `cost_amount is not None`, because
    `route` is the row's own answer to who ran the call.

    Distinct from `own_rows`, which is this set minus the rows served to peers:
    two right answers to two questions, and they differ by exactly those rows.
    """
    for row in rows:
        if row.get("route") == "local":
            yield row


def served_rows(rows: Iterator[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    """What this node ran for somebody else: `route == "local"` and
    `caller_kind == "peer"`. The owner's side of a shared call — the tokens are
    the guest's, the money in `cost_amount` is this node's, and what the guest
    owes for them is `tariff_amount`. A `gateway` caller is not here: the
    gateway door is local, so its client is this node's own user (D3), and its
    rows belong to `own_rows`.
    """
    for row in rows:
        if row.get("route") == "local" and row.get("caller_kind") == "peer":
            yield row


def consumed_rows(rows: Iterator[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    """What another node ran for this one: `route == "peer"`, whoever here
    asked — an agent, or a gateway client of this node's own door. The guest's
    side: `cost_amount` is null by construction (this node priced nothing) and the
    tariff group is the host's copy of what it charges, so `tariff_amount` is
    what is owed and `served_by` is whom it is owed to.
    """
    for row in rows:
        if row.get("route") == "peer":
            yield row


def own_rows(rows: Iterator[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    """This node's own consumption on its own hardware and its own key:
    `route == "local"` with a caller that is not a peer. The complement of
    `served_rows` inside `burn_rows`, which stays what the burn reader wants —
    every local row, this node's money whoever asked.
    """
    for row in rows:
        if row.get("route") == "local" and row.get("caller_kind") != "peer":
            yield row


def _parse_started_at(value: Any) -> datetime:
    """An ISO-8601 datetime, timezone-aware; raises ValueError naming `value`
    otherwise, so a malformed `since`/`until` reaches the API as a refusal."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"expected an ISO-8601 datetime string, got {value!r}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{value!r} is not an ISO-8601 datetime")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _new_group_entry() -> Dict[str, Any]:
    return {
        "row_count": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "thinking_tokens": 0,
        "cost": {},
        "cost_reference": {},
        "cost_free": 0,
        "unpriced": 0,
        "peer_proved": {"true": 0, "false": 0, "none": 0},
        "output_includes_thinking": {"includes": 0, "excludes": 0, "unknown": 0},
        "thinking_source": {"engine": 0, "estimated": 0, "none": 0},
    }


def _fold_cost(entry: Dict[str, Any], row: Dict[str, Any]) -> None:
    """Add a row's cost to its group as the row carries it (D3: never
    re-priced): per `cost_currency` under `cost`, because two currencies do not
    add. A zero in no currency — a local card's call — is counted under
    `cost_free`, and a null under `unpriced`; neither is summed in as an amount.

    A `NOT_DEBITED_BASIS` row (`list_price_reference`) is a price quoted for a
    call that debited no money — a subscription or free key covered it — so it
    is kept out of `cost` and summed separately under `cost_reference`, same
    shape, per currency. Folding it into `cost` would show a spend that never
    happened (THE-USAGE-SCREEN-SUMS-A-LIST-PRICE-REFERENCE-AS-IF-IT-WERE-SPENT,
    Mike's call, 2026-09-28)."""
    amount = row.get("cost_amount")
    currency = row.get("cost_currency")
    if amount is None:
        entry["unpriced"] += 1
    elif currency is None:
        entry["cost_free"] += 1
    elif row.get("cost_basis") == NOT_DEBITED_BASIS:
        reference = entry["cost_reference"].setdefault(str(currency), {"amount": 0.0, "rows": 0})
        reference["amount"] += float(amount)
        reference["rows"] += 1
    else:
        spent = entry["cost"].setdefault(str(currency), {"amount": 0.0, "rows": 0})
        spent["amount"] += float(amount)
        spent["rows"] += 1


def _fold(bucket: Dict[str, Any], key: Any, row: Dict[str, Any]) -> None:
    # A missing group key lands under "none", matching how JSON renders a
    # None dict key, so a direct call and a round trip agree.
    group_key = str(key) if key is not None else "none"
    entry = bucket.setdefault(group_key, _new_group_entry())
    entry["row_count"] += 1
    entry["prompt_tokens"] += row.get("prompt_tokens") or 0
    entry["completion_tokens"] += row.get("completion_tokens") or 0
    entry["thinking_tokens"] += row.get("thinking_tokens") or 0
    _fold_cost(entry, row)
    proved = row.get("peer_proved")
    proved_key = "true" if proved is True else "false" if proved is False else "none"
    entry["peer_proved"][proved_key] += 1
    includes = row.get("output_includes_thinking")
    if includes not in OUTPUT_INCLUDES_THINKING:
        includes = "unknown"
    entry["output_includes_thinking"][includes] += 1
    ts = row.get("thinking_source")
    ts_key = ts if ts in THINKING_SOURCES else "none"
    entry["thinking_source"][ts_key] += 1


def _within(started_at: Any, since_dt: Optional[datetime], until_dt: Optional[datetime]) -> bool:
    """Whether `started_at` falls inside the window, both bounds inclusive.
    With no window every row is in, its timestamp unread; with a window, a row
    whose `started_at` will not parse is out."""
    if since_dt is None and until_dt is None:
        return True
    try:
        moment = _parse_started_at(started_at) if started_at else None
    except ValueError:
        moment = None
    if moment is None:
        return False
    if since_dt is not None and moment < since_dt:
        return False
    if until_dt is not None and moment > until_dt:
        return False
    return True


def _new_role_entry() -> Dict[str, Any]:
    """The role reader's group: what was spent, on whose counts, and what is
    owed for it — the last of the three `_new_group_entry` does not answer."""
    return {
        "row_count": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "thinking_tokens": 0,
        "duration_s": 0.0,
        "counts_source": {"ours": 0, "engine": 0},
        "peer_proved": {"true": 0, "false": 0, "none": 0},
        "thinking_source": {"engine": 0, "estimated": 0, "none": 0},
        "cost": {},
        "cost_reference": {},
        "cost_free": 0,
        "unpriced": 0,
        "tariff": {},
        "tariff_unpriceable": 0,
        "untariffed": 0,
    }


def _fold_role(
    bucket: Dict[str, Any], key: Any, row: Dict[str, Any], **fields: Any
) -> Dict[str, Any]:
    """Add one row to its group and return the group. `fields` identify the
    group and are set only when it is created.

    Money is added as the row carries it and never re-derived (D3):
    `tariff_amount` sums per `tariff_currency`, because two currencies do not
    add, and the two states that are not an amount are counted rather than
    summed as zero — `tariff_unpriceable` is a tariff that applied over counts
    nobody could price, `untariffed` is a call with no tariff declared, the
    gift. The host's own cost folds the same way (`_fold_cost`): per
    `cost_currency`, with `cost_free` and `unpriced` counted. A row whose
    `counts_source` is neither word counts into `row_count` and into neither
    side of that split.
    """
    group_key = str(key) if key is not None else "none"
    entry = bucket.get(group_key)
    if entry is None:
        entry = _new_role_entry()
        entry.update(fields)
        bucket[group_key] = entry

    entry["row_count"] += 1
    entry["prompt_tokens"] += row.get("prompt_tokens") or 0
    entry["completion_tokens"] += row.get("completion_tokens") or 0
    entry["thinking_tokens"] += row.get("thinking_tokens") or 0
    entry["duration_s"] = round(entry["duration_s"] + float(row.get("duration_s") or 0.0), 3)

    source = row.get("counts_source")
    if source in COUNTS_SOURCES:
        entry["counts_source"][source] += 1

    proved = row.get("peer_proved")
    proved_key = "true" if proved is True else "false" if proved is False else "none"
    entry["peer_proved"][proved_key] += 1

    ts = row.get("thinking_source")
    ts_key = ts if ts in THINKING_SOURCES else "none"
    entry["thinking_source"][ts_key] += 1

    _fold_cost(entry, row)

    currency = row.get("tariff_currency")
    amount = row.get("tariff_amount")
    if currency is None:
        entry["untariffed"] += 1
    elif amount is None:
        entry["tariff_unpriceable"] += 1
    else:
        owed = entry["tariff"].setdefault(str(currency), {"amount": 0.0, "rows": 0})
        owed["amount"] += float(amount)
        owed["rows"] += 1
    return entry


#: The host of a consumed row written before `served_by` existed. A node id
#: is `dpc-node-<32 hex>`, so `?` is a name no host can have, and the bucket
#: it keys can collide with no other: the reader says "host not recorded"
#: rather than naming one.
UNKNOWN_HOST = "?"


def consumed_key(row: Dict[str, Any]) -> str:
    """`remote:<served_by>:<alias>`, and `remote:?:<alias>` where the row names
    no host: an alias is the name one host answers to, so two hosts serving
    `ollama_local` are one line only to a reader that ignores whose alias it is.

    The unknown host wears the same form on purpose. Keyed by the bare alias,
    as it was until 2026-09-15, a row written before the column carried the
    very string a local alias of that name uses, so on a node that both serves
    and consumes one alias name any reader holding one map of keys merged the
    two into one line
    (A-CONSUMED-ROW-WITH-NO-SERVED-BY-IS-KEYED-BY-THE-BARE-ALIAS). The group
    still echoes `node_id` and `alias`, so no reader parses this key apart.
    """
    alias = row.get("alias")
    host = row.get("served_by") or UNKNOWN_HOST
    return f"remote:{host}:{alias}"


def usage_by_role(
    rows: Iterator[Dict[str, Any]], *, since: Optional[str] = None, until: Optional[str] = None
) -> Dict[str, Any]:
    """The ledger read by the two sides of a shared call, three series over the
    same rows (THE-LEDGER-COUNTS-EVERY-SHARED-CALL-AND-NEITHER-SIDE-CAN-SEE-IT-
    IN-THE-UI):

    * `served` — what this node ran for peers, by the peer that asked
      (`by_caller`, each carrying its own `by_alias`) and by the alias that
      answered. `cost` is what this node spent, `tariff` what it is owed,
      each per currency.
    * `consumed` — what peers ran for this node, by `consumed_key`
      (`remote:<host>:<alias>`, the host `?` where the row names none), each
      group echoing `node_id` and `alias` so no reader parses the key. `cost_amount` is
      null on every such row by construction, so the money here is `tariff`:
      what this node owes, per currency.
    * `own` — this node's own calls on its own key, by alias: no peer asked,
      and no peer is owed.

    Pure, like `summarize`, and windowed by the same rule.
    """
    since_dt = _parse_started_at(since) if since is not None else None
    until_dt = _parse_started_at(until) if until is not None else None

    served_by_caller: Dict[str, Any] = {}
    served_by_alias: Dict[str, Any] = {}
    consumed_by_source: Dict[str, Any] = {}
    own_by_alias: Dict[str, Any] = {}

    for row in rows:
        if not _within(row.get("started_at"), since_dt, until_dt):
            continue
        route = row.get("route")
        if route == "peer":
            _fold_role(
                consumed_by_source, consumed_key(row), row,
                node_id=row.get("served_by"), alias=row.get("alias"),
            )
        elif route == "local" and row.get("caller_kind") == "peer":
            caller = _fold_role(served_by_caller, row.get("caller"), row)
            _fold_role(caller.setdefault("by_alias", {}), row.get("alias"), row)
            _fold_role(served_by_alias, row.get("alias"), row)
        elif route == "local":
            _fold_role(own_by_alias, row.get("alias"), row)

    return {
        "since": since,
        "until": until,
        "served": {"by_caller": served_by_caller, "by_alias": served_by_alias},
        "consumed": {"by_source": consumed_by_source},
        "own": {"by_alias": own_by_alias},
    }


def summarize(
    rows: Iterator[Dict[str, Any]], *, since: Optional[str] = None, until: Optional[str] = None
) -> Dict[str, Any]:
    """The ledger's first reader (A-LEDGER-NOBODY-READS-IS-NOT-YET-AN-
    INSTRUMENT): rows folded by `caller`, by `alias` and by month of
    `started_at`. Pure — takes whatever `NodeLedger.rows()` yields and
    touches no disk. Does not fold `tariff_amount`, and must never derive one:
    the amount is written once by the node that made the call, and computing it
    here from `tariff_in`/`tariff_out` would be the re-derivation D3 forbids
    for `cost_amount`. Summing the amounts a row already carries is the reader's
    own next step, and it has to sum per currency. `since`/`until` are ISO datetimes compared as
    datetimes, both bounds inclusive; a row whose `started_at` will not
    parse is excluded from a windowed summary.
    """
    since_dt = _parse_started_at(since) if since is not None else None
    until_dt = _parse_started_at(until) if until is not None else None

    by_caller: Dict[str, Any] = {}
    by_alias: Dict[str, Any] = {}
    by_month: Dict[str, Any] = {}
    row_count = 0

    for row in rows:
        started_at = row.get("started_at")
        if not _within(started_at, since_dt, until_dt):
            continue

        row_count += 1
        month = str(started_at)[:7] if started_at else "none"
        _fold(by_caller, row.get("caller"), row)
        _fold(by_alias, row.get("alias"), row)
        _fold(by_month, month, row)

    return {
        "row_count": row_count,
        "since": since,
        "until": until,
        "by_caller": by_caller,
        "by_alias": by_alias,
        "by_month": by_month,
    }


def default_ledger() -> NodeLedger:
    """The node's own ledger, resolved when asked so a moved home is honoured."""
    return NodeLedger(ledger_dir())
