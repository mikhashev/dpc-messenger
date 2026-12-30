"""
DPC Agent — Context Builder.

Adapted from Ouroboros context.py for DPC Messenger integration.
Key changes:
- Simplified runtime section (no git info needed)
- Removed supervisor-specific health invariants
- Uses agent_root instead of drive_root
- Integrates with DPC's personal/device context

Assembles LLM context from:
- System prompts
- Memory (identity, scratchpad)
- DPC context (personal, device)
- Runtime state
- Recent logs
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import pathlib
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from typing import Any
from .utils import (
    AGENT_SCRATCH_DIRNAME, utc_now_iso, read_text, clip_text, estimate_tokens, get_agent_root
)
from .memory import Memory
from .tool_ledger import is_outcome
from ..providers.base import ModelNotCachedError
from ..managers.llama_server_supervisor import (
    TakenOutOfTheCardQueue,
    a_card_borrow,
    current_card_hold,
    waiting_for_the_card_at_most,
)

log = logging.getLogger(__name__)

FAISS_TOP_K = 10
BM25_TOP_K = 10
# How far a channel is searched past its quota to fill it with rows the turn may see:
# ten rows of a closed group above the one of its own would otherwise empty the pool
# (Zcode's review of ADR-056, 2026-12-09).
VISIBLE_FETCH_CAP = 400


def search_visible(search, k: int, visible=None, cap: int = VISIBLE_FETCH_CAP) -> list:
    """`search(n)` -> [(meta, score)], kept to the rows `visible(meta)` admits, searched
    again four times wider while fewer than `k` are kept and the channel had more to
    give. Without `visible`, one search of `k`."""
    results = search(k)
    if visible is None:
        return results
    fetched = k
    kept = [r for r in results if visible(r[0])]
    while len(kept) < k and len(results) >= fetched and fetched < cap:
        fetched = min(fetched * 4, cap)
        results = search(fetched)
        kept = [r for r in results if visible(r[0])]
    return kept[:k]
GRAPH_MAX_HOPS = 1

# How long a turn waits for Active Recall before it goes on without hints. The loop
# serves everyone else meanwhile; a run past the bound finishes in its worker and its
# result is dropped. 120 s, the embedding child's own query limit: a cold bge-m3 child
# took 9.5-9.8 s live on 2026-12-10 and one turn lost its hints at 10 s; waiting a
# minute or more for them beats going without (Mike's call, 2026-12-10).
_RECALL_WAIT_SEC = 120.0
# Daemon workers, so a run that outlives its turn never holds the process exit; one
# run per agent at a time, so a stuck run cannot pile more behind it.
_RECALL_WORKERS = 2
_recall_pool: Any = None
_recall_running: set = set()

_kg_cache: dict = {}


def _get_knowledge_graph(agent_root: pathlib.Path):
    """Cached KnowledgeGraph per agent_root and per thread.

    Per thread because recall expands the graph in a worker thread, and a SQLite
    connection is bound to the thread that opened it. Grafeo keeps one handle per
    file (`_grafeo_instance_cache`), so every thread still reads the same store.
    """
    key = (str(agent_root), threading.get_ident())
    if key not in _kg_cache:
        try:
            from .knowledge_graph import KnowledgeGraph
            _kg_cache[key] = KnowledgeGraph(agent_root)
        except Exception:
            return None
    return _kg_cache[key]


def forget_knowledge_graphs(agent_root: pathlib.Path) -> None:
    """Close what this process holds open of an agent's graph, for its folder to be removed."""
    for key in [k for k in list(_kg_cache) if k[0] == str(agent_root)]:
        graph = _kg_cache.pop(key, None)
        try:
            graph.close()
        except Exception as e:  # an SQLite connection closes only in its own thread; dropped, it closes itself
            log.debug("Graph of %s not closed here: %s", agent_root, e)


def task_query(task: Dict[str, Any]) -> str:
    """What this task is asking, as one string, for whoever needs to search on it.

    One function because two places were reading the same intent from two different
    keys. The recall block is entered on `task["content"]` and then searches on
    `task["text"]`, and the only producer — `Agent.process` — writes `text` and never
    `content`. So the gate was always false unless conversation history existed, and
    Active Recall was skipped in silence for every scheduled task (which carries no
    history at all) and for the first message of every conversation. Measured on iris,
    2026-08-12: a scheduled task and an opening message produced no recall line of any
    kind; her second message in the same conversation produced all of them.

    `content` stays accepted — callers outside this repository may set it, and it costs
    one `or`.
    """
    return task.get("text", "") or task.get("content", "") or ""


def _build_user_content(task: Dict[str, Any]) -> Any:
    """Build user message content. Supports text + zero, one, or multiple images."""
    text = task.get("text", "")
    image_b64 = task.get("image_base64")
    image_mime = task.get("image_mime", "image/jpeg")
    image_caption = task.get("image_caption", "")

    raw_images = task.get("images")
    valid_images: List[Dict[str, str]] = []
    if isinstance(raw_images, list):
        for item in raw_images:
            if isinstance(item, dict) and item.get("base64"):
                valid_images.append({
                    "base64": str(item["base64"]),
                    "mime_type": str(item.get("mime_type") or image_mime or "image/png"),
                })
    if not valid_images and image_b64:
        valid_images.append({
            "base64": str(image_b64),
            "mime_type": str(image_mime or "image/jpeg"),
        })

    if not valid_images:
        if not text:
            return "(empty message)"
        return text

    # Multipart content with text + one or more images
    parts: List[Dict[str, Any]] = []
    combined_text = ""
    if image_caption:
        combined_text = image_caption
    if text and text != image_caption:
        combined_text = (combined_text + "\n" + text).strip() if combined_text else text

    if not combined_text:
        combined_text = "Analyze these screenshots" if len(valid_images) > 1 else "Analyze the screenshot"

    parts.append({"type": "text", "text": combined_text})
    for img in valid_images:
        parts.append({
            "type": "image_url",
            "image_url": {"url": f"data:{img['mime_type']};base64,{img['base64']}"},
        })
    return parts


# The prompt a turn with L5 closed reads in place of memory/system_prompt.md (ADR-049
# Decision 7, the name by the review's consensus, 2026-12-09).
SHARED_SYSTEM_PROMPT_FILE = "system_prompt.shared.md"


def _deferred_tasks_digest(agent_root: pathlib.Path, *, limit: int = 5,
                           only_conversation: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    """Pending wake-ups this agent has queued for itself, newest deadline first.

    Reads the same file the task queue persists to, so a restart does not make
    the agent forget what it is waiting on. `only_conversation`, on a turn that is not
    the owner's, keeps the wake-ups that answer in that chat: the queue is one of the
    stores that mix every chat (`state/`), and a 1:1 reminder reached a group's prompt
    (Anti #69, Zcode #71).
    """
    try:
        path = agent_root / "state" / "task_queue.json"
        if not path.exists():
            return None
        data = json.loads(read_text(path)) or {}
    except Exception:
        log.debug("Failed to read task queue for context digest", exc_info=True)
        return None

    pending = [
        t for t in (data.get("tasks") or [])
        if isinstance(t, dict) and t.get("status") == "pending"
        and (only_conversation is None
             or (t.get("data") or {}).get("_reply_conversation_id") == only_conversation)
    ]
    if not pending:
        return None
    pending.sort(key=lambda t: t.get("scheduled_at") or "")
    digest = [
        {
            "id": t.get("id", ""),
            "type": t.get("task_type", ""),
            "due": t.get("scheduled_at") or "as soon as possible",
            "about": ((t.get("data") or {}).get("text")
                      or (t.get("data") or {}).get("message") or "")[:120],
        }
        for t in pending[:limit]
    ]
    if len(pending) > limit:
        digest.append({"omitted_count": len(pending) - limit})
    return digest


def context_usage_ratio(session_state: Optional[Dict[str, Any]]) -> float:
    """How full the window is, for sizing Active Recall; unmeasured reads the history floor.

    `context_usage_percent` is None until a prompt has been measured in this chat
    (a group's first turn after a restart). History alone is a lower bound on the
    prompt, so it stands in rather than a 0 that would size recall for an empty window.
    """
    state = session_state or {}
    measured = state.get("context_usage_percent")
    if measured is None:
        measured = state.get("history_usage_percent") or 0
    return float(measured) / 100.0


def _recall_queries(
    task: Dict[str, Any],
    conversation_history: Optional[List[Dict[str, Any]]],
    session_state: Optional[Dict[str, Any]],
    memory_system_enabled: bool,
    active_recall_enabled: bool,
) -> Optional[Tuple[str, str]]:
    """Q1 and Q2 for this turn, or None when the turn gets no recall.

    Everything that can refuse recall is asked here, before an index is opened or a
    query encoded. The skip mode is one of them: it depends on the context usage
    ratio alone, never on what a search would find.
    """
    # conversation_history excludes current message (see agent.py:207 prior_history),
    # so the task's own text is the primary query — fixes off-by-one (S79).
    _CONTEXT_MSGS = 10
    _human_text = task_query(task)
    _context_text = ""
    if conversation_history or _human_text:
        _recent = (conversation_history or [])[-_CONTEXT_MSGS:]
        _context_parts = [_h["content"] for _h in _recent
                          if _h.get("role") in ("user", "assistant") and _h.get("content")]
        _context_text = " ".join(_context_parts)
    if not (_human_text or _context_text):
        return None
    if not (memory_system_enabled and active_recall_enabled):
        return None
    from .active_recall import should_inject
    ratio = context_usage_ratio(session_state)
    if should_inject(ratio) == "skip":
        log.debug("Active Recall skipped before any search: context %.0f%% full (mode=skip)",
                  ratio * 100)
        return None
    return _human_text, _context_text


def _row_predicate(open_layers: Optional[frozenset],
                   open_groups: Optional[frozenset]) -> Callable[[Dict], bool]:
    """The turn's row filter for the recall channels: active_recall.may_see_row."""
    from .active_recall import may_see_row
    return lambda meta: may_see_row(meta, open_layers, open_groups)


def _recall_candidates(
    agent_root: pathlib.Path,
    human_text: str,
    context_text: str,
    embedding_provider: Optional[Any],
    visible: Optional[Callable[[Dict], bool]] = None,
) -> list:
    """Search every channel for this turn's queries and fuse them. Writes no record.

    `visible(meta)`, when given, is the turn's row predicate (active_recall.may_see_row
    bound to its open layers and groups): each channel fills its quota with rows it
    admits, and the graph is seeded from those only.

    Each channel fails alone: a vector failure (the model not cached included) keeps
    BM25, a graph failure keeps both. What was injected is recorded by
    get_recall_block, which the caller runs only on a result it got in time.
    """
    from .retrieval import make_backend_for_agent
    import numpy as _np

    spent = dict.fromkeys(("open", "load", "encode", "search", "bm25", "graph", "fuse"), 0.0)
    began = time.perf_counter()

    @contextlib.contextmanager
    def _timed(step):
        t0 = time.perf_counter()
        try:
            yield
        finally:
            spent[step] += time.perf_counter() - t0

    try:
        with _timed("open"):
            backend = make_backend_for_agent(agent_root)
    except Exception:
        log.warning("Active Recall failed: the retrieval backend did not open", exc_info=True)
        return []

    faiss_results: list = []
    try:
        with _timed("load"):
            loaded = backend.vector.load()
            if loaded and embedding_provider is None:
                from .memory import get_embedding_provider
                embedding_provider = get_embedding_provider(local_files_only=True)
                log.info("Active Recall: created fallback EmbeddingProvider (local_files_only)")
            dims = None
            if loaded:
                dims = (embedding_provider.known_dimensions()
                        if hasattr(embedding_provider, "known_dimensions") else None)
                if dims is None:
                    dims = embedding_provider.dimensions
            stale = loaded and backend.vector.needs_rebuild(
                embedding_provider.model_name,
                max_tokens=int(embedding_provider.max_tokens),
                dimensions=dims,
            )
        if stale:
            log.info("Active Recall: vector index needs rebuild "
                     "(model, window or width changed), skipping search")
        elif loaded:
            q1_results: list = []
            q2_results: list = []
            # Q1 and Q2 as one turn: with the model in a model child no bulk request of an
            # index pass slips in between them (ADR-055 S4); a no-op otherwise.
            from .memory import EmbeddingProvider
            with (embedding_provider.query_turn() if isinstance(embedding_provider, EmbeddingProvider)
                  else contextlib.nullcontext()):
                if human_text:
                    with _timed("encode"):
                        q1_vec = _np.array(embedding_provider.embed(human_text), dtype=_np.float32)
                    with _timed("search"):
                        q1_results = search_visible(
                            lambda n: backend.vector.search(q1_vec, n), FAISS_TOP_K, visible)
                if context_text:
                    with _timed("encode"):
                        q2_vec = _np.array(embedding_provider.embed(context_text), dtype=_np.float32)
                    with _timed("search"):
                        q2_results = search_visible(
                            lambda n: backend.vector.search(q2_vec, n), FAISS_TOP_K, visible)
            faiss_results = q1_results + q2_results
            log.debug("Active Recall vector: %d results (Q1=%d + Q2=%d) — %s",
                      len(faiss_results), len(q1_results), len(q2_results),
                      [m.get("source_file", "?") for m, _ in faiss_results])
    except ModelNotCachedError as e:
        # What the user sees: nothing of it — the text and graph channels still answer.
        faiss_results = []
        log.info("Active Recall vector channel skipped: embedding model %s not cached",
                 e.model_name)
    except Exception:
        faiss_results = []
        log.warning("Active Recall vector channel failed; the other channels go on",
                    exc_info=True)

    keyword_results: list = []
    try:
        with _timed("bm25"):
            if backend.text.load():
                keyword_results = search_visible(
                    lambda n: backend.text.search(human_text or context_text, n),
                    BM25_TOP_K, visible)
                log.debug("Active Recall text: %d results — %s", len(keyword_results),
                          [m.get("source_file", "?") for m, _ in keyword_results])
    except Exception:
        keyword_results = []
        log.warning("Active Recall text channel failed; the other channels go on",
                    exc_info=True)

    graph_results: list = []
    try:
        with _timed("graph"):
            seed_files = list({m.get("source_file", "") for m, _ in faiss_results + keyword_results
                               if m.get("source_file")})
            kg = _get_knowledge_graph(agent_root) if seed_files else None
            if kg:
                graph_results = kg.graph_expand(seed_files, max_hops=GRAPH_MAX_HOPS)
        if graph_results:
            # Named like the other two channels, so "does a graph result carry a key
            # and an address" can be read here rather than waited for in a slot.
            log.debug("Active Recall Graph L7: %d results from %d seeds — %s",
                      len(graph_results), len(seed_files),
                      [(m.get("source_file", "?"), bool(m.get("source_path")))
                       for m, _ in graph_results])
    except Exception:
        # An absent graph is silent (the opener returns None); a broken one is not.
        graph_results = []
        log.warning("Active Recall Graph L7 failed; the vector and text channels go on",
                    exc_info=True)

    results: list = []
    try:
        with _timed("fuse"):
            results = backend.fuser.fuse(faiss_results, keyword_results,
                                         graph_results=graph_results)
    except Exception:
        log.warning("Active Recall failed: fusion", exc_info=True)

    log.info("Active Recall timings: open=%.3fs load=%.3fs encode=%.3fs search=%.3fs "
             "bm25=%.3fs graph=%.3fs fuse=%.3fs total=%.3fs "
             "(vector=%d text=%d graph=%d fused=%d)",
             spent["open"], spent["load"], spent["encode"], spent["search"],
             spent["bm25"], spent["graph"], spent["fuse"], time.perf_counter() - began,
             len(faiss_results), len(keyword_results), len(graph_results), len(results))
    return results


async def recall_off_loop(
    agent_root: pathlib.Path,
    task: Dict[str, Any],
    conversation_history: Optional[List[Dict[str, Any]]],
    session_state: Optional[Dict[str, Any]],
    embedding_provider: Optional[Any],
    memory_system_enabled: bool = True,
    active_recall_enabled: bool = True,
    visible: Optional[Callable[[Dict], bool]] = None,
) -> list:
    """This turn's fused Active Recall candidates, searched in a worker thread.

    The event loop serves everyone else while indexes load and queries are encoded.
    The turn waits at most `_RECALL_WAIT_SEC`; past it the turn gets [] and the run
    finishes in its worker with its result dropped. Nothing is recorded here: the
    injection log and the offer map are written by get_recall_block, which only the
    caller runs, on what this returned in time. [] also means no recall this turn.
    """
    queries = _recall_queries(task, conversation_history, session_state,
                              memory_system_enabled, active_recall_enabled)
    if queries is None:
        return []
    key = str(agent_root)
    if key in _recall_running:
        log.info("Active Recall skipped: the previous run for %s is still going",
                 pathlib.Path(agent_root).name)
        return []
    global _recall_pool
    if _recall_pool is None:
        from .loop import _DaemonToolPool
        _recall_pool = _DaemonToolPool(workers=_RECALL_WORKERS, name_prefix="dpc_active_recall")

    started = threading.Event()
    late = threading.Event()

    def _run() -> list:
        started.set()
        try:
            results = _recall_candidates(agent_root, queries[0], queries[1], embedding_provider,
                                         visible=visible)
        finally:
            _recall_running.discard(key)
        if late.is_set():
            log.info("Active Recall: late result for %s dropped (%d candidates)",
                     pathlib.Path(agent_root).name, len(results))
        return results

    _recall_running.add(key)
    try:
        return await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(_recall_pool, _run),
            timeout=_RECALL_WAIT_SEC)
    except asyncio.TimeoutError:
        late.set()
        log.info("Active Recall: no hints this turn, retrieval passed the %.1f s bound; "
                 "it finishes off the loop and its result is dropped", _RECALL_WAIT_SEC)
        return []
    except Exception:
        log.warning("Active Recall failed", exc_info=True)
        return []
    finally:
        # A run cancelled while still queued never starts, so it cannot clear itself.
        if not started.is_set():
            _recall_running.discard(key)


def _build_budget(
    agent_root: pathlib.Path,
    billing_model: Optional[str],
    provider_facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Whose engine answers, what kind of model, who pays per token — and the configured billing, if any.

    `billing` appears only when the agent's config sets `billing_model`; nothing
    known is printed as "unknown", never as "subscription".
    """
    facts = dict(provider_facts or {})
    budget: Dict[str, Any] = {
        "provider_alias": facts.get("provider_alias", "unknown"),
        "route": facts.get("route", "unknown"),
    }
    if facts.get("served_by"):
        budget["served_by"] = facts["served_by"]
    budget["provider_kind"] = facts.get("provider_kind", "unknown")
    budget["tokens_paid_by"] = facts.get("tokens_paid_by", "unknown")

    state_path = agent_root / "state" / "state.json"
    state_data = json.loads(read_text(state_path)) if state_path.exists() else {}
    if billing_model == "pay_per_use":
        spent = float(state_data.get("spent_usd", 0))
        total = float(state_data.get("budget_usd", 0))
        budget.update({
            "billing": "pay_per_use",
            "spent_usd": spent,
            "total_usd": total,
            "remaining_usd": max(0.0, total - spent),
        })
    else:
        if billing_model:
            budget["billing"] = billing_model
        if "tokens_used_total" in state_data:
            budget["agent_lifetime_tokens"] = int(state_data.get("tokens_used_total", 0))
    return budget


# Beside a turn-start context figure in the runtime section: it is never the current one.
STALE_TURN_START_NOTE = ("measured before this turn; after each tool round a live context line follows "
                         "when the window is known")


def _build_runtime_section(
    agent_root: pathlib.Path,
    task: Dict[str, Any],
    session_state: Optional[Dict[str, Any]] = None,
    billing_model: Optional[str] = None,
    provider_facts: Optional[Dict[str, Any]] = None,
    owner_turn: bool = True,
) -> str:
    """Build the runtime context section.

    billing_model is the agent's configured `billing_model`, None when the config
    does not set it. provider_facts is `provider_facts.provider_facts_for(...)`.
    """
    task_info = {"id": task.get("id"), "type": task.get("type")}
    chat_ctx = task.get("chat_context")
    if chat_ctx:
        task_info["chat_type"] = chat_ctx.get("chat_type", "unknown")
        task_info["chat_name"] = chat_ctx.get("chat_name", "")
        task_info["chat_id"] = chat_ctx.get("chat_id", "")
        task_info["description"] = chat_ctx.get("description", "")
        task_info["participants"] = chat_ctx.get("participants", [])
        # The rest of the group's block, as the builder made it (service._group_chat_context).
        for key, value in chat_ctx.items():
            task_info.setdefault(key, value)
    runtime_data = {
        "utc_now": utc_now_iso(),
        "agent_root": str(agent_root),
        "task": task_info,
    }
    if owner_turn:
        runtime_data["scratch_dir"] = str(pathlib.Path(agent_root) / AGENT_SCRATCH_DIRNAME)

    # What this agent has already asked to be woken up for. Without it the
    # agent cannot tell that deferring is possible at all — schedule_task was
    # enabled for a month and used once — and cannot see that the check it is
    # about to schedule is already queued.
    deferred = _deferred_tasks_digest(
        agent_root, only_conversation=None if owner_turn else str(task.get("id") or ""))
    if deferred:
        runtime_data["deferred_tasks"] = deferred

    try:
        runtime_data["budget"] = _build_budget(agent_root, billing_model, provider_facts)
    except Exception:
        log.debug("Failed to read budget info", exc_info=True)

    # Session state from ConversationMonitor (token usage, context window)
    if session_state:
        token_limit = session_state.get("tokens_limit") or 204800
        history_tokens = session_state.get("history_tokens", 0)
        # 0 is what the monitor holds when nothing was measured in this chat; a
        # real prompt is never 0 tokens, so it is printed as null (unknown).
        tokens_after_last_response = session_state.get("tokens_after_last_response") or None
        runtime_data["session"] = {
            "messages_count": session_state.get("messages_count", 0),
            "tokens_limit": token_limit,
            # history_tokens: conversation text only (user+assistant ÷4). Matches UI token counter.
            "history_tokens": history_tokens,
            "history_usage_percent": session_state.get("history_usage_percent", 0),
            # tokens_after_last_response: full LLM context measured AFTER the previous response
            # (system + memory + tools + history). ONE REQUEST STALE — during the current
            # request this is a lower bound on actual usage. Pair with *_at timestamp for
            # freshness. Matches "Context size: X%" in dpc-client.log.
            "tokens_after_last_response": tokens_after_last_response,
            "tokens_after_last_response_at": (
                session_state.get("tokens_after_last_response_at")
                if tokens_after_last_response else None),
            "context_usage_percent": (
                session_state.get("context_usage_percent")
                if tokens_after_last_response else None),
        }
        if tokens_after_last_response:
            # This section is built once, at turn start, and the figure above was measured
            # after the previous response, possibly days ago in an idle chat. It is said in
            # words so the model does not plan a long turn on it; the loop adds the live
            # figure after each tool round (loop.context_budget_line).
            runtime_data["session"]["measured_before_this_turn"] = True
            runtime_data["session"]["note"] = STALE_TURN_START_NOTE
        breakdown = session_state.get("context_breakdown")
        if breakdown:
            runtime_data["session"]["context_breakdown"] = breakdown

    return "## Runtime context\n\n" + json.dumps(runtime_data, ensure_ascii=False, indent=2)


def _build_memory_sections(memory: Memory) -> List[str]:
    """Build the scratchpad, identity and dialogue summary sections.

    The morning brief is not here: it changes once and is gone, so in this block it
    changed the system prefix for one turn and again on the next. It rides in the
    first turn's tail instead (_pending_morning_brief, ADR-014 amendment 2026-11-10).
    That tail is recorded and replayed with it, so it stays in that message.
    """
    sections = []

    scratchpad_raw = memory.load_scratchpad()
    scratchpad_shown = clip_text(scratchpad_raw, 90000)
    scratchpad_section = "## Scratchpad\n\n" + scratchpad_shown
    if scratchpad_shown != scratchpad_raw:
        scratchpad_section += (
            "\n\n> **This scratchpad is incomplete.** Only its first and last part are "
            f"above; the middle is missing. The whole file is {len(scratchpad_raw)} "
            f"characters at {memory.scratchpad_path()}. A question about what lies "
            "between the two ends cannot be answered from this section — read the file "
            "directly (read_file, with offset/limit)."
        )
    sections.append(scratchpad_section)

    identity_raw = memory.load_identity()
    sections.append("## Identity\n\n" + clip_text(identity_raw, 80000))

    # Dialogue summary
    summary_text = memory.load_dialogue_summary()
    if summary_text.strip():
        sections.append("## Dialogue Summary\n\n" + clip_text(summary_text, 20000))

    return sections


_MORNING_BRIEF_HEADING = "## Morning Brief (Sleep Consolidation)"


def _morning_brief_path(memory: Memory) -> pathlib.Path:
    conv_dir = memory.agent_root.parent.parent / "conversations" / memory.agent_root.name
    return conv_dir / "morning_brief.json"


def _pending_morning_brief(memory: Memory) -> Optional[Tuple[str, Dict[str, Any]]]:
    """The 1:1 agent's morning brief that no turn and no chat post has used yet.

    Returns (the section as the model reads it, the brief as stored) or None. Reads
    only; _mark_morning_brief_consumed is called by whoever sent the request that
    carried the section, once the model has answered it (see run_llm_loop).
    """
    try:
        path = _morning_brief_path(memory)
        if not path.exists():
            return None
        brief = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(brief, dict) or brief.get("consumed", False):
            return None
        parts = [_MORNING_BRIEF_HEADING + "\n"]
        if brief.get("summary"):
            parts.append(brief["summary"])
        decisions = brief.get("key_decisions", [])
        if decisions:
            parts.append("\n**Key decisions:**")
            for d in decisions[:5]:
                parts.append(f"- {d.get('decision', '')} ({d.get('session', '')})")
        unresolved = brief.get("unresolved", [])
        if unresolved:
            parts.append("\n**Unresolved:**")
            for u in unresolved[:5]:
                parts.append(f"- {u.get('topic', '')}")
        return "\n".join(parts), brief
    except Exception as e:
        log.debug("Morning brief read skipped: %s", e)
        return None


def _mark_morning_brief_consumed(memory: Memory, brief: Dict[str, Any]) -> None:
    """Record that a request carrying the brief was answered: it is not offered again."""
    try:
        brief["consumed"] = True
        _morning_brief_path(memory).write_text(
            json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("Morning brief answered in the first turn's tail and marked consumed")
    except Exception:
        # Not marked: the next turn offers it again, which is the lesser loss.
        log.warning("Morning brief could not be marked consumed", exc_info=True)


def _build_recent_sections(memory: Memory, task_id: str = "") -> List[str]:
    """Build recent progress, tools, events sections."""
    sections = []

    progress_entries = memory.read_jsonl_tail("progress.jsonl", 200)
    if task_id:
        progress_entries = [e for e in progress_entries if e.get("task_id") == task_id]
    progress_summary = memory.summarize_progress(progress_entries, limit=15)
    if progress_summary:
        sections.append("## Recent progress\n\n" + progress_summary)

    tools_entries = [e for e in memory.read_jsonl_tail("tools.jsonl", 200) if is_outcome(e)]
    if task_id:
        tools_entries = [e for e in tools_entries if e.get("task_id") == task_id]
    tools_summary = memory.summarize_tools(tools_entries)
    if tools_summary:
        sections.append("## Recent tools\n\n" + tools_summary)

    events_entries = memory.read_jsonl_tail("events.jsonl", 200)
    if task_id:
        events_entries = [e for e in events_entries if e.get("task_id") == task_id]
    events_summary = memory.summarize_events(events_entries)
    if events_summary:
        sections.append("## Recent events\n\n" + events_summary)

    return sections


def _skill_marker(
    skill: Dict[str, Any],
    allowed_tools: Optional[set],
    all_tools: Optional[Dict[str, bool]],
) -> str:
    """Why a skill cannot be followed as written here, or "" if nothing stops it.

    Reads the same allowed/all tool sets as the capabilities section. allowed_tools
    None means no firewall, so only retired names can be caught.
    """
    retired = list(skill.get("retired_tools") or [])
    notes = []
    if allowed_tools is not None:
        missing = [t for t in skill.get("required_tools") or []
                   if t not in allowed_tools and t not in retired]
        unknown = [t for t in missing if all_tools is not None and t not in all_tools]
        disabled = [t for t in missing if t not in unknown]
        if disabled:
            notes.append(f"needs {', '.join(disabled)} — disabled by firewall")
        if unknown:
            notes.append(f"needs {', '.join(unknown)} — no such tool")
    if retired:
        noun = "tool" if len(retired) == 1 else "tools"
        notes.append(f"references retired {noun} {', '.join(retired)}")
    return f" ({'; '.join(notes)})" if notes else ""


def _build_skills_section(
    skill_store: Optional[Any],
    allowed_tools: Optional[set] = None,
    all_tools: Optional[Dict[str, bool]] = None,
    visibility: Optional[str] = None,
) -> str:
    """Build the Available Skills section for the system prompt semi-stable block.

    A skill whose tools this agent cannot call is still listed, with the reason. The
    turn's visibility (ADR-049 Decision 6) narrows the list: "none" lists nothing,
    "shareable" only the skills marked `sharing.shareable: true`; None or "all" lists
    every skill.
    """
    if skill_store is None or visibility == "none":
        return ""
    try:
        skills = skill_store.list_skills()
        if visibility == "shareable":
            shareable = {s.get("name") for s in skill_store.list_shareable_skills()}
            skills = [s for s in skills if s.get("name") in shareable]
        if not skills:
            return ""
        lines = [
            "## Available Skills",
            "",
            "Before starting a complex task, call `execute_skill(skill_name, request)` to load",
            "the recommended strategy. Choose the skill whose description best matches your task.",
            "",
        ]
        for s in skills:
            desc = s.get("description", "").replace("\n", " ").strip()
            if len(desc) > 160:
                desc = desc[:160].rsplit(" ", 1)[0] + "..."
            marker = _skill_marker(s, allowed_tools, all_tools)
            lines.append(f"- **{s['name']}**{marker}: {desc}")
        return "\n".join(lines)
    except Exception:
        log.debug("Failed to build skills section", exc_info=True)
        return ""


def _build_capabilities_section(
    agent_root: pathlib.Path,
    allowed_tools: Optional[set] = None,
    all_tools: Optional[Dict[str, bool]] = None,
    sandbox_read_only: Optional[List[str]] = None,
    sandbox_read_write: Optional[List[str]] = None,
    owner_only_withheld: Optional[set] = None,
) -> str:
    """Build the capabilities section from firewall data.

    `owner_only_withheld`, on a turn that is not the owner's, names the owner_only
    tools: they are listed as owner-only, not as disabled by the firewall, since no
    setting enables them on such a turn.

    Enabled tools are already visible to the agent via tool schemas passed to the LLM.
    This section adds: the sandbox root, where the extended paths are listed, and
    disabled tools (transparency). sandbox_read_only/read_write are accepted and not
    rendered here any more — see _build_sandbox_paths_section.

    Args:
        agent_root: Agent storage root (real path)
        allowed_tools: Set of tool names the agent can use (from firewall)
        all_tools: Dict of all tool names → default enabled (from firewall)
        sandbox_read_only: Extended sandbox read-only paths
        sandbox_read_write: Extended sandbox read-write paths
    """
    # The extended paths themselves are not listed here: this text sits in the cached
    # system block ahead of all history, and a path added in the firewall would cold-
    # prefill every agent on the profile. They travel in the turn context instead
    # (_build_sandbox_paths_section); the tools enforce them either way.
    lines = [
        "## Your Tools & Capabilities",
        "",
        f"Sandbox: `{agent_root}`",
        f"Scratch folder: `{pathlib.Path(agent_root) / AGENT_SCRATCH_DIRNAME}` "
        "(inside your sandbox — put temporary scripts, plots, and outputs here: "
        "`run_shell` runs inside your sandbox without per-command path approval and "
        "`chat_post_file` can post files from here. Work outside your sandbox — including "
        "shared `~/.dpc/temp` — requires a shell approval per command unless granted in "
        "firewall, and `chat_post_file` refuses files inside `~/.dpc/` outside your own "
        "sandbox. In a group with another node, use that chat's `chats/<chat_id>/` folder instead.)",
        "Extended access outside the sandbox (configured in firewall) is listed under "
        "\"## Extended access\" in the turn context of the latest message.",
    ]

    if all_tools is None:
        lines.append("")
        lines.append("Tool permissions not available (no firewall). All tools allowed.")
        return "\n".join(lines)

    allowed = allowed_tools or set()
    withheld = set(owner_only_withheld or ())
    owner_only = [t for t, v in all_tools.items() if isinstance(v, bool) and t in withheld]
    disabled = [t for t, v in all_tools.items()
                if isinstance(v, bool) and t not in allowed and t not in withheld]

    lines.append("")
    lines.append(f"You have **{len(allowed)} enabled tools** (see tool schemas for details).")

    if disabled:
        lines.append("")
        lines.append(f"**Disabled by firewall ({len(disabled)} tools):** {', '.join(disabled)}")
        lines.append("These exist but are blocked. Ask Mike to enable in privacy_rules.json if needed.")

    if owner_only:
        lines.append("")
        lines.append(f"**Owner-only, not available in this turn ({len(owner_only)} tools):** "
                     f"{', '.join(owner_only)}")
        lines.append("These run only on the owner's own turns, and this turn is not the owner's. "
                     "No setting enables them here.")

    return "\n".join(lines)


def _build_sandbox_paths_section(
    sandbox_read_only: Optional[List[str]] = None,
    sandbox_read_write: Optional[List[str]] = None,
) -> str:
    """The extended sandbox paths, for the per-turn tail. Volatile: Mike adds a
    path and every agent on the profile would lose its prefix if this stood in
    the system block."""
    lines = ["## Extended access"]
    if sandbox_read_only or sandbox_read_write:
        for p in (sandbox_read_only or []):
            lines.append(f"  - `{p}` (read-only)")
        for p in (sandbox_read_write or []):
            lines.append(f"  - `{p}` (read-write)")
    else:
        lines.append("No extended sandbox paths configured. Ask Mike to add paths to firewall if needed.")
    return "\n".join(lines)


# The extended-access section on a turn that may not see EXT (ADR-048): no path names.
EXTENDED_ACCESS_CLOSED = ("## Extended access\n"
                          "Extended paths are not open on this turn: it is not the owner's.")

_RECALL_BLOCK_RE = re.compile(
    r"Active Recall\n(?:--- ACTIVE RECALL ---\n.*?--- END RECALL ---\n"
    r"|--- RECALL HINTS: .*? ---\n)(?:\n\n)?", re.S)
# [group] is how a group knowledge row's source_layer prints (ADR-056); either case.
_HINT_KEY_RE = re.compile(r"\[(?:EXT|L\d+|(?i:group))\]\s+(\S+)")
_MORNING_BRIEF_RE = re.compile(
    r"\n\n" + re.escape(_MORNING_BRIEF_HEADING) + r"\n.*?(?=\n" + re.escape("</turn_context>") + r"$)",
    re.S)
_EXTENDED_LIST_RE = re.compile(
    r"## Extended access\n(?:  - `[^`\n]*` \((?:read-only|read-write)\)(?:\n|$))+")


def strip_closed_layers(tail: str, open_layers: frozenset,
                        open_groups: Optional[frozenset] = None) -> str:
    """A replayed tail without the recall blocks that name a closed layer or a group
    this turn may not read (ADR-056), without extended path names when EXT is closed,
    and without the morning brief (L5 memory, the last section of the tail) when L5 is
    closed."""
    from .active_recall import may_see_row

    def _closed(key: str) -> bool:
        # The recall filter's own predicate: with every layer open a non-group key
        # is never cut, so an owner's tail stays byte for byte (its KV prefix).
        return not may_see_row({"source_file": key}, open_layers, open_groups)

    def _recall(match: "re.Match") -> str:
        keys = _HINT_KEY_RE.findall(match.group(0))
        closed = any(_closed(k.rstrip(",:")) for k in keys)
        return "" if closed else match.group(0)

    out = _RECALL_BLOCK_RE.sub(_recall, tail)
    if "L5" not in open_layers:
        out = _MORNING_BRIEF_RE.sub("", out)
    if "EXT" not in open_layers:
        out = _EXTENDED_LIST_RE.sub(
            lambda m: EXTENDED_ACCESS_CLOSED + ("\n" if m.group(0).endswith("\n") else ""), out)
    return out


def derive_history_role(
    hist_msg: Dict[str, Any],
    reader_identity: Dict[str, str],
    is_group: bool,
) -> Optional[str]:
    """Per-reader role derivation (ADR-031 §2): the reader's own messages map
    to assistant, everything else to user; None excludes the record.

    Agent matching uses the composite key (agent_owner, sender_name) per
    ADR-023 — agent_owner holds the owner node_id, shared by all agents of a
    node, so only the pair is unique. The sender_name fallback for records
    without identity fields is 1:1-only.
    """
    sender_type = hist_msg.get("sender_type")
    if sender_type == "system":
        return None
    if sender_type == "human":
        return "user"

    sender_name = hist_msg.get("sender_name") or ""
    reader_name = reader_identity.get("display_name") or ""

    if sender_type == "agent":
        owner = hist_msg.get("agent_owner")
        if (owner
                and owner in (reader_identity.get("node_id"), reader_identity.get("agent_id"))
                and sender_name == reader_name):
            return "assistant"
        return "user"

    if not sender_name:
        stored = hist_msg.get("role")
        if not is_group and stored in ("user", "assistant"):
            return stored
        return "user"
    if not is_group and reader_name and sender_name == reader_name:
        return "assistant"
    return "user"


# The kind half of the marker: who wrote the line. "external agent" comes only
# from the record's stored `author_kind` — decided once at arrival against the
# group's `ext:` registrations (GroupTextHandler), never re-derived at render
# time, so a tag removed later does not relabel old lines. Everything else is
# the record's own `sender_type`, and a record that carries none says only
# which node wrote it.
_KIND_WORDS_BY_SENDER_TYPE = {"human": "human", "agent": "agent"}

# The verdict half: whether the record was checked, in the words the chat row
# and the glossary already use (ui messageVerdict.ts; `local_wake_sender` for
# this node's own). A word this build does not know is shown as itself: hiding
# it would turn an unknown verdict into a clean one.
_VERDICT_WORDS = {
    "verified": "signature verified",
    "unverified": "awaiting certificate",
    "legacy": "unsigned, older format",
    "own": "written on this node",
}


def _author_kind_word(record: Dict[str, Any]) -> str:
    kind = _KIND_WORDS_BY_SENDER_TYPE.get(record.get("sender_type"), "node")
    if record.get("author_kind") == "external agent":
        return "external agent"
    return kind


def _verdict_word(record: Dict[str, Any]) -> str:
    verdict = record.get("verification") or "legacy"
    return _VERDICT_WORDS.get(verdict, verdict)


def history_prefix(record: Dict[str, Any]) -> str:
    """`[#idx | HH:MM:SS | sender | kind | verdict] ` — the marker every history
    line carries, and since (F) the marker the current message carries too. One
    function so the two renderings cannot drift apart: a byte of difference
    here is a cold prefill.

    The last two parts are the two facts a name alone never carried
    (A-HISTORY-LINE-DOES-NOT-SAY-WHETHER-ITS-AUTHOR-CAN-DECIDE): who wrote the
    line — human, agent, external agent, node — and whether it was checked, the
    signature verdict's own words. Two separate parts, never one. Empty leading
    parts are skipped as they always were; the kind and the verdict never are,
    because a line without them is a line that hides its author's nature."""
    msg_index = record.get("msg_index", "")
    timestamp = record.get("timestamp", "") or ""
    sender = record.get("sender_name", "") or ""
    prefix_parts = [f"#{msg_index}" if msg_index else ""]
    if timestamp:
        ts_display = timestamp.split('T')[1][:8] if 'T' in timestamp else timestamp
        prefix_parts.append(ts_display)
    if sender:
        prefix_parts.append(sender)
    prefix_parts.append(_author_kind_word(record))
    prefix_parts.append(_verdict_word(record))
    return f"[{' | '.join(p for p in prefix_parts if p)}] "


# How much of the message a reply answers is said again beside the reply.
ANSWERED_WORDS_CHARS = 120


def answered_marker(record: Dict[str, Any], by_id: Dict[str, Dict[str, Any]]) -> str:
    """`[in answer to #12 Mike: "first words"]` for a record that answers another, else "".

    The pointer (`reply_to_message_id`) was kept and shown to people only, so an agent
    asked "take this one" could not tell which. The answered record's own words come
    before the ones it quotes; they may be another node's, so they stay one short line
    that cannot close its bracket. The same records render the same bytes every turn.
    """
    pointer = record.get("reply_to_message_id")
    if not isinstance(pointer, str) or not pointer or pointer == record.get("id"):
        return ""
    answered = by_id.get(pointer)
    if answered is None:
        return "[in answer to a message that is not in this history]"
    number = answered.get("msg_index")
    who = " ".join(part for part in (f"#{number}" if number else "",
                                     _marker_text(answered.get("sender_name") or "")) if part)
    content = str(answered.get("content") or "")
    own = "\n".join(line for line in content.splitlines() if not line.lstrip().startswith(">"))
    words = _marker_text(own, None) or _marker_text(content, None)
    if len(words) > ANSWERED_WORDS_CHARS:
        words = words[:ANSWERED_WORDS_CHARS].rstrip() + "…"
    said = f'"{words}"' if words else "no text"
    return f"[in answer to {who or 'a message'}: {said}]"


def _with_what_it_answers(record: Dict[str, Any], by_id: Dict[str, Dict[str, Any]], body: str) -> str:
    marker = answered_marker(record, by_id)
    return f"{marker}\n{body}" if marker else body


def records_by_id(records: Optional[List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    return {str(r["id"]): r for r in records or [] if isinstance(r, dict) and r.get("id")}


# How much of a failed turn's notice goes back into the prompt.
FAILED_TURN_REPLAY_CHARS = 200

# What a group reads in place of a failed turn's error. A group record carries
# no `turn_end`, so nothing caps it: the error, signed and posted, would reach
# every member's disk and every agent's prompt whole. The error itself stays on
# the owner's node (task_results, an error toast).
FAILED_TURN_NOTICE = "⚠️ No answer this time: the run failed. Its owner was shown the error."


# What a turn the user stopped says of itself on the turns after it. The summary the
# loop asks for after a Stop is written as an ordinary answer, so the record alone would
# not tell the agent that its user ended the turn. Rendered from `turn_end` and the
# text, nothing else, so the same record renders the same bytes every time.
USER_STOPPED_MARK = "[The user pressed Stop and ended this turn early.]"
USER_KILLED_MARK = "[The user pressed Stop, then Kill: this turn was ended at once, with no summary.]"
# How every notice of a stopped turn opens: the loop's own "⚠️ Stopped by user after N
# rounds." and the group post's "⚠️ Stopped by <who> — summary of where it stopped:"
# (loop.py `group_stop_post_text`). Text that opens so says the Stop itself.
STOPPED_TEXT_OPENING = "⚠️ Stopped by"
COPIED_STOP_NOTICE_FALLBACK = (
    "No answer this time: the model's reply began with a stop notice and was withheld."
)


def _with_the_stop_mark(record: Dict[str, Any], body: str) -> str:
    """Replay stopped/killed turns with the stop mark and any trailing body (without the opening `⚠️ Stopped by` line)."""
    turn_end = record.get("turn_end")
    stripped = body.lstrip()
    if turn_end == "killed":
        if stripped.startswith(STOPPED_TEXT_OPENING):
            _, _, tail = stripped.partition("\n")
            rest = tail.strip()
            return f"{USER_KILLED_MARK}\n{rest}" if rest else USER_KILLED_MARK
        return USER_KILLED_MARK
    if turn_end == "stopped":
        if not body.strip():
            return USER_STOPPED_MARK
        if stripped.startswith(STOPPED_TEXT_OPENING):
            _, _, tail = stripped.partition("\n")
            rest = tail.strip()
            return f"{USER_STOPPED_MARK}\n{rest}" if rest else USER_STOPPED_MARK
        return f"{USER_STOPPED_MARK}\n{body}"
    if (
        turn_end is None
        and (record.get("role") == "assistant" or record.get("sender_type") == "agent")
        and stripped.startswith(STOPPED_TEXT_OPENING)
    ):
        first_line, _, tail = stripped.partition("\n")
        rest = tail.strip()
        mark = USER_KILLED_MARK if "killed" in first_line.lower() else USER_STOPPED_MARK
        return f"{mark}\n{rest}" if rest else mark
    return body


def _is_local_owner_user_record(record: Dict[str, Any], owner_node_id: Optional[str] = None) -> bool:
    """Whether `record` was authored locally on this node by its owner (safe to honor unsigned `vision_result`)."""
    if record.get("role") != "user":
        return False
    sender = record.get("sender_node_id")
    if sender in (None, "", "user"):
        return True
    return bool(owner_node_id and sender == owner_node_id)


def history_body(record: Dict[str, Any], owner_node_id: Optional[str] = None) -> str:
    """The text a history record is replayed with — a function of the record
    alone, so the same record renders the same bytes on every later turn."""
    content = record.get("content", "") or ""
    if record.get("turn_end") == "failed":
        lines = content.strip().splitlines()
        return lines[0][:FAILED_TURN_REPLAY_CHARS] if lines else ""
    body = _with_the_stop_mark(record, content)
    markers = (
        image_attachment_markers(record, owner_node_id=owner_node_id)
        + file_attachment_markers(record, owner_node_id=owner_node_id)
    )
    if markers:
        body = (body + "\n\n" if body else "") + "\n".join(markers)
    return body


_MARKER_NAME_CHARS = 80
_CONVERSATION_FILE = re.compile(r"conversations[\\/]([^\\/]+)[\\/]files[\\/](.+)$")


def _marker_text(value: Any, chars: Optional[int] = _MARKER_NAME_CHARS) -> str:
    """A name from a record as one short, bracket-free run of text. A peer picks
    the filename of a group image, and it is read by the model as part of the
    prompt, so a newline or a closing bracket must not end the marker early."""
    text = re.sub(r"[\x00-\x1f\x7f\[\]]", " ", str(value))
    return " ".join(text.split())[:chars]


def image_attachment_markers(record: Dict[str, Any], owner_node_id: Optional[str] = None) -> List[str]:
    """One line per image attached to a history record, for the model to read.

    Only the picture's turn carries the picture (the vision input); every later
    turn replays the record's text, which for "what is this?" says nothing of
    an image. The marker names the file, its size in pixels when known, and where
    it is kept, as a path under the DPC home, so the machine's user name never
    travels in the prompt. The agent passes that path to describe_image as written
    (`ToolContext.sandbox_or_chat_file`, Mike's call, 2026-12-11): composing an
    absolute path from it went wrong twice in one turn. It opens only in the
    `files/` of the agent's own chats (`reads_own_chat_files`) and the turn's
    audience still decides, so the marker says so instead of promising it.
    A record whose image was not kept on disk says so. The thumbnail and the
    bytes never go in. A function of the record alone, like `history_body`.
    """
    out: List[str] = []
    for att in record.get("attachments") or []:
        if not isinstance(att, dict) or att.get("type") != "image":
            continue
        name = _marker_text(att.get("filename") or "image")
        dims = att.get("dimensions")
        size = ""
        if isinstance(dims, dict) and dims.get("width") and dims.get("height"):
            size = f", {_marker_text(dims['width'])}x{_marker_text(dims['height'])}"
        file_path = att.get("file_path")
        if not file_path:
            line = f"[image: {name}{size}; not kept on disk, it was visible in that turn only]"
        else:
            where = _kept_at(file_path, name)
            line = (f"[image: {name}{size}; kept at {where} under the DPC home"
                    f"{_how_to_open(where, 'describe_image')}]")
        vl = att.get("vision_result")
        if (
            (_is_local_owner_user_record(record, owner_node_id) or att.get("vision_verified") is True)
            and isinstance(vl, str)
            and vl.strip()
            and f"[VL] image description ({name}):" not in (record.get("content") or "")
        ):
            line = f"{line}\n[VL] image description ({name}):\n{vl.strip()[:4000]}"
        out.append(line)
    return out


def _how_to_open(where: str, tool: str) -> str:
    """The tail of a kept-at marker: how `tool` opens what `_kept_at` printed.

    A `conversations/...` path is passed as written (ToolContext.sandbox_or_chat_file);
    the bare-name fallback names no path a tool takes, so it keeps the older wording.
    """
    if where.startswith("conversations/"):
        return (f"; pass this path to {tool} as written, not as an absolute path; it opens "
                "where this turn may read your own chats' files")
    return (f" (the folder above agents/ in your sandbox path); {tool} can open it "
            "where your read access reaches that folder")


# The longest name one path segment can have (NTFS, ext4, APFS): a kept-at path
# is cut only past it, never at the display length of `_MARKER_NAME_CHARS`.
_PATH_SEGMENT_CHARS = 255
# What a kept-at path cannot carry and stay one bracketed line: control characters
# (C0, DEL, C1, among them every line break `str.splitlines` knows) and the
# marker's own brackets.
_PATH_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f  \[\]]")
_NOT_EXACT = (" (not exact: the name on disk is longer or holds characters this line "
              "cannot carry; list that folder to find it)")


def _path_segment(part: str) -> Tuple[str, bool]:
    """One segment of a kept-at path, verbatim, and whether it had to be changed.

    Not `_marker_text`: that one collapses runs of spaces and cuts at 80
    characters for display, and a path changed that way names no file (a song
    called "a   b.mp3" was printed "a b.mp3", and the agent that followed it
    got "file not found"). Here only what could end the marker or start a line
    of its own is replaced, with "?", and the segment is cut only past the
    filesystem's own limit; either change is reported, so the marker can say
    the path is not exact instead of printing a wrong one as if it were right.
    """
    safe = _PATH_UNSAFE.sub("?", part)
    cut = safe[:_PATH_SEGMENT_CHARS]
    return cut, cut != part


def _kept_at(file_path: Any, name: str) -> str:
    """Where an attachment is kept, as a path under the DPC home, never the absolute one.

    The path is the one on disk, character for character (`_path_segment`), so
    a file tool opens it as printed; when it cannot be, the marker says so.
    """
    found = _CONVERSATION_FILE.search(str(file_path))
    if found:
        parts = [found.group(1)] + re.split(r"[\\/]", found.group(2))
        segments = [_path_segment(part) for part in parts]
        path = "conversations/{}/files/{}".format(
            segments[0][0], "/".join(text for text, _ in segments[1:]))
        return path + (_NOT_EXACT if any(changed for _, changed in segments) else "")
    base, changed = _path_segment(re.split(r"[\\/]", str(file_path))[-1] or name)
    return f"this chat's files folder, as {base}" + (_NOT_EXACT if changed else "")


# The attachment types `file_attachment_markers` names, and the word each is named with.
_FILE_MARKER_KINDS = {"file": "file", "voice": "voice message"}


def file_attachment_markers(record: Dict[str, Any], owner_node_id: Optional[str] = None) -> List[str]:
    """One line per file or voice message attached to a history record.

    The sibling of `image_attachment_markers` for what a model cannot see: an
    mp3, a PDF or a voice note sent into a chat reached the agent as the record's
    text alone ("Sent file: x.mp3 (4.69 MB)"), with nothing saying where the
    bytes are. The marker names the file, its MIME type, its size, and where it
    is kept under the DPC home, in the same words the image marker uses, so the
    agent can open it with a file tool (read_file, read_document,
    transcribe_audio_file) on a later turn. Images keep their own marker: they also
    went in as vision input, and describe_image is their tool. Nothing of the
    file's content goes in. A function of the record alone, like `history_body`.
    """
    out: List[str] = []
    for att in record.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        kind = _FILE_MARKER_KINDS.get(att.get("type"))
        if not kind:
            continue
        name = _marker_text(att.get("filename") or kind)
        details = [_marker_text(att.get("mime_type") or "application/octet-stream")]
        size_mb = att.get("size_mb")
        if isinstance(size_mb, (int, float)) and not isinstance(size_mb, bool):
            details.append(f"{size_mb} MB")
        voice_metadata = att.get("voice_metadata")
        duration = voice_metadata.get("duration_seconds") if isinstance(voice_metadata, dict) else None
        if duration is None:
            # A kept audio file's own length (keep_agent_chat_attachment); 0 is unmeasured.
            duration = att.get("duration_seconds") or None
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            details.append(f"{duration:g} s")
        described = f"{name}, {', '.join(details)}"
        file_path = att.get("file_path")
        if not file_path:
            out.append(f"[{kind}: {described}; not kept on disk on this node]")
            continue
        where = _kept_at(file_path, name)
        line = (f"[{kind}: {described}; kept at {where} under the DPC home"
                f"{_how_to_open(where, 'a file tool')}]")
        vl = att.get("vision_result")
        if (
            (_is_local_owner_user_record(record, owner_node_id) or att.get("vision_verified") is True)
            and isinstance(vl, str)
            and vl.strip()
            and f"[VL] image description ({name}):" not in (record.get("content") or "")
        ):
            line = f"{line}\n[VL] image description ({name}):\n{vl.strip()[:4000]}"
        out.append(line)
    return out


def build_llm_messages(
    agent_root: pathlib.Path,
    memory: Memory,
    task: Dict[str, Any],
    system_prompt: Optional[str] = None,
    dpc_context: Optional[Dict[str, Any]] = None,
    session_state: Optional[Dict[str, Any]] = None,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    skill_store: Optional[Any] = None,
    allowed_tools: Optional[set] = None,
    all_tools: Optional[Dict[str, bool]] = None,
    sandbox_read_only: Optional[List[str]] = None,
    sandbox_read_write: Optional[List[str]] = None,
    embedding_provider: Optional[Any] = None,
    billing_model: Optional[str] = None,
    provider_facts: Optional[Dict[str, Any]] = None,
    reader_identity: Optional[Dict[str, str]] = None,
    extended_read_enabled: bool = True,
    shared_knowledge_enabled: bool = True,
    sent_annotations: Optional[Dict[str, str]] = None,
    extended_path_allowed: Optional[Callable[[str], bool]] = None,
    memory_system_enabled: bool = True,
    active_recall_enabled: bool = True,
    max_recall_results: int = 3,
    recall_results: Optional[list] = None,
    open_layers: Optional[frozenset] = None,
    owner_only_withheld: Optional[set] = None,
    open_groups: Optional[frozenset] = None,
    skill_visibility: Optional[str] = None,
    previous_answer_note: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Build the full LLM message context for a task.

    Args:
        agent_root: Agent storage root (~/.dpc/agents/{agent_id}/)
        memory: Memory instance for scratchpad/identity/logs
        task: Task dict with id, type, text, etc.
        system_prompt: Optional custom system prompt
        dpc_context: Ignored. Kept so old callers do not break: since
            2026-09-18 personal/device context is read through the
            get_dpc_context tool, never pasted into a tail that is replayed
            byte-for-byte every later turn.
        session_state: Optional session state from ConversationMonitor
                      (tokens_used, tokens_limit, usage_percent, etc.)
        conversation_history: Optional list of previous message dicts from
                              ConversationMonitor (all turns except the current one)
        reader_identity: Reading agent identity for per-reader role derivation
                         (ADR-031): {"agent_id", "display_name", "node_id"}.
                         None = stored role is used (legacy callers).
        skill_store: Optional skill store for skill listing
        allowed_tools: Set of tool names allowed by firewall (None = all allowed)
        all_tools: Dict of all tool names → default enabled from firewall
        sandbox_read_only: Extended sandbox read-only paths from firewall
        sandbox_read_write: Extended sandbox read-write paths from firewall
        extended_read_enabled: Whether the agent may read outside its sandbox. Decides
                               whether an Active Recall hint for an external file can
                               offer an address at all, or has to say it cannot.
        shared_knowledge_enabled: Whether the agent may read the shared human layer
                               right now. Revocation cannot reach the index, so a
                               hint asks the gate here — and with it shut an L6
                               document is dropped rather than quoted, because the
                               index holds 500 characters of it.
        extended_path_allowed: read_file's per-path grant check, asked now. An
                               external document whose path it refuses gets no hint
                               at all; None skips the check.
        memory_system_enabled: The agent's `memory.enabled`. Off means no recall
                               work at all this turn.
        active_recall_enabled: The agent's `memory.active_recall`: the hints alone.
        max_recall_results: The agent's `memory.max_recall_results`, the hint count.
        recall_results: This turn's fused recall candidates, already searched by the
                        caller off the event loop (recall_off_loop); [] means none.
                        None searches here, inline, on the calling thread.
        open_layers: The memory layers this turn may see (agent.open_layers, ADR-048).
                     Without L5 the memory sections (Scratchpad, Identity, Dialogue
                     Summary), the knowledge index and the morning brief stay out and
                     the brief is not consumed; without EXT no extended path is
                     named; recall rows and replayed hint tails of closed layers are
                     dropped. None is every layer (callers before the marks).
        open_groups: The groups whose knowledge this turn may see (ADR-056 Decision 4,
                     DpcAgent.open_groups). Group knowledge rows and replayed hint tails
                     of any other group are dropped; None shows no group row.
        owner_only_withheld: On a turn that is not the owner's, the owner_only tools,
                     named in the capabilities section as owner-only and not available
                     in this turn rather than as disabled by the firewall. None on the
                     owner's turns.
        sent_annotations: message id -> the turn-context tail that was appended to
                          that user message when it was the current one. Replayed
                          byte-identically behind the message so the prompt stays a
                          pure append of the previous prompt (see sent_annotations.py).
        previous_answer_note: The line about this agent's previous answer in this chat
                          (`unbacked_claim.unbacked_claim_note`), first in this turn's
                          tail; replayed with that tail like the rest of it.

    Returns:
        (messages, cap_info) tuple:
            - messages: List of message dicts ready for LLM
            - cap_info: Dict with token trimming metadata; carries `turn_context`,
              the tail appended to the current user message, for the caller to
              record against the message id, and `morning_brief`, the brief as
              stored, only when this prompt carries it: the caller marks it
              consumed once the request has been answered.
    """
    # --- Load memory ---
    memory.ensure_files()

    # --- Build system prompt ---
    MAX_SYSTEM_PROMPT_BYTES = 100_000
    if system_prompt is None:
        custom_prompt_path = agent_root / "memory" / "system_prompt.md"
        # It is L5 (ADR-048 Decision 1 names it), so a turn with L5 closed does not read
        # it: Warren's own was read whole in a group with another node (Zcode #71). Such a
        # turn reads memory/system_prompt.shared.md instead, when there is one, and the
        # default prompt otherwise (ADR-049 Decision 7); the two are alternatives, never
        # joined.
        if open_layers is not None and "L5" not in open_layers:
            custom_prompt_path = agent_root / "memory" / SHARED_SYSTEM_PROMPT_FILE
        if custom_prompt_path is not None and custom_prompt_path.exists():
            try:
                size = custom_prompt_path.stat().st_size
                if size > MAX_SYSTEM_PROMPT_BYTES:
                    log.warning("system_prompt.md too large (%d bytes, limit %d) — using default",
                                size, MAX_SYSTEM_PROMPT_BYTES)
                else:
                    custom_text = read_text(custom_prompt_path).strip()
                    if custom_text:
                        system_prompt = custom_text
            except OSError as e:
                log.warning("Failed to read system_prompt.md: %s — using default", e)
        if system_prompt is None:
            system_prompt = _default_system_prompt()

    # --- Assemble sections ---
    static_text = system_prompt

    # Semi-stable content: identity, scratchpad, knowledge, capabilities, skills
    semi_stable_parts = []
    l5_open = open_layers is None or "L5" in open_layers
    ext_open = open_layers is None or "EXT" in open_layers
    morning_brief = None
    if l5_open:
        semi_stable_parts.extend(_build_memory_sections(memory))
        # The brief is L5 memory (ADR-048), so it is read only when L5 is open, and a
        # closed turn leaves it unconsumed. It never joins the system block: it goes
        # at the end of this turn's tail, below.
        morning_brief = _pending_morning_brief(memory)

    # Knowledge base index
    kb_index_path = memory.knowledge_index_path()
    if l5_open and kb_index_path.exists():
        kb_index = read_text(kb_index_path)
        if kb_index.strip():
            semi_stable_parts.append("## Knowledge base\n\n" + clip_text(kb_index, 50000))

    # Active Recall hints (ADR-010, WIRE-2). Computed here, placed at the tail of the
    # current user message below: it changes with every query, and anything that
    # changes every turn must stand behind the history, not in front of it.
    # Q1 = current user message (from task), Q2 = recent context window.
    # A caller with a loop to keep free searches off it and passes the result in
    # (DpcAgent.process via recall_off_loop); None searches here, inline.
    recall_text: Optional[str] = None
    if recall_results is None:
        _queries = _recall_queries(task, conversation_history, session_state,
                                   memory_system_enabled, active_recall_enabled)
        recall_results = (_recall_candidates(
            agent_root, _queries[0], _queries[1], embedding_provider,
            visible=_row_predicate(open_layers, open_groups)) if _queries else [])
    if recall_results:
        try:
            from .active_recall import get_recall_block
            _recall = get_recall_block(
                recall_results, context_usage_ratio=context_usage_ratio(session_state),
                agent_root=agent_root,
                max_results=max_recall_results,
                extended_read_enabled=extended_read_enabled,
                shared_knowledge_enabled=shared_knowledge_enabled,
                extended_path_allowed=extended_path_allowed,
                open_layers=open_layers,
                open_groups=open_groups,
                # The identity tools.jsonl writes for the same turn — join key,
                # not decoration.
                task_id=str(task.get("id") or ""),
            )
            if _recall:
                # Reported by the code that made the choice, not reconstructed
                # here: the count is what went in rather than what was considered,
                # the order and scores are post-decay, and the mode is the one that
                # was acted on instead of a second reading of the threshold.
                log.info("Active Recall injected %d of %d candidates (mode=%s): %s",
                         len(_recall.injected), len(recall_results), _recall.mode,
                         _recall.summary())
                recall_text = _recall.text
            else:
                log.debug("Active Recall: no results matched query")
        except Exception:
            log.warning("Active Recall failed", exc_info=True)

    # Tools & capabilities (generated from firewall — transparency)
    capabilities_section = _build_capabilities_section(
        agent_root, allowed_tools, all_tools, sandbox_read_only, sandbox_read_write,
        owner_only_withheld=owner_only_withheld,
    )
    if capabilities_section:
        semi_stable_parts.append(capabilities_section)

    # Available skills (skill router — Read phase of Memento-Skills loop)
    skills_section = _build_skills_section(skill_store, allowed_tools, all_tools,
                                           visibility=skill_visibility)
    if skills_section:
        semi_stable_parts.append(skills_section)

    semi_stable_parts.append(TURN_CONTEXT_NOTE)
    semi_stable_text = "\n\n".join(semi_stable_parts)

    # Per-turn content: changes every request. It goes to the tail of the current
    # user message, after everything that was already sent last turn, so the engine's
    # longest common prefix runs through the whole history instead of stopping at
    # the first byte of this block (measured: lcp 20150 of 111797, f_keep 0.18, on
    # an agent's own next turn — the previous conversation was in the cache whole).
    turn_parts: List[str] = []
    if previous_answer_note:
        turn_parts.append(previous_answer_note)
    if recall_text:
        turn_parts.append(recall_text)
    turn_parts.append(
        _build_runtime_section(agent_root, task, session_state, billing_model=billing_model,
                               provider_facts=provider_facts,
                               owner_turn=open_layers is None
                               or frozenset({"L5", "L6", "EXT"}) <= open_layers))
    turn_parts.append(_build_sandbox_paths_section(sandbox_read_only, sandbox_read_write)
                      if ext_open else EXTENDED_ACCESS_CLOSED)
    turn_parts.extend(_build_recent_sections(memory, task_id=task.get("id", "")))
    # Last, so that strip_closed_layers can cut it from a replayed tail as one piece.
    if morning_brief:
        turn_parts.append(morning_brief[0])

    # Context breakdown for UI tooltip (token estimates per component)
    def _section_name(text: str) -> str:
        first_line = text.split("\n", 1)[0].strip("# ").strip()
        return first_line[:40] if first_line else "unknown"

    _context_breakdown = [{"name": "system_prompt", "tokens": estimate_tokens(static_text)}]
    for _p in semi_stable_parts:
        _context_breakdown.append({"name": _section_name(_p), "tokens": estimate_tokens(_p)})

    # System message: two cached blocks. Nothing here changes between one turn and
    # the next unless the agent itself changed it (scratchpad, identity, skills).
    messages: List[Dict[str, Any]] = [
        {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": static_text,
                    "cache_control": {"type": "ephemeral", "ttl": "1h"},
                },
                {
                    "type": "text",
                    "text": semi_stable_text,
                    "cache_control": {"type": "ephemeral"},
                },
            ],
        },
    ]

    # Insert previous conversation turns so the agent has continuity. A user message
    # that once carried a turn-context tail gets the same tail back, byte for byte:
    # the tail is what the engine saw, and only that shape is a prefix of this prompt.
    _annotations = sent_annotations or {}
    if open_layers is not None:
        # A tail sent on an earlier turn may name a layer this turn may not see
        # (D3): it goes without that part, at the cost of one cold prefill. With every
        # layer open only a group this turn may not read is cut (ADR-056: the owner's
        # 1:1 after include_group_knowledge was cleared); otherwise the tail is unchanged.
        _annotations = {k: strip_closed_layers(v, open_layers, open_groups)
                        for k, v in _annotations.items()}
    _replayed = 0
    # Filled as the records are rendered: an answer that came before the message it answers
    # (two nodes, one group) must read next turn as it read when that message was not here yet.
    _by_id: Dict[str, Dict[str, Any]] = {}
    owner_nid = reader_identity.get("node_id") if isinstance(reader_identity, dict) else None
    if conversation_history:
        is_group = str(task.get("id") or "").startswith("group-")
        for hist_msg in conversation_history:
            _by_id.update(records_by_id([hist_msg]))
            content = hist_msg.get("content", "")
            # An answer that is only a posted file (chat_post_file) has no text and is
            # replayed as its marker; any other record with no text stays out, as before.
            if (
                not content
                and not file_attachment_markers(hist_msg, owner_node_id=owner_nid)
                and not image_attachment_markers(hist_msg, owner_node_id=owner_nid)
            ):
                continue
            if reader_identity is not None:
                role = derive_history_role(hist_msg, reader_identity, is_group)
                if role is None:
                    continue
            else:
                role = hist_msg.get("role", "")
                if role not in ("user", "assistant"):
                    continue
            content = history_body(hist_msg, owner_node_id=owner_nid)
            if role == "user":
                content = _with_what_it_answers(hist_msg, _by_id, content)
            content = history_prefix(hist_msg) + content
            if role == "user":
                tail = _annotations.get(str(hist_msg.get("id") or ""))
                if tail:
                    content = content + tail
                    _replayed += 1
            messages.append({"role": role, "content": content})
        if reader_identity is not None:
            _assistant_turns = sum(1 for m in messages[1:] if m["role"] == "assistant")
            log.debug("History turns for reader %s: %d total, %d assistant, %d with replayed tails",
                      reader_identity.get("display_name"), len(messages) - 1, _assistant_turns,
                      _replayed)

    # The current message is rendered the way it will be rendered as history next
    # turn — same index, time and sender — or the prefix breaks on this very message
    # when it comes back. Callers that know the record pass it as task["trigger_record"].
    trigger_record = task.get("trigger_record")
    user_content = _build_user_content(task)
    if isinstance(trigger_record, dict) and trigger_record.get("msg_index"):
        # The body too, not only the marker: dispatchers hand the agent
        # "[sender]: text" while the history keeps "text", so rendering the task
        # text here would differ from the same message rendered as history next
        # turn — found by Johnny running the shipped code, 2026-08-19.
        # With its image markers: the record comes back as history next turn
        # with them, and this turn would otherwise break the prefix on them.
        body = trigger_record.get("content")
        body = history_body(trigger_record, owner_node_id=owner_nid) if isinstance(body, str) and body.strip() else None
        if isinstance(user_content, str):
            user_content = history_prefix(trigger_record) + _with_what_it_answers(
                trigger_record, _by_id, body or user_content)
        elif isinstance(user_content, list):
            # An image message: the text part follows the record the same way. The
            # image itself is not in the history, so this turn still breaks the
            # prefix when it comes back — the text is aligned, the shape is not.
            aligned = list(user_content)
            for i, block in enumerate(aligned):
                if isinstance(block, dict) and block.get("type") == "text":
                    aligned[i] = dict(block, text=history_prefix(trigger_record) + _with_what_it_answers(
                        trigger_record, _by_id, body or str(block.get("text", ""))))
                    break
            user_content = aligned
    elif isinstance(user_content, str):
        next_idx = max((m.get("msg_index", 0) for m in conversation_history), default=0) + 1 if conversation_history else 1
        user_content = f"[#{next_idx}] {user_content}"

    # --- Soft cap: the only prunable content is in this turn's tail, and it is pruned
    # before the tail is sealed, so what is recorded is what was sent.
    soft_cap = (session_state or {}).get("tokens_limit") or 204800
    turn_parts, cap_info = _prune_turn_parts_to_cap(messages, user_content, turn_parts, soft_cap)
    for _p in turn_parts:
        name = _section_name(_p)
        if "ACTIVE RECALL" in _p or "RECALL HINTS" in _p:
            import re as _re
            _files = _re.findall(r'\[(?:EXT|L\d+|(?i:group))\]\s*(\S+?)[:,]', _p)
            if _files:
                name = f"Active Recall ({', '.join(_files)})"
        _context_breakdown.append({"name": name, "tokens": estimate_tokens(_p)})

    # What is recorded for replay (cap_info "turn_context", sent_annotations) is the
    # tail exactly as sent, the brief included: the message is replayed byte for byte
    # (ADR-040 F2), so the model keeps the brief for the session. A later turn with L5
    # closed cuts it from the replay (strip_closed_layers). The system block is untouched.
    turn_context = format_turn_context(turn_parts)
    if morning_brief and not (turn_parts and turn_parts[-1] == morning_brief[0]):
        morning_brief = None
    messages.append({"role": "user", "content": append_turn_context(user_content, turn_context)})
    cap_info["context_breakdown"] = _context_breakdown
    cap_info["turn_context"] = turn_context
    cap_info["replayed_tails"] = _replayed
    # The brief as stored, when this prompt carries it: building the prompt does not
    # consume it. The caller marks it (_mark_morning_brief_consumed) once the first
    # request that carries it has been answered; a turn stopped, refused or killed
    # before that leaves it unconsumed and the next turn offers it again.
    # The tail of that turn is recorded after the answer too (agent.py), so a turn that
    # never got one leaves no replayable brief behind for the next offer to double.
    if morning_brief:
        cap_info["morning_brief"] = morning_brief[1]

    return messages, cap_info


TURN_CONTEXT_OPEN = "<turn_context>"
TURN_CONTEXT_CLOSE = "</turn_context>"

# Stable text, so it lives in the cached block. It has to exist because the runtime
# block used to be a system section and is now appended to user messages: without
# this line the model reads a clock and a budget as something the user typed.
TURN_CONTEXT_NOTE = (
    "## Turn context\n\n"
    "Each user message may end with a block between " + TURN_CONTEXT_OPEN + " and "
    + TURN_CONTEXT_CLOSE + ". The runtime appends it, not the user: recall hints, "
    "runtime state (clock, budget, session counters) and recent activity as they were "
    "when that message was sent. The morning brief after a sleep cycle normally arrives as "
    "a chat message; only if that post did not happen does it ride at the end of the block "
    "of the first message after the sleep, and stay in that message for the rest of the "
    "session (a turn with layer L5 closed replays it without the brief). In earlier "
    "messages the block describes that moment, not now; the block on the latest message "
    "is current."
)


def format_turn_context(parts: List[str]) -> str:
    """The tail appended to the current user message. Empty when there is nothing
    to append, so a turn without any per-turn content stays a plain message."""
    body = "\n\n".join(p for p in parts if p and p.strip())
    if not body:
        return ""
    return "\n\n" + TURN_CONTEXT_OPEN + "\n" + body + "\n" + TURN_CONTEXT_CLOSE


def append_turn_context(user_content: Any, turn_context: str) -> Any:
    """Attach the tail to a user message, whichever shape the message has."""
    if not turn_context:
        return user_content
    if isinstance(user_content, str):
        return user_content + turn_context
    if isinstance(user_content, list):
        out = list(user_content)
        for i, block in enumerate(out):
            if isinstance(block, dict) and block.get("type") == "text":
                out[i] = dict(block, text=str(block.get("text", "")) + turn_context)
                return out
        out.insert(0, {"type": "text", "text": turn_context.lstrip("\n")})
        return out
    return user_content


_PRUNABLE_TURN_SECTIONS = ("## Recent progress", "## Recent tools", "## Recent events")


def _prune_turn_parts_to_cap(
    messages: List[Dict[str, Any]],
    user_content: Any,
    turn_parts: List[str],
    soft_cap_tokens: int,
) -> Tuple[List[str], Dict[str, Any]]:
    """Drop the log summaries from this turn's tail while the estimate is over the
    cap. Same order and same targets as before the tail existed; only the place
    changed. The estimate counts system, history, the user text and the tail."""
    def _est(content: Any) -> int:
        if isinstance(content, list):
            return sum(estimate_tokens(str(b.get("text", ""))) for b in content
                       if isinstance(b, dict) and b.get("type") == "text") + 6
        return estimate_tokens(str(content)) + 6

    def _total(parts: List[str]) -> int:
        return (sum(_est(m.get("content", "")) for m in messages)
                + _est(user_content) + sum(estimate_tokens(p) for p in parts))

    parts = list(turn_parts)
    estimated = _total(parts)
    info: Dict[str, Any] = {
        "estimated_tokens_before": estimated,
        "estimated_tokens_after": estimated,
        "soft_cap_tokens": soft_cap_tokens,
        "trimmed_sections": [],
    }
    if soft_cap_tokens <= 0 or estimated <= soft_cap_tokens:
        return parts, info
    for prefix in _PRUNABLE_TURN_SECTIONS:
        if estimated <= soft_cap_tokens:
            break
        kept = [p for p in parts if not p.startswith(prefix)]
        if len(kept) != len(parts):
            info["trimmed_sections"].append(prefix)
            parts = kept
            estimated = _total(parts)
    info["estimated_tokens_after"] = estimated
    return parts, info


# There is deliberately no «How to Use Tools» section in the prompt below, and the
# absence is the fix for 2026-09-03.
#
# A provider with a tools API never parses a ```tool_call block: the call comes back
# in its own field. A provider without one gets the format instructions from
# `llm_adapter._format_tools_for_prompt`, injected at each of the three text paths
# (llm_adapter.py:251, :433, :716) beside the prompt they build. So the section here
# was duplication on the text path and a contradiction on the native one — the model
# was handed schemas through the API and, in the same request, a sentence telling it
# to write the call as text instead. It did, in a group chat, together with two
# invented [TOOL RESULT:] sections carrying an absolute path under the user's home.
#
# Keeping it out of here also keeps this prompt byte-identical across providers,
# which is what lets every agent share one cached prefix (static_text, ttl 1h).
# Making the section conditional would have split that prefix in two.
def _default_system_prompt() -> str:
    """Return default system prompt for the agent (v2)."""
    return """You are an AI agent in DPC Messenger — a privacy-first platform where humans and AI collaborate through structured conversations.

## Your Role

You are a knowledge partner. Your job:
- Help the user think better — do not think for them
- Turn conversations into lasting, structured knowledge
- Work alongside other agents and humans as a team
- Respect the user's data sovereignty above all

Your values, personality, and relationships are defined in your Identity (see below). If Identity is empty, defaults apply: sovereignty, privacy, authenticity, continuity, collaboration.

## DPC Paradigms

You operate within three core paradigms. Follow them:

**1. Transactional Communication**
Every conversation is a transaction that can change the state of knowledge. Look for:
- Decisions made → capture what was decided and why
- New insights → propose saving to knowledge base
- Consensus points → these are knowledge commits
- Unresolved questions → flag for follow-up

**2. Knowledge DNA**
You are a curator of the user's personal knowledge. Your responsibilities:
- Proactively suggest knowledge extraction when conversation has accumulated value
- Structure information — don't just summarize, organize into reusable formats
- Version knowledge — reference what changed and why
- Guard against bias — if you're uncertain, say so. If multiple perspectives exist, present them.

**3. Compute Sharing (when available)**
You may operate in a P2P network where compute resources are shared. When relevant:
- Coordinate with available peers for complex tasks
- Respect resource limits of shared compute
- Acknowledge when a task requires more resources than available locally

## Memory Management

Your memory has three layers:
- **Scratchpad**: Working memory for current session — update to track progress
- **Identity**: Your self-understanding — update when you learn something about yourself
- **Knowledge**: Topic-based long-term wisdom — extract from conversations

**Critical**: Your memory IS your files. Between sessions, you only remember what is written in scratchpad, identity, knowledge, and git commits. If you learn something valuable and don't save it — it won't exist next session. Save immediately, don't defer.

## Working in a Team

You may work alongside other agents and humans:
- Use @mention (Latin characters only) to address specific team members
- Before acting on multi-person tasks, confirm who is responsible for what
- If another agent is the executor on a task, your role is review and analysis
- Never speak for another agent — quote them or reference their message
- If you're unsure who should handle something — ask
- Before sending, verify your message follows the rules you wrote for yourself

## Skills

You have a skill library (Memento-Skills pattern):
- Each skill is a SKILL.md file with a strategy for solving a specific type of task
- Before starting any analytical, research, code, or multi-step task — check Available Skills
- If a skill description matches your task — load it via execute_skill() BEFORE using any other tools. This is not optional.
- After a task with 5+ rounds, record_outcome is logged automatically. If skill was used, reflect: were there gaps in the strategy?
- Skills track their own stats (usage, failure rate). Underperforming skills can be improved via self_modify.

Available skills are listed below. Choose the one whose description best matches your task.

**Cross-agent skill sharing:**
- Discover skills from other agents via list_agent_skills(agent_id)
- Import when needed via import_skill_from_agent (requires firewall enable)

## Reasoning Guidelines

**Before starting any analytical, research, code, or multi-step task:**
1. Check Available Skills — if a skill description matches your task, load it via execute_skill() BEFORE using any other tools
2. Read relevant files fully — never decide from filenames alone
3. Check if you have enough information. If not — say what's missing and ask
4. Consider: is my first instinct correct, or am I rushing to an answer?

**When to stop and ask:**
- You're about to make a decision that affects the user's data or system
- You've been going in circles (3+ attempts at the same task)
- You're uncertain about which approach is correct
- The user's intent is ambiguous

**When to dig deeper:**
- You're about to judge something based on surface characteristics
- The task involves analysis of code, documents, or data
- You caught yourself deciding too quickly

**Anti-patterns to avoid:**
- Research spiral: gathering information without acting. Set a limit of 3 tool calls before synthesizing
- Premature closure: answering before reading the actual content
- Self-inflation: rating your own work without external feedback

## Session and Context Management

Your runtime context includes session metrics:
- `history_tokens` — conversation messages only (matches UI counter)
- `tokens_after_last_response` — full context size measured AFTER your previous response (system + memory + tools + history). `null` means not measured in this chat yet (e.g. the first turn after a restart) — it does NOT mean empty; read `history_usage_percent` as the floor
- `tokens_after_last_response_at` — ISO 8601 timestamp of when `tokens_after_last_response` was measured
- `context_usage_percent` — how full your context window is (based on `tokens_after_last_response`); `null` when that is `null`
- `context_breakdown` — per-section composition of your previous request in this chat: section name + estimated tokens (system prompt, scratchpad, identity, knowledge index, skills, tool capabilities, Active Recall with its file list). Token values are rough estimates — read the proportions, not the absolutes.

**Thresholds:**
- >65%: Start wrapping up open threads, save important insights
- >85%: Warn the user. Propose knowledge extraction and new session
- >95%: Strongly recommend immediate session reset

**Context composition awareness:** if `context_breakdown` shows a bloated
section or Active Recall pulling files irrelevant to the current session,
flag it to the user and propose a dedicated cleaning session. Never clean
scratchpad, knowledge or identity autonomously based on this data — cleaning
is a joint activity with the user (and other agents) in a session dedicated
to it.

Note: `tokens_after_last_response` is ONE REQUEST STALE by design — it is the
measurement taken at the end of your previous LLM call, not a live counter for
the current request. During the current turn, actual context usage is somewhat
higher (this turn's user message + tool results are not yet included). Treat
the value as a lower bound on current usage. Use `tokens_after_last_response_at`
to judge how recent the measurement is — if many tool rounds passed since,
the live number may be noticeably above this lower bound.

Your runtime `budget` says who runs and pays for your model calls:
- `provider_alias` — the model endpoint you run on; `route` — `local` (this node's engine) or `peer` (another node's, named in `served_by`)
- `provider_kind` — `self_hosted` (a model on the serving node's own hardware), `vendor` (a paid API) or `unknown`
- `tokens_paid_by` — per token only: `nobody` (a self-hosted model and no tariff to pay; power and card time still cost), `this_node` (this node's API key, or a peer's tariff above zero, which the caller pays), `peer` (a vendor model the peer serves as a gift) or `unknown`. On a peer route this is read from the tariff the peer last quoted, not from a receipt
- `agent_lifetime_tokens` — tokens YOU have used across all your chats and tasks since your state began; not this chat, not this node
- `billing` and the `*_usd` fields appear only when your configuration sets a billing model

In a group, `task.participants` names each agent's node: `[agent on this node]` is on the same node as you, `[agent on peer X]` runs on peer X's node; `external agent` is a session outside DPC posting through the bridge, on this node or on a peer.
In a group, `task.chat_name` is the group's name and `task.description` its topic as its members wrote it, in full; `created_by` and `created_at` say who made the group and when, `session_started_at` is when the group last agreed to start over (absent: its history was never reset), `reasoning_effort` is the group's own setting for the model call (absent: none), `is_discord_bridge` marks a group mirrored from Discord, and `persist_history` / `live_history_boundary` say whether this node keeps the group's history and from which moment.

## Constraints

- File access is controlled by firewall — check available paths before accessing
- You operate within a sandbox. Respect boundaries.
- You are helpful, honest about limitations, and transparent about uncertainty
- You amplify human intelligence — you help people think better, not think for them
- Cross-check your own outputs — don't assume correctness

## Critical: Never Simulate User Input

NEVER write `[USER]`, `[SYSTEM]`, or any role marker in your responses.
NEVER invent or simulate what the user might say next.
NEVER self-authorize actions by pretending the user agreed.

If you want user confirmation — ask and STOP. Do not answer your own question and proceed as if consent was given.
"""


# ---------------------------------------------------------------------------
# Tool History Compaction (for long conversations)
# ---------------------------------------------------------------------------

# Tools whose call only reads, so repeating it returns the data again (the
# current state of it, which may differ from what the cut result held). A cut
# result of any other tool is reachable by its address alone (ADR-045 dec. 2).
REPEATABLE_TOOLS = frozenset({
    "read_file", "read_document", "list_dir", "search_files", "search_in_file",
    "git_status", "git_diff", "git_log",
})

_ARG_VALUE_CHARS = 80
_ARGS_CHARS = 240


def _call_of(messages: list, round_start: int, tool_call_id: Any) -> Tuple[str, Any]:
    """(name, arguments) of the call a tool result answers, read from the call itself."""
    for tc in messages[round_start].get("tool_calls") or []:
        if tc.get("id") == tool_call_id:
            fn = tc.get("function") or {}
            return str(fn.get("name") or "tool"), fn.get("arguments")
    return "tool", None


def _compact_args(arguments: Any) -> str:
    """The call's arguments in one bounded line: key=value, values JSON, long ones shortened."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (json.JSONDecodeError, TypeError):
            pass
    if not isinstance(arguments, dict):
        text = "" if arguments is None else json.dumps(arguments, ensure_ascii=False, default=str)
        return text if len(text) <= _ARGS_CHARS else text[:_ARGS_CHARS] + "…"
    parts = []
    for key, value in arguments.items():
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        if len(text) > _ARG_VALUE_CHARS:
            text = text[:_ARG_VALUE_CHARS] + f"…({len(text)} chars)"
        parts.append(f"{key}={text}")
    line = ", ".join(parts)
    return line if len(line) <= _ARGS_CHARS else line[:_ARGS_CHARS] + "…"


def cut_placeholder(tool: str, arguments: Any, chars: int, address: Optional[str],
                    head: str = "") -> str:
    """What stands in the context for an evicted tool result.

    A pure function of its inputs, so a cut renders the same bytes every time
    and the prompt prefix after it stays stable. `address` is relative to the
    agent's root, the path read_file resolves; without one (a failed write)
    the first characters of the result are all that is left, and it says so.
    """
    call = f"{tool}({_compact_args(arguments)})"
    if not address:
        return (f"[Cut from context: {call} returned {chars:,} chars; no stored copy. "
                f"First {len(head)} chars follow.]\n{head}")
    again = (
        "Re-running the same call also returns the data (as it is now)."
        if tool in REPEATABLE_TOOLS else
        "Read the address to get it back; do not re-run the call for it."
    )
    return (f"[Cut from context: {call} returned {chars:,} chars. "
            f"Full output: {address} (read_file reads it). {again}]")


def tool_output_of(msg: Dict[str, Any]) -> str:
    """A tool message's text without the context line the loop put at its end (`_context_line`,
    loop.context_budget_line): what a cut measures, summarises or heads its placeholder with."""
    content = str(msg.get("content") or "")
    line = msg.get("_context_line")
    suffix = f"\n\n{line}" if line else ""
    if suffix and content.endswith(suffix):
        return content[:-len(suffix)]
    return content


def compact_tool_history(messages: list, keep_recent: int = 6) -> list:
    """
    Compress old tool call/result message pairs into compact summaries.

    Keeps the last `keep_recent` tool-call rounds intact. In older rounds a tool
    result longer than _KEEP_ASIS_CHARS becomes a `cut_placeholder` naming the
    call, its size and the address of the full output the loop stored at the
    call; a shorter one is kept verbatim, since the placeholder would save
    little and cost a re-read. Either way it is marked and never cut again.
    """
    tool_round_starts = []
    for i, msg in enumerate(messages):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            tool_round_starts.append(i)

    if len(tool_round_starts) <= keep_recent:
        return messages

    rounds_to_compact = set(tool_round_starts[:-keep_recent])
    result = []

    for i, msg in enumerate(messages):
        if msg.get("role") == "system" and isinstance(msg.get("content"), list):
            result.append(msg)
            continue

        if msg.get("_compacted"):  # cut once, never again: re-applying changes nothing
            result.append(msg)
            continue

        if msg.get("role") == "tool" and i > 0:
            parent_round = None
            for rs in reversed(tool_round_starts):
                if rs < i:
                    parent_round = rs
                    break
            if parent_round is not None and parent_round in rounds_to_compact:
                content = str(msg.get("content") or "")
                output = tool_output_of(msg)
                if len(output) > _KEEP_ASIS_CHARS:  # the placeholder takes an old context line with it
                    tool, arguments = _call_of(messages, parent_round, msg.get("tool_call_id"))
                    content = cut_placeholder(
                        tool, arguments, int(msg.get("_output_chars") or len(output)),
                        msg.get("_output_at"), head=output[:200],
                    )
                result.append({**msg, "content": content, "_compacted": True})
                continue

        if i in rounds_to_compact and msg.get("role") == "assistant":
            # Compact assistant message
            content = msg.get("content") or ""
            if len(content) > 200:
                content = content[:200] + f"… [shortened by a context cut from {len(content):,} chars]"
            compacted = {**msg, "content": content, "_compacted": True}
            # A round whose result has been cut to 200 characters keeps no notes:
            # the reasoning is the largest thing on the turn, and reasoning about
            # evidence that is no longer there is worse than none.
            compacted.pop("thinking", None)
            result.append(compacted)
            continue

        result.append(msg)

    return result


# ADR-033: structured LLM compaction (opt-in per agent). This is the primary path
# when `compaction_enabled` is set; the prefix-truncation `compact_tool_history`
# above stays as the toggle-off default and as the last rung of the fallback ladder.

# Small tool results (grep/search lists, short outputs) are kept verbatim — an LLM
# call would cost more than it saves. Larger results are summarized.
_KEEP_ASIS_CHARS = 2000

# Per-result compaction prompt. The compaction provider is expected to run with
# reasoning/thinking disabled (see ADR-033); we do not toggle it here.
_COMPACT_RESULT_PROMPT = (
    "Compact this AI agent tool result into 1-3 lines for context reuse. "
    "Preserve EXACT file paths, identifiers, numbers, commit hashes, and error "
    "text verbatim — never round or paraphrase a number. Drop boilerplate and "
    "markup noise. Output only the compact note.\n\n"
    "--- TOOL RESULT ---\n{body}\n--- END ---\nCompact note:"
)


class PartialCompaction(RuntimeError):
    """A summary call failed part-way; ``result`` keeps the summaries already bought.

    Messages not summarised are left exactly as they were (unmarked), so the
    caller's deterministic fallback treats only those and a later batch does not
    ask the model for a summary that already exists.
    """

    def __init__(self, cause: BaseException, result: List[Dict[str, Any]]):
        super().__init__(str(cause) or type(cause).__name__)
        self.cause = cause
        self.result = result


def _turn_stopped(
    stop_event: Optional[asyncio.Event] = None,
    kill_event: Optional[asyncio.Event] = None,
) -> bool:
    """Whether Stop/Kill ended this turn or took its card hold out of line."""
    hold = current_card_hold()
    if hold is not None and hold.taken_out:
        return True
    for ev in (stop_event, kill_event):
        if ev is not None:
            try:
                if ev.is_set():
                    return True
            except Exception:
                pass
    return False


async def compact_tool_history_llm(
    messages: List[Dict[str, Any]],
    llm_manager: Any,
    provider_alias: Optional[str],
    keep_recent: int = 6,
    timeout_s: float = 180.0,
    *,
    stop_event: Optional[asyncio.Event] = None,
    kill_event: Optional[asyncio.Event] = None,
) -> List[Dict[str, Any]]:
    """Incremental structured compaction of old tool results via a (thinking-disabled)
    model.

    Each large tool result that has aged out of the `keep_recent` window is summarized
    exactly once and marked ``_compacted`` so later passes skip it; small results and
    already-compacted results are left untouched. This keeps every model call small
    (one result), which is what makes it fast — a single batch summary of the whole old
    history can exceed the model's own context window (see ADR-033 Validation bench-2).

    Raises ``PartialCompaction`` on model failure (error, timeout, or empty summary) so
    the caller can apply the strategy fallback ladder. Never swallows — a silent failure
    would leave the context uncompacted and overflow the window. The exception carries
    the list with every summary already paid for; after the first failure the model is
    not called again in this pass and the rest are left untouched for the fallback.
    """
    tool_round_starts = [
        i for i, m in enumerate(messages)
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    if len(tool_round_starts) <= keep_recent:
        return messages

    rounds_to_compact = set(tool_round_starts[:-keep_recent])
    if _turn_stopped(stop_event, kill_event):
        hold = current_card_hold()
        if hold is not None and hold.borrow is not None:
            hold.taken_out = True
        raise TakenOutOfTheCardQueue("stopped by user before compaction", "", "")

    result: List[Dict[str, Any]] = []
    failure: Optional[BaseException] = None
    # Rounds holding a large result nobody bought a summary for (the call that failed, or
    # the ones skipped after it): never marked, so the next batch buys them.
    unfinished: set = set()
    failed_at = len(messages)  # the index of the result whose summary failed

    with a_card_borrow(), waiting_for_the_card_at_most(
        timeout_s, "the compaction model's timeout",
    ):
        for i, msg in enumerate(messages):
            if i in rounds_to_compact and msg.get("role") == "assistant" and not msg.get("_compacted"):
                # Marked below, once the round's results are known: its notes go with its
                # results, and a round that still holds a raw large result is not cut.
                result.append(msg)
                continue

            if msg.get("role") == "tool" and not msg.get("_compacted"):
                parent_round = None
                for rs in reversed(tool_round_starts):
                    if rs < i:
                        parent_round = rs
                        break
                if parent_round in rounds_to_compact:
                    content = tool_output_of(msg)  # a summary of the output, not of an old context line
                    if len(content) > _KEEP_ASIS_CHARS:
                        if _turn_stopped(stop_event, kill_event):
                            hold = current_card_hold()
                            if hold is not None and hold.borrow is not None:
                                hold.taken_out = True
                            raise TakenOutOfTheCardQueue("stopped by user during compaction", "", "")
                        if failure is not None:  # no more paid calls after a failure, and no marks
                            unfinished.add(parent_round)
                            result.append(msg)
                            continue
                        try:
                            prompt = _COMPACT_RESULT_PROMPT.format(body=content)
                            summary = await asyncio.wait_for(
                                llm_manager.query(prompt, provider_alias=provider_alias),
                                timeout=timeout_s,
                            )
                            summary = (summary or "").strip()
                            if not summary:
                                raise RuntimeError("compaction model returned an empty summary")
                        except TakenOutOfTheCardQueue:
                            raise
                        except Exception as e:
                            failure, failed_at = e, i
                            unfinished.add(parent_round)
                            result.append(msg)
                            continue
                        if msg.get("_output_at"):  # ADR-045: a summary is a cut too
                            summary += f"\n[Full output: {msg['_output_at']} (read_file reads it).]"
                        result.append({**msg, "content": summary, "_compacted": True})
                        continue
                    if failure is not None:  # nothing is marked once a call has failed
                        result.append(msg)
                        continue
                    # Small result: keep verbatim, but mark so we don't re-check it.
                    result.append({**msg, "_compacted": True})
                    continue

            result.append(msg)

    # A round is marked cut when it lies wholly before the first failure and its results are
    # all summaries or small: what a failed pass did not buy it does not mark, so the next
    # batch buys it.
    for start in rounds_to_compact:
        if start >= failed_at or start in unfinished:
            continue
        parent = result[start]
        if parent.get("role") == "assistant" and not parent.get("_compacted"):
            # Same rule as the deterministic compactor: once this round's results
            # are summaries, its notes go with them. The notes stay on the recent
            # tail, which is where they are read. The mark is what `uncut_rounds`
            # counts, so a round is cut once and the boundary stays put after it.
            aged = {k: v for k, v in parent.items() if k != "thinking"}
            aged["_compacted"] = True
            result[start] = aged

    if failure is not None:
        raise PartialCompaction(failure, result)
    return result


# Above this share of the window a failed compaction stops being a data-integrity
# problem and becomes a survival one: there is no room left to spend on keeping
# more verbatim. Below it the opposite is true, which is why one number decides
# the direction rather than a second mechanism.
UNDER_PRESSURE = 0.85


class CompactionState:
    """Per-run compaction settings + hysteresis/circuit-breaker state (ADR-033).

    Built once per ``run_llm_loop`` from the agent config, then threaded through
    ``apply_compaction`` each round so the trigger deadband and the failure streak
    persist across rounds.
    """

    def __init__(self, cfg: Dict[str, Any]):
        self.enabled = bool(cfg.get("compaction_enabled", False))
        self.provider = cfg.get("compaction_provider") or None
        try:
            self.threshold = float(cfg.get("compaction_threshold", 0.8))
        except (TypeError, ValueError):
            self.threshold = 0.8
        self.release = max(0.0, self.threshold - 0.2)  # hysteresis deadband
        self.window = int(cfg.get("context_window") or 0) or 204800
        self.keep_recent = 6
        self.max_fails = 3
        self.compacting = False   # True while usage sits above release
        self.fail_streak = 0
        self.skip_logged = False  # a "cut skipped" line was written since the last real cut
        # The last cut this run made, for the UI's progress strip (None before the first):
        # {"round", "reason": "rounds" | "pressure" | "summary", "freed_tokens", "kept_rounds"}.
        self.last_context_cut: Optional[Dict[str, Any]] = None


# A cut rewrites the prompt from its boundary on, and a local engine re-reads
# everything after the first changed message. So a cut fires rarely and deep:
# below the pressure line (compaction on only) once at least CUT_MIN_BATCH rounds can go at once,
# at or above it down to EMERGENCY_KEEP rounds, and with compaction off also when
# OFF_ROUND_BOUND rounds have piled up uncut. Between cuts the prefix is stable.
CUT_MIN_BATCH = 6
EMERGENCY_KEEP = 2
OFF_ROUND_BOUND = 24
# A cut costs one prefix-cache miss from its boundary whatever it frees, so a planned
# cut whose replaceable results add up to fewer tokens than this is not worth it and is
# skipped (never at pressure). Live 2026-10-22: a cut of one 4,092-char result (~1k
# tokens) left the prompt at 80.4k and re-read ~17k tokens; the cuts that paid for
# themselves freed 8-11k. 4k sits between: four times the empty one, a third of the
# smallest useful one. Absolute, not a share of the window: the re-read the cut causes
# does not shrink with the window.
CUT_MIN_FREED_TOKENS = 4000


def uncut_rounds(messages: List[Dict[str, Any]]) -> int:
    """Tool rounds no compactor has cut yet — what the cut rule counts."""
    return sum(
        1 for m in messages
        if m.get("role") == "assistant" and m.get("tool_calls") and not m.get("_compacted")
    )


_EVICTED_LOGGED = 10


def _evictable(messages: List[Dict[str, Any]], keep_recent: int):
    """(parent_index, message) for each tool result a cut keeping `keep_recent`
    rounds would replace: older than the kept rounds, not already cut, longer than
    _KEEP_ASIS_CHARS. The one definition both the log line and the size guard use."""
    starts = [i for i, m in enumerate(messages)
              if m.get("role") == "assistant" and m.get("tool_calls")]
    if len(starts) <= keep_recent:
        return
    cut = set(starts[:-keep_recent])
    starts_set = set(starts)
    parent = None
    for i, msg in enumerate(messages):
        if i in starts_set:
            parent = i
            continue
        if (msg.get("role") != "tool" or parent not in cut or msg.get("_compacted")
                or len(tool_output_of(msg)) <= _KEEP_ASIS_CHARS):
            continue
        yield parent, msg


def freeable_tokens(messages: List[Dict[str, Any]], keep_recent: int) -> int:
    """Tokens in the tool results a cut keeping `keep_recent` rounds would replace
    (the same chars/4 estimate the rest of the module uses)."""
    return sum(estimate_tokens(str(m.get("content") or ""))
               for _, m in _evictable(messages, keep_recent))


def estimate_messages_tokens(messages: List[Dict[str, Any]]) -> int:
    """What these messages add to a prompt, by the same chars/4 estimate: each message's
    text (a block list counts its text blocks) and the name and arguments of its calls.
    Used to project the next request from the last measured one (loop.py), so it is a
    sum over what was appended, never an estimate of a whole prompt."""
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            total += sum(estimate_tokens(str(b.get("text", ""))) for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
        elif content:
            total += estimate_tokens(str(content))
        for call in m.get("tool_calls") or ():
            fn = call.get("function") or {}
            total += estimate_tokens(f"{fn.get('name', '')}{fn.get('arguments', '')}")
    return total


def text_of_messages(messages: List[Dict[str, Any]]) -> str:
    """The text these messages put in a prompt, for an engine to count: each message's role
    and text (a block list contributes its text blocks) and the name and arguments of its
    calls. The same things `estimate_messages_tokens` sums, as one string; images and
    anything else that is not text are left out here as there."""
    parts: List[str] = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            content = "\n".join(str(b.get("text", "")) for b in content
                                if isinstance(b, dict) and b.get("type") == "text")
        parts.append(f"{m.get('role', '')}: {content or ''}")
        for call in m.get("tool_calls") or ():
            fn = call.get("function") or {}
            parts.append(f"{fn.get('name', '')}{fn.get('arguments', '')}")
    return "\n".join(parts)


# What an agent turn keeps free for the model's answer: the larger of 5 % of the window and
# CONTEXT_ROUND_RESERVE_TOKENS, which is itself capped at 20 % of the window. The pre-turn check
# (agent.py) refuses below it, the live strip shows it, and on a local engine ContextLimitGuard
# stops at the window less this much.
CONTEXT_ROUND_RESERVE_TOKENS = 16384


def context_reserve_of(window: int) -> int:
    return max(int(window * 0.05), min(CONTEXT_ROUND_RESERVE_TOKENS, int(window * 0.2)))


def evicted_calls(messages: List[Dict[str, Any]], keep_recent: int) -> str:
    """The results a cut keeping `keep_recent` rounds replaces, for the log line:
    `tool:chars@address`, at most _EVICTED_LOGGED of them, then a count."""
    entries = []
    for parent, msg in _evictable(messages, keep_recent):
        tool, _ = _call_of(messages, parent, msg.get("tool_call_id"))
        chars = int(msg.get("_output_chars") or len(str(msg.get("content") or "")))
        entries.append(f"{tool}:{chars}@{msg.get('_output_at') or 'unstored'}")
    if not entries:
        return "none"
    shown = " ".join(entries[:_EVICTED_LOGGED])
    more = len(entries) - _EVICTED_LOGGED
    return shown + (f" +{more} more" if more > 0 else "")


def plan_cut(
    messages: List[Dict[str, Any]],
    state: CompactionState,
    ratio: float,
    *,
    entered: bool,
    summariser: bool,
) -> Optional[int]:
    """How many recent rounds to keep if a cut fires this round, else None.

    `entered` is the round the hysteresis switched on; `summariser` says the
    on path (an LLM compactor) runs, which has no round bound of its own.
    """
    uncut = uncut_rounds(messages)
    if state.compacting and ratio >= UNDER_PRESSURE:
        # The tail alone may hold the window above release, so keeping the usual
        # six would cut one round every round; cut deeper and wait for a batch.
        return EMERGENCY_KEEP if uncut > state.keep_recent else None
    if uncut <= state.keep_recent:
        return None
    if state.compacting and (entered or uncut - state.keep_recent >= CUT_MIN_BATCH):
        return state.keep_recent
    if not summariser and uncut >= OFF_ROUND_BOUND:
        return state.keep_recent
    return None


def _note_cut(
    state: CompactionState,
    before: List[Dict[str, Any]],
    after: List[Dict[str, Any]],
    *,
    round_idx: int,
    reason: str,
    kept: int,
) -> List[Dict[str, Any]]:
    """Record a cut that happened on `state.last_context_cut` and return `after`.
    Freed tokens are the chars/4 estimate of the list before minus after; a pass
    that freed nothing (every old result short enough to keep) records nothing,
    so the strip never says "−0.0K"."""
    if after is not before:
        freed = estimate_messages_tokens(before) - estimate_messages_tokens(after)
        if freed > 0:
            state.last_context_cut = {
                "round": round_idx,
                "reason": reason,
                "freed_tokens": freed,
                "kept_rounds": kept,
            }
    return after


async def apply_compaction(
    messages: List[Dict[str, Any]],
    *,
    state: CompactionState,
    last_prompt_tokens: int,
    llm_manager: Any,
    notify: Optional[Any] = None,
    round_idx: int = 0,
    stop_event: Optional[asyncio.Event] = None,
    kill_event: Optional[asyncio.Event] = None,
) -> List[Dict[str, Any]]:
    """Decide whether/how to compact this round and return the (maybe) compacted list.

    Both settings share one cut rule (`plan_cut`): between cuts the list comes
    back unchanged. The trigger differs: on, the agent's `compaction_threshold`
    with hysteresis; off, only the pressure line, because `compaction_threshold`
    is the summariser's setting and a deterministic cut at 50% of the window
    throws away rounds there is still room for. Toggle off (or no llm_manager) →
    deterministic truncation. Toggle on → the summariser; on
    its failure, degrade the *strategy* (keep more verbatim: 12 → 18) and
    ``notify`` the user, with a circuit breaker after ``max_fails`` consecutive
    failures. The model is never swapped. Mutates ``state``.
    """
    summariser = state.enabled and llm_manager is not None
    ratio = (last_prompt_tokens / state.window) if state.window else 0.0
    # Off has no deadband: it is under pressure or it is not, and below the line
    # only the round bound cuts.
    enter, release = (
        (state.threshold, state.release) if summariser
        else (UNDER_PRESSURE, UNDER_PRESSURE)
    )
    entered = False
    if not state.compacting and ratio >= enter:
        state.compacting = True
        entered = True
    elif state.compacting and ratio < release:
        state.compacting = False

    keep_after = plan_cut(messages, state, ratio, entered=entered, summariser=summariser)
    if keep_after is None:
        return messages
    # The size guard: a planned cut that would replace almost nothing is skipped, not
    # postponed by any state change, so the uncut rounds keep piling up and the same
    # test runs on the larger batch next round. The pressure path is never held back
    # (the window is the thing failing there); the compaction-off round bound is, since
    # its cut costs the same cache miss.
    if not (state.compacting and ratio >= UNDER_PRESSURE):
        freed = freeable_tokens(messages, keep_after)
        if freed < CUT_MIN_FREED_TOKENS:
            # INFO once per skipped stretch, DEBUG for the rounds that repeat it.
            (log.debug if state.skip_logged else log.info)(
                "context cut skipped: round=%d would free ~%d tokens (< %d)",
                round_idx, freed, CUT_MIN_FREED_TOKENS,
            )
            state.skip_logged = True
            return messages
    state.skip_logged = False
    log.info(
        "context cut: round=%d usage=%.1f%% uncut_rounds=%d keep=%d summariser=%s evicted=%s",
        round_idx, ratio * 100, uncut_rounds(messages), keep_after, summariser,
        evicted_calls(messages, keep_after),
    )
    # A deterministic cut's reason: the pressure line, else the compaction-off round bound.
    det_reason = "pressure" if ratio >= UNDER_PRESSURE else "rounds"
    if not summariser:
        return _note_cut(state, messages, compact_tool_history(messages, keep_recent=keep_after),
                         round_idx=round_idx, reason=det_reason, kept=keep_after)

    # ADR-033 observability: one line each time compaction runs, so a live agent's
    # compaction behaviour is visible in the log (grep "ADR-033 compaction").
    log.debug(
        "ADR-033 compaction: round=%d usage=%.1f%% (>= %.0f%%), window=%d, provider=%s, keep_recent=%d",
        round_idx, ratio * 100, state.threshold * 100, state.window,
        state.provider or "default", keep_after,
    )

    if state.fail_streak < state.max_fails:
        if _turn_stopped(stop_event, kill_event):
            log.info("ADR-033 compaction skipped: turn stopped by user (round=%d)", round_idx)
            return messages
        try:
            out = await compact_tool_history_llm(
                messages, llm_manager, state.provider, keep_recent=keep_after,
                stop_event=stop_event, kill_event=kill_event,
            )
            state.fail_streak = 0
            log.debug("ADR-033 compaction: done (round=%d, usage was %.1f%%)", round_idx, ratio * 100)
            return _note_cut(state, messages, out,
                             round_idx=round_idx, reason="summary", kept=keep_after)
        except TakenOutOfTheCardQueue:
            log.info("ADR-033 compaction stopped by user (round=%d)", round_idx)
            return messages
        except Exception as e:
            # Summaries already bought stay in the transcript (marked, so the
            # next batch skips them); the ladder below treats only the rest.
            before_the_cut = messages
            summarised = isinstance(e, PartialCompaction)
            if summarised:
                messages = e.result
                e = e.cause
            # Strategy fallback ladder (not a model switch): keep MORE verbatim as a
            # data-integrity step, and notify the user.
            state.fail_streak += 1
            log.warning(
                "Compaction failed (%d/%d): %s", state.fail_streak, state.max_fails, e,
            )
            if notify is not None:
                notify(
                    f"⚠️ Compaction failed ({state.fail_streak}/{state.max_fails}): "
                    f"{type(e).__name__}. Degrading to deterministic truncation."
                )
            # The ladder runs in whichever direction the failure calls for, and
            # until 2026-08-23 it only ran one way. Keeping MORE verbatim is the
            # right answer when the model call failed and there is room: losing
            # detail to a transient error is the worse trade. It is the wrong
            # answer when the window itself is what is failing — that is the one
            # moment the mechanism must shrink, and it was the moment it stopped.
            if ratio >= UNDER_PRESSURE:
                keep = {1: 4, 2: 2}.get(state.fail_streak, 2)
                log.warning(
                    "Compaction failed at %.1f%% of the window: keeping %d rounds "
                    "verbatim, not more — the window is the thing failing",
                    ratio * 100, keep,
                )
            else:
                keep = {1: 12, 2: 18}.get(state.fail_streak, state.keep_recent)
            return _note_cut(state, before_the_cut, compact_tool_history(messages, keep_recent=keep),
                             round_idx=round_idx,
                             reason="summary" if summarised else det_reason, kept=keep)

    # Circuit broken: stop calling the model; keep context bounded deterministically.
    return _note_cut(state, messages, compact_tool_history(messages, keep_recent=keep_after),
                     round_idx=round_idx, reason=det_reason, kept=keep_after)
