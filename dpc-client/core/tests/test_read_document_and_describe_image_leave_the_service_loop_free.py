"""read_document and describe_image never hold the event loop they run on.

Today the registry runs a coroutine handler on a throwaway loop of its own, so a
tool that hashed, opened, rendered or base64-encoded on its loop stalled nothing
but itself. The decided fix (ASYNC-TOOL-HANDLERS-RUN-ON-A-THROWAWAY-EVENT-LOOP-
SO-ANY-CLIENT-THEY-TOUCH-IS-BOUND-TO-A-DEAD-ONE, option (a), Mike's call
2026-12-12) moves those handlers onto the service loop, which every chat,
P2P session and UI message shares. Its first condition is that these two tools
do their blocking work in threads first; these guards hold that.

The guard is asyncio's own: a loop in debug mode logs "Executing ... took N
seconds" for any step longer than `slow_callback_duration`. 50 ms is the slack
CLAUDE.md asks of a timing test, and the inputs are sized so that the old code
spent several times that in one step.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.tools import document as D
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.dpc_agent.tools.vision import describe_image

pytest.importorskip("pypdfium2")

SLOW_STEP_S = 0.05


def _pdf(pages: int, lines: int, width: int = 595, height: int = 842) -> bytes:
    """A PDF of `pages` pages, each carrying `lines` lines of Helvetica text."""
    objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    kids = []
    next_id = 4
    for p in range(pages):
        page_id, content_id = next_id, next_id + 1
        next_id += 2
        kids.append(page_id)
        shown = " ".join(
            f"(Line {j} of page {p + 1}: the quick brown fox jumps over the lazy dog 0123456789) Tj T*"
            for j in range(lines)
        )
        stream = f"BT /F1 8 Tf 10 TL 20 {height - 20} Td {shown} ET".encode("ascii")
        objs[content_id] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        objs[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
        ).encode("ascii")
    objs[2] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {pages} >>"
    ).encode("ascii")
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for number in sorted(objs):
        offsets[number] = len(out)
        out += b"%d 0 obj\n" % number + objs[number] + b"\nendobj\n"
    xref = len(out)
    size = max(objs) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    out += b"".join(b"%010d 00000 n \n" % offsets[n] for n in range(1, size))
    out += b"trailer << /Root 1 0 R /Size %d >>\nstartxref\n%d\n" % (size, xref)
    out += b"%%EOF\n"
    return bytes(out)


def _run_watched(make_coro, caplog):
    """Run the tool on a debug loop; return its answer and the slow steps asyncio logged."""
    caplog.set_level(logging.WARNING, logger="asyncio")
    loop = asyncio.new_event_loop()
    try:
        loop.set_debug(True)
        loop.slow_callback_duration = SLOW_STEP_S

        async def main():
            # The step that starts a task is not the one being judged.
            await asyncio.sleep(0)
            return await make_coro()

        out = loop.run_until_complete(main())
        loop.run_until_complete(loop.shutdown_default_executor())
    finally:
        loop.close()
    slow = [
        r.getMessage() for r in caplog.records
        if r.name == "asyncio" and "Executing" in r.getMessage() and "took" in r.getMessage()
    ]
    return out, slow


class _Vision:
    """The local model, faked: it yields to the loop once, as a real call would."""

    def __init__(self, answer="a transcription"):
        self.answer, self.calls = answer, 0

    async def query(self, prompt=None, provider_alias=None, images=None, return_metadata=False, **kw):
        self.calls += 1
        await asyncio.sleep(0)
        if return_metadata:
            return {"response": self.answer, "model": provider_alias or "test-vl"}
        return self.answer


@pytest.fixture
def doc_ctx(monkeypatch, tmp_path):
    monkeypatch.setattr(D, "_resolve_file_path", lambda ctx, p, require_write=False: Path(p))
    return SimpleNamespace(agent_root=tmp_path / "agent")


# ------------------------------------------------------------- read_document

def test_reading_twenty_full_pages_holds_the_loop_for_no_step_over_50_ms(doc_ctx, tmp_path, caplog):
    """The old code hashed, opened and read every requested page in one step."""
    source = tmp_path / "long.pdf"
    source.write_bytes(_pdf(pages=20, lines=120))

    out, slow = _run_watched(
        lambda: D.read_document(doc_ctx, str(source), "1-20", mode="text"), caplog
    )
    answer = json.loads(out)
    assert answer["pages_read"] == list(range(1, 21))
    assert answer["pages_with_text"] == 20
    assert slow == [], slow


def test_reading_a_small_document_holds_the_loop_for_no_step_over_50_ms(doc_ctx, tmp_path, caplog):
    """The neighbouring input: two short pages, saved to a file rather than returned."""
    source = tmp_path / "short.pdf"
    source.write_bytes(_pdf(pages=2, lines=3))
    target = tmp_path / "out" / "short.md"

    out, slow = _run_watched(
        lambda: D.read_document(doc_ctx, str(source), "1-2", mode="text", save_to=str(target)),
        caplog,
    )
    answer = json.loads(out)
    assert answer["saved_to"] == str(target)
    assert "Line 2 of page 2" in target.read_text(encoding="utf-8")
    assert slow == [], slow


def test_rendering_a_page_for_the_model_holds_the_loop_for_no_step_over_50_ms(doc_ctx, tmp_path, caplog):
    """A 2000 x 2300 pt sheet at 150 dpi is ~20 megapixels to render and encode as PNG."""
    source = tmp_path / "sheet.pdf"
    source.write_bytes(_pdf(pages=1, lines=200, width=2000, height=2300))
    vision = _Vision()
    doc_ctx.dpc_service = SimpleNamespace(llm_manager=vision)

    out, slow = _run_watched(
        lambda: D.read_document(doc_ctx, str(source), "1", mode="vision"), caplog
    )
    page = json.loads(out)["per_page"][0]
    assert vision.calls == 1
    assert page["route"] == "vision" and page["cached"] is False
    assert slow == [], slow


def test_a_page_served_from_the_cache_holds_the_loop_for_no_step_over_50_ms(doc_ctx, tmp_path, caplog):
    """The neighbouring path: the second read of the same page never renders."""
    source = tmp_path / "sheet.pdf"
    source.write_bytes(_pdf(pages=1, lines=200, width=2000, height=2300))
    vision = _Vision()
    doc_ctx.dpc_service = SimpleNamespace(llm_manager=vision)
    asyncio.run(D.read_document(doc_ctx, str(source), "1", mode="vision"))
    assert vision.calls == 1

    out, slow = _run_watched(
        lambda: D.read_document(doc_ctx, str(source), "1", mode="vision"), caplog
    )
    page = json.loads(out)["per_page"][0]
    assert vision.calls == 1, "the cached page went to the model again"
    assert page["route"] == "vision" and page["cached"] is True
    assert slow == [], slow


# ------------------------------------------------------------- describe_image

class _Service:
    def __init__(self, llm_manager):
        self.llm_manager = llm_manager


def _images(root: Path, count: int, megabytes: int) -> list:
    names = []
    for i in range(count):
        name = f"frame-{i}.png"
        (root / name).write_bytes(os.urandom(megabytes * 1024 * 1024))
        names.append(name)
    return names


def test_describing_a_batch_of_large_images_holds_the_loop_for_no_step_over_50_ms(tmp_path, caplog):
    """The old code read and base64-encoded every image of the batch in one step."""
    root = tmp_path / "agent_001"
    root.mkdir()
    names = _images(root, count=6, megabytes=8)
    vision = _Vision(answer="a frame")
    ctx = ToolContext(agent_root=root, dpc_service=_Service(vision))

    out, slow = _run_watched(lambda: describe_image(ctx, image_paths=names), caplog)
    results = json.loads(out)["results"]
    assert vision.calls == 6
    assert [r["description"] for r in results] == ["a frame"] * 6
    assert slow == [], slow


def test_describing_one_large_image_holds_the_loop_for_no_step_over_50_ms(tmp_path, caplog):
    """The neighbouring input: the single-path route, one image near the size cap."""
    root = tmp_path / "agent_001"
    root.mkdir()
    (name,) = _images(root, count=1, megabytes=19)
    vision = _Vision(answer="one frame")
    ctx = ToolContext(agent_root=root, dpc_service=_Service(vision))

    out, slow = _run_watched(lambda: describe_image(ctx, image_path=name), caplog)
    assert json.loads(out)["description"] == "one frame"
    assert slow == [], slow
