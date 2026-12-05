"""PDF / binary guards in `browse_page` and direct inline PDF support in `browser_download`.

Covers:
1. Static `browse_page` refuses `application/pdf`, `application/octet-stream` with `%PDF`
   bytes, mislabelled `text/html` with `%PDF` bytes, and binary ZIP signatures without
   ever invoking HTML parsers (`trafilatura.extract` or `_extract_text`) or writing `save_to`.
2. Normal HTML still converts to markdown on both static and Camoufox paths.
3. Camoufox `browse_page` paths (`use_auth`, `keep_open=True`, and anonymous JS fallback)
   refuse PDFs / binary responses without `AssertionError` tracebacks.
4. `_camoufox_launch_kwargs()` sets `firefox_user_prefs["pdfjs.disabled"] = True`.
5. `browser_download` downloads direct inline PDF links (`Content-Type: application/pdf`
   without `Content-Disposition: attachment`) both under a real Chromium browser and via
   the inline response capture fallback, while ordinary HTML links still report `no_download`.
"""

import hashlib
import http.server
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dpc_client_core.dpc_agent.tools import browser as browser_mod
from dpc_client_core.dpc_agent.tools.browser import (
    AuthBrowser,
    _browse_sync,
    _camoufox_launch_kwargs,
    _new_context_kwargs,
    browse_page,
)
from dpc_client_core.dpc_agent.tools.registry import ToolContext

_PDF_BYTES = (
    b"%PDF-1.5\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    b"xref\n0 3\n0000000000 65535 f \n"
    b"%%EOF\n"
)
_ZIP_BYTES = b"PK\x03\x04\x14\x00\x00\x00\x08\x00fakezipbody"


class _Firewall:
    def get_extended_write_enabled(self, profile_name=None):
        return True

    def get_extended_read_enabled(self, profile_name=None):
        return True

    def is_extended_path_allowed(self, path, require_write=False, profile_name=None):
        return False


def _ctx(tmp_path: Path) -> ToolContext:
    root = tmp_path / "agents" / "agent_pdf_test"
    root.mkdir(parents=True, exist_ok=True)
    return ToolContext(agent_root=root, firewall=_Firewall())


def _step_to_completion(coro):
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError("browser_download awaited something needing a loop")


class _PdfTestServer:
    def __init__(self):
        self.httpd = None
        self.thread = None
        self.base_url = ""

    def __enter__(self):
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self_inner):
                if self_inner.path == "/page.html":
                    body = (
                        b"<!doctype html><html><head><title>Paper Hub</title></head><body>"
                        b'<a id="view-pdf" href="/pdf/2501.12345">View PDF</a>'
                        b'<a id="plain" href="/other.html">Other HTML</a>'
                        b"</body></html>"
                    )
                    self_inner._reply(200, body, "text/html; charset=utf-8")
                elif self_inner.path == "/other.html":
                    self_inner._reply(200, b"<!doctype html><html><body><p>Other</p></body></html>", "text/html")
                elif self_inner.path == "/pdf/2501.12345":
                    self_inner._reply(200, _PDF_BYTES, "application/pdf")
                elif self_inner.path == "/pdf-octet":
                    self_inner._reply(200, _PDF_BYTES, "application/octet-stream")
                elif self_inner.path == "/pdf-mislabeled-html":
                    self_inner._reply(200, _PDF_BYTES, "text/html; charset=utf-8")
                elif self_inner.path == "/archive.zip":
                    self_inner._reply(200, _ZIP_BYTES, "application/octet-stream")
                elif self_inner.path == "/article.html":
                    body = b"<!doctype html><html><body><article><h1>Hello World</h1><p>Readable body text.</p></article></body></html>"
                    self_inner._reply(200, body, "text/html; charset=utf-8")
                else:
                    self_inner._reply(404, b"Not found", "text/plain")

            def _reply(self_inner, status: int, body: bytes, ct: str):
                self_inner.send_response(status)
                self_inner.send_header("Content-Type", ct)
                self_inner.send_header("Content-Length", str(len(body)))
                self_inner.end_headers()
                self_inner.wfile.write(body)

            def log_message(self_inner, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()


@pytest.mark.asyncio
async def test_browse_page_static_refuses_application_pdf_without_invoking_parser(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    save_rel = "out/paper.md"

    monkeypatch.setattr(
        browser_mod,
        "_fetch_url",
        lambda url, timeout=30: {
            "success": True,
            "content": "",
            "status_code": 200,
            "content_type": "application/pdf",
            "head_bytes": _PDF_BYTES,
        },
    )

    def _never_parse(*_a, **_kw):
        raise AssertionError("HTML parser must not run on PDF content")

    monkeypatch.setattr(browser_mod, "_extract_text", _never_parse)
    import trafilatura
    monkeypatch.setattr(trafilatura, "extract", _never_parse)

    answer = await browse_page(ctx, "https://arxiv.org/pdf/2501.12345", save_to=save_rel)

    assert "non-HTML" in answer
    assert "pdf" in answer.lower()
    assert "browser_download" in answer
    assert "https://arxiv.org/html/2501.12345" in answer
    assert not (ctx.agent_root / save_rel).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type,use_head_bytes",
    [
        ("application/octet-stream", True),
        ("text/html; charset=utf-8", True),
        ("", False),
    ],
)
async def test_browse_page_static_detects_pdf_by_magic_bytes(
    tmp_path, monkeypatch, content_type, use_head_bytes
):
    ctx = _ctx(tmp_path)

    def _never_parse(*_a, **_kw):
        raise AssertionError("HTML parser must not run on binary %PDF payload")

    monkeypatch.setattr(browser_mod, "_extract_text", _never_parse)
    import trafilatura
    monkeypatch.setattr(trafilatura, "extract", _never_parse)

    raw_text = _PDF_BYTES.decode("latin-1")
    monkeypatch.setattr(
        browser_mod,
        "_fetch_url",
        lambda url, timeout=30: {
            "success": True,
            "content": "" if use_head_bytes else raw_text,
            "status_code": 200,
            "content_type": content_type,
            **({"head_bytes": _PDF_BYTES} if use_head_bytes else {}),
        },
    )

    answer = await browse_page(ctx, "https://example.org/files/paper.bin")
    assert "non-HTML" in answer
    assert "pdf" in answer.lower()
    assert "browser_download" in answer


@pytest.mark.asyncio
async def test_browse_page_static_http_server_refuses_binary_and_keeps_html_working(tmp_path):
    ctx = _ctx(tmp_path)
    with _PdfTestServer() as srv:
        zip_sync = _browse_sync(f"{srv.base_url}/archive.zip")
        assert zip_sync.get("non_html_type") == "zip container"

        octet_answer = await browse_page(ctx, f"{srv.base_url}/pdf-octet")
        assert "non-HTML" in octet_answer
        assert "pdf" in octet_answer.lower()

        mislabeled_answer = await browse_page(ctx, f"{srv.base_url}/pdf-mislabeled-html")
        assert "non-HTML" in mislabeled_answer
        assert "pdf" in mislabeled_answer.lower()

        html_answer = await browse_page(ctx, f"{srv.base_url}/article.html")
        assert "Hello World" in html_answer
        assert "Readable body text." in html_answer
        assert "non-HTML" not in html_answer


@pytest.mark.asyncio
async def test_browse_page_camoufox_paths_refuse_pdf_without_parser_crash(tmp_path, monkeypatch):
    from dpc_client_core import web_auth

    ctx = _ctx(tmp_path)
    monkeypatch.setattr(web_auth, "has_session", lambda *_a, **_kw: True)
    monkeypatch.setattr(web_auth, "audit_append", lambda *_a, **_kw: None)

    # 1. Headless use_auth path raising NonHtmlContentError
    monkeypatch.setattr(
        browser_mod,
        "_auth_browse_html",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            browser_mod.NonHtmlContentError("https://arxiv.org/pdf/2501.12345", "pdf", "application/pdf")
        ),
    )
    ans_auth = await browse_page(ctx, "https://arxiv.org/pdf/2501.12345", use_auth="arxiv.org", save_to="x.md")
    assert "non-HTML" in ans_auth and "browser_download" in ans_auth
    assert not (ctx.agent_root / "x.md").exists()

    # 2. keep_open=True path when Camoufox renders PDF viewer <embed type="application/pdf">
    fake_session = SimpleNamespace(_last_response_content_type="application/pdf", _last_writeback_decline=None)
    async def _get_sess(*_a, **_kw):
        return fake_session
    async def _nav_rec(sess, *_a, **_kw):
        return sess
    async def _run_sess(sess, verb, *_a, **_kw):
        if verb == "get_page_html":
            return '<html><body><embed type="application/pdf" src="about:blank"></body></html>'
        return None
    async def _read_url(*_a, **_kw):
        return "https://example.org/paper.pdf"

    monkeypatch.setattr(browser_mod, "_get_or_create_session_async", _get_sess)
    monkeypatch.setattr(browser_mod, "_navigate_with_recovery", _nav_rec)
    monkeypatch.setattr(browser_mod, "_run_in_session", _run_sess)
    monkeypatch.setattr(browser_mod, "_read_page_url", _read_url)
    monkeypatch.setattr(browser_mod, "_note_turn_of_binding", lambda *_a, **_kw: None)

    ans_keep_open = await browse_page(ctx, "https://example.org/paper.pdf", keep_open=True)
    assert "non-HTML" in ans_keep_open and "pdf" in ans_keep_open.lower()

    # 3. Normal HTML in keep_open still renders markdown cleanly
    fake_session._last_response_content_type = "text/html; charset=utf-8"
    async def _run_sess_html(sess, verb, *_a, **_kw):
        if verb == "get_page_html":
            return "<!doctype html><html><body><article><h1>OK</h1><p>Still HTML content here.</p></article></body></html>"
        return None
    monkeypatch.setattr(browser_mod, "_run_in_session", _run_sess_html)

    ans_html = await browse_page(ctx, "https://example.org/doc.html", keep_open=True)
    assert "Still HTML content here." in ans_html
    assert "non-HTML" not in ans_html

    # 4. Anonymous verify=True / JS fallback path propagating NonHtmlContentError
    monkeypatch.setattr(
        browser_mod,
        "_browse_sync",
        lambda _url: {"success": True, "text": "", "signals": {"js_capable": True}, "needs_js": True},
    )
    async def _js_pdf(*_a, **_kw):
        raise browser_mod.NonHtmlContentError("https://arxiv.org/pdf/2501.12345", "pdf", "application/pdf")

    monkeypatch.setattr(browser_mod, "_fetch_js_text", _js_pdf)
    ans_js = await browse_page(ctx, "https://arxiv.org/pdf/2501.12345", verify=True)
    assert "non-HTML" in ans_js and "https://arxiv.org/html/2501.12345" in ans_js


def test_camoufox_launch_kwargs_disables_pdfjs(monkeypatch):
    from dpc_client_core import camoufox_binary
    monkeypatch.setattr(camoufox_binary, "addon_launch_kwargs", lambda: {})
    kwargs = _camoufox_launch_kwargs()
    prefs = kwargs["firefox_user_prefs"]
    assert prefs["pdfjs.disabled"] is True
    assert prefs["privacy.bounceTrackingProtection.mode"] == 0


def test_browser_download_saves_inline_pdf_via_response_fallback(tmp_path, monkeypatch):
    from dpc_client_core import web_auth

    rows = []
    monkeypatch.setattr(web_auth, "log_browser_action", lambda **f: rows.append(f))

    class _FakeResp:
        def __init__(self, url: str, ct: str, body: bytes):
            self.url = url
            self.status = 200
            self.headers = {"Content-Type": ct}
            self.request = SimpleNamespace(is_navigation_request=lambda: True)
            self._body = body

        def body(self):
            return self._body

    class _TimeoutPending:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            raise TimeoutError("Download did not start")

    class _FakePage:
        url = "https://arxiv.org/abs/2501.12345"

        def __init__(self, resp_factory):
            self._listeners = {}
            self._resp_factory = resp_factory

        def on(self, event, fn):
            self._listeners.setdefault(event, []).append(fn)

        def remove_listener(self, event, fn):
            if event in self._listeners and fn in self._listeners[event]:
                self._listeners[event].remove(fn)

        def title(self):
            return "Paper Abstract"

        def expect_download(self, **_kw):
            return _TimeoutPending()

        def evaluate(self, *_a, **_kw):
            return []

    ab = AuthBrowser(agent_id="agent_pdf_dl")
    fake_page = _FakePage(lambda: _FakeResp("https://arxiv.org/pdf/2501.12345", "application/pdf", _PDF_BYTES))
    ab._page = fake_page
    ab._context = SimpleNamespace(pages=[fake_page])

    def _fake_click(self_inner, ref_or_selector, **_kw):
        if ref_or_selector == "#view-pdf":
            resp = _FakeResp("https://arxiv.org/pdf/2501.12345", "application/pdf", _PDF_BYTES)
            for fn in list(fake_page._listeners.get("response", [])):
                fn(resp)
        return {"starved": False}

    monkeypatch.setattr(AuthBrowser, "click", _fake_click)
    ab._cross_host_links = lambda: []

    res = ab.download("#view-pdf", str(tmp_path / "dl"), timeout=500)
    assert res["status"] == "ok"
    assert res["detected_type"] == "pdf"
    assert res["sha256"] == hashlib.sha256(_PDF_BYTES).hexdigest()
    saved = Path(res["path"])
    assert saved.name == "2501.12345.pdf"
    assert saved.read_bytes() == _PDF_BYTES

    # Enforces max_bytes cap cleanly
    too_big = ab.download("#view-pdf", str(tmp_path / "dl2"), timeout=500, max_bytes=10)
    assert too_big["status"] == "too_large"
    assert too_big["size"] == len(_PDF_BYTES)

    # Ordinary HTML link with no download still reports no_download
    no_dl = ab.download("#plain-html", str(tmp_path / "dl3"), timeout=500)
    assert no_dl["status"] == "no_download"


def test_browser_download_inline_fallback_refuses_off_domain_request(tmp_path, monkeypatch):
    from dpc_client_core import web_auth

    rows = []
    monkeypatch.setattr(web_auth, "log_browser_action", lambda **f: rows.append(f))

    class _EmptyBodyResp:
        def __init__(self, url: str):
            self.url = url
            self.status = 200
            self.headers = {"Content-Type": "application/pdf"}
            self.request = SimpleNamespace(is_navigation_request=lambda: True)

        def body(self):
            raise RuntimeError("response body evicted")

    class _TimeoutPending:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            raise TimeoutError("Download did not start")

    class _ScopedPage:
        url = "https://arxiv.org/abs/2501.12345"

        def __init__(self, req_get):
            self._listeners = {}
            self.request = SimpleNamespace(get=req_get)

        def on(self, event, fn):
            self._listeners.setdefault(event, []).append(fn)

        def remove_listener(self, event, fn):
            if event in self._listeners and fn in self._listeners[event]:
                self._listeners[event].remove(fn)

        def title(self):
            return "Paper"

        def expect_download(self, **_kw):
            return _TimeoutPending()

    request_calls = []

    def _req_get(target_url: str):
        request_calls.append(target_url)
        if "evil.example" in target_url:
            raise AssertionError("page.request.get must not be called for an off-domain URL")
        return SimpleNamespace(
            ok=True,
            headers={"Content-Type": "application/pdf"},
            body=lambda: _PDF_BYTES,
        )

    ab = AuthBrowser(agent_id="agent_pdf_scope", domain="arxiv.org", headed=False)
    fake_page = _ScopedPage(_req_get)
    ab._page = fake_page
    ab._context = SimpleNamespace(pages=[fake_page])
    ab._cross_host_links = lambda: []

    clicked_url = {"url": "https://evil.example/secret.pdf"}

    def _fake_click(self_inner, ref_or_selector, **_kw):
        resp = _EmptyBodyResp(clicked_url["url"])
        for fn in list(fake_page._listeners.get("response", [])):
            fn(resp)
        return {"starved": False}

    monkeypatch.setattr(AuthBrowser, "click", _fake_click)

    with pytest.raises(ValueError, match="outside auth domains"):
        ab.download("#view-pdf", str(tmp_path / "dl_off"), timeout=500)
    assert request_calls == []
    assert any(r.get("result") == "denied" for r in rows)

    clicked_url["url"] = "https://arxiv.org/pdf/2501.12345"
    ok_res = ab.download("#view-pdf", str(tmp_path / "dl_ok"), timeout=500)
    assert ok_res["status"] == "ok"
    assert ok_res["detected_type"] == "pdf"
    assert request_calls == ["https://arxiv.org/pdf/2501.12345"]
    assert Path(ok_res["path"]).read_bytes() == _PDF_BYTES


def test_real_chromium_browser_download_saves_direct_inline_pdf_link(tmp_path, monkeypatch):
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        pytest.skip(f"playwright not installed: {exc}")

    from dpc_client_core import web_auth
    monkeypatch.setattr(web_auth, "log_browser_action", lambda **f: None)

    ctx = _ctx(tmp_path)
    with _PdfTestServer() as srv, sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:
            pytest.skip(f"no chromium binary for playwright: {exc}")
        try:
            context = browser.new_context(**_new_context_kwargs(headed=False))
            session = AuthBrowser(agent_id="agent_pdf_test")
            session._context = context
            session._page = context.new_page()
            session._page.goto(f"{srv.base_url}/page.html")

            async def _direct(sess, verb, *args, **kw):
                kw.pop("_timeout", None)
                return getattr(sess, verb)(*args)

            import asyncio

            with patch.object(browser_mod, "_get_session_or_error", lambda _id: session), \
                 patch.object(browser_mod, "_get_session_lock", lambda _id: asyncio.Lock()), \
                 patch.object(browser_mod, "_run_in_session", _direct):
                answer = _step_to_completion(
                    browser_mod.browser_download(ctx, "#view-pdf", timeout_seconds=2)
                )

            assert not answer.startswith("No download started"), answer
            assert "pdf" in answer.lower()
            assert hashlib.sha256(_PDF_BYTES).hexdigest() in answer
            saved_files = [
                f for f in (ctx.agent_root / "downloads").iterdir()
                if f.is_file() and f.name != browser_mod.DOWNLOAD_LEDGER_NAME
            ]
            assert len(saved_files) == 1
            assert saved_files[0].read_bytes() == _PDF_BYTES
        finally:
            context.close()
            browser.close()
