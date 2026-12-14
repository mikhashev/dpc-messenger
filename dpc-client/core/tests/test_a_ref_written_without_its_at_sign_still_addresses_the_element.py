"""A ref written without its @ still addresses the element, and a CSS selector
that matches nothing is refused in seconds.

Johnny on twirpx.com, 2026-12-10: four of six failed fills and clicks named the
target `e9`, `e14` or `e10`. Anything not starting with `@e` was a CSS selector,
so each became a tag selector that matches nothing, and each waited 25-30 s for
an error that did not say the target was wrong. A guessed `input[name="q"]`
waited the same way.

Chromium against a local `http.server`, the way the click tests do.
Camoufox/Firefox, the production engine, is NOT exercised here.
"""

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from dpc_client_core.dpc_agent.tools import browser as browser_mod
from dpc_client_core.dpc_agent.tools.browser import (
    AuthBrowser,
    _as_ref_or_selector,
    _new_context_kwargs,
    is_secret_fill_target,
)
from dpc_client_core.dpc_agent.tools.registry import ToolContext

_PAGE = """<!doctype html>
<html><head><title>The search page</title></head><body>
  <input id="query" type="text" aria-label="Search">
  <button id="go" type="button" onclick="document.title = 'pressed'">Search</button>
  <script>
    setTimeout(function () {
      var b = document.createElement('button');
      b.id = 'late'; b.type = 'button'; b.textContent = 'Late';
      b.onclick = function () { document.title = 'late pressed'; };
      document.body.appendChild(b);
    }, 300);
  </script>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server's own spelling
        body = _PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def _server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture(scope="module")
def _chromium():
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover - no browser extra
        pytest.skip(f"playwright not installed: {exc}")
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # pragma: no cover - no browser binary
            pytest.skip(f"no chromium binary for playwright: {exc}")
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture()
def _audit(monkeypatch):
    rows: list[dict] = []
    from dpc_client_core import web_auth

    monkeypatch.setattr(web_auth, "log_browser_action", lambda **f: rows.append(f))
    return rows


@pytest.fixture()
def _session(_chromium, _server, _audit):
    context = _chromium.new_context(**_new_context_kwargs(headed=False))
    session = AuthBrowser(agent_id="agent_test")
    session._context = context
    session._page = context.new_page()
    session._page.goto(f"{_server}/search.html")
    try:
        yield session
    finally:
        context.close()


def _ctx(tmp_path) -> ToolContext:
    root = tmp_path / "agents" / "agent_test"
    root.mkdir(parents=True, exist_ok=True)
    return ToolContext(agent_root=root, firewall=None)


def _run_tool(session, tool, *args, **kw):
    """The tool as the agent calls it, with the session reached directly."""
    async def _direct(sess, verb, *a, **k):
        k.pop("_timeout", None)
        return getattr(sess, verb)(*a, **k)

    with patch.object(browser_mod, "_get_session_or_error", lambda _id: session), \
            patch.object(browser_mod, "_get_session_lock", lambda _id: asyncio.Lock()), \
            patch.object(browser_mod, "_run_in_session", _direct), \
            patch.object(browser_mod, "_room_login_refusal", lambda *a, **k: None):
        coro = tool(*args, **kw)
        try:
            coro.send(None)
        except StopIteration as done:
            return done.value
        coro.close()
        raise AssertionError("the tool awaited something needing a loop")


def _ref_of(refs: dict, role: str) -> str:
    return next(ref for ref, node in refs.items() if node.get("role") == role)


@pytest.mark.parametrize("written,meant", [
    ("@e9", "@e9"), ("e9", "@e9"), (" e9 ", "@e9"), ("\t@e12\n", "@e12"), ("e120", "@e120"),
    ("#e9", "#e9"), ("e9 > a", "e9 > a"), ("input[name=\"q\"]", "input[name=\"q\"]"),
    (" .result ", ".result"), ("E9", "E9"), ("ee9", "ee9"), ("", ""),
])
def test_a_ref_is_read_as_the_ref_however_it_was_written(written, meant):
    assert _as_ref_or_selector(written) == meant


@pytest.mark.parametrize("pad", ["", " "])
def test_a_bare_ref_fills_and_clicks_the_element_the_snapshot_named(_session, _audit, tmp_path, pad):
    _tree, refs = _session.a11y_snapshot()
    box = _ref_of(refs, "textbox")[1:]
    button = _ref_of(refs, "button")[1:]
    answer = _run_tool(_session, browser_mod.browser_fill, _ctx(tmp_path), f"{pad}{box}{pad}", "lattice gas")
    assert answer.startswith("Filled"), answer
    assert _session._page.input_value("#query") == "lattice gas"
    answer = _run_tool(_session, browser_mod.browser_click, _ctx(tmp_path), f"{pad}{button}{pad}", timeout=5000)
    assert answer.startswith("Clicked"), answer
    assert _session._page.title() == "pressed"
    assert [row.get("mode") for row in _audit if row.get("action") in ("fill", "click")] == ["ref", "ref"]
    assert all(str(row.get("selector")).startswith("@e") for row in _audit
               if row.get("action") in ("fill", "click"))


@pytest.mark.parametrize("tool,extra", [
    (browser_mod.browser_fill, ("lattice gas",)), (browser_mod.browser_click, ()),
])
def test_a_selector_that_matches_nothing_is_refused_in_seconds_not_the_whole_timeout(
    _session, tmp_path, monkeypatch, tool, extra,
):
    monkeypatch.setattr(browser_mod, "_ABSENT_SELECTOR_GRACE_MS", 500)
    started = time.monotonic()
    answer = _run_tool(_session, tool, _ctx(tmp_path), 'input[name="q"]', *extra)
    took = time.monotonic() - started
    assert "matches nothing on this page" in answer, answer
    assert "browser_snapshot" in answer
    assert took < 5.0, f"waited {took:.1f} s"


def test_a_selector_that_matches_resolves_at_once_and_the_action_runs(_session, tmp_path, monkeypatch):
    monkeypatch.setattr(browser_mod, "_ABSENT_SELECTOR_GRACE_MS", 500)
    answer = _run_tool(_session, browser_mod.browser_fill, _ctx(tmp_path), "#query", "cellular automata")
    assert answer.startswith("Filled"), answer
    assert _session._page.input_value("#query") == "cellular automata"


def test_an_element_that_appears_within_the_grace_is_clicked(_session, tmp_path, monkeypatch):
    monkeypatch.setattr(browser_mod, "_ABSENT_SELECTOR_GRACE_MS", 3000)
    assert _session._page.locator("#late").count() == 0
    answer = _run_tool(_session, browser_mod.browser_click, _ctx(tmp_path), "#late", timeout=5000)
    assert answer.startswith("Clicked"), answer
    assert _session._page.title() == "late pressed"


def test_wait_for_still_waits_for_a_selector_that_matches_nothing_yet(_session, monkeypatch):
    monkeypatch.setattr(browser_mod, "_ABSENT_SELECTOR_GRACE_MS", 1)
    _session.wait_for("#late", timeout=5000)
    with pytest.raises(Exception) as caught:
        _session.wait_for("#never", timeout=600)
    assert not isinstance(caught.value, ValueError), caught.value


def test_a_bare_ref_to_a_secret_field_is_still_a_secret_target(monkeypatch):
    session = AuthBrowser(agent_id="agent_secret")
    session._last_refs = {"@e3": {"role": "textbox", "name": "Code", "secret": True},
                          "@e4": {"role": "textbox", "name": "Search"}}
    monkeypatch.setitem(browser_mod._active_browser_sessions, "agent_secret", session)
    for written in ("@e3", "e3", " e3 "):
        assert is_secret_fill_target("agent_secret", written), written
    assert not is_secret_fill_target("agent_secret", "e4")
