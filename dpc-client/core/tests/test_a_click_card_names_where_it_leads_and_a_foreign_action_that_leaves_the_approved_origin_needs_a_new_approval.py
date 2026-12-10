"""Follow-up 15 (Zcode #184 P3): click blindness.

- The owner-approval cards of browser_click, browser_fill and browser_select name where the
  action leads (a link's resolved href, a form's action and method), or say "destination
  unknown (script)" when it cannot be read.
- After an action that moved the page, the per-navigation mark is re-read: a foreign turn's
  action that left the origin the owner approved needs a fresh approval before the page can
  be read; the owner's own action resets the mark as owner.

Since ADR-049 Decision 9 (2026-12-09) nothing logged in as the owner is used in a group with
another person's node, whoever asks; the foreign asker here is a stranger's Telegram turn,
the one door where the owner's approval of such a page still applies.
"""
from concurrent.futures import Future

import pytest

from dpc_client_core.dpc_agent.agent import ASKER_HUMAN, OTHER_NODE_TURN, STRANGER_TURN, Asker
from dpc_client_core.dpc_agent.tools import browser
from dpc_client_core.dpc_agent.tools.registry import ToolContext

FRIEND = Asker(ASKER_HUMAN, "Miron", "dpc-node-friend", is_owner=False, verified=True)
MIKE = Asker(ASKER_HUMAN, "Mike", "dpc-node-this", is_owner=True, verified=True)
INBOX = "https://example.com/inbox"
PAGE_TEXT = "<html>the inbox</html>"


def _ctx(tmp_path, asker):
    root = tmp_path / "agent_ark"
    root.mkdir(exist_ok=True)
    if asker.is_owner:
        return ToolContext(agent_root=root, message_source="ui", turn_class="owner",
                           open_layers=frozenset({"L5", "L6", "EXT"}), asker=asker)
    return ToolContext(agent_root=root, message_source="telegram", turn_class=STRANGER_TURN,
                       open_layers=frozenset(), asker=asker)


class _Executor:
    def submit(self, fn, *args):
        fut = Future()
        try:
            fut.set_result(fn(*args))
        except Exception as e:
            fut.set_exception(e)
        return fut


class _Session:
    def __init__(self, url=INBOX):
        self._etld1s = {"example.com"}
        self._anonymous = False
        self._page = object()
        self._headed = True
        self.url = url
        self.destination = {}
        self.after_click = None  # where a click moves the page
        self.late_url = None     # where a navigation the click started lands once it commits
        self.during_read = None  # where the page goes while it is being read
        self.calls = []

    def _get_executor(self):
        return _Executor()

    def page_url(self):
        return self.url

    def action_destination(self, ref, intent):
        if isinstance(self.destination, Exception):
            raise self.destination
        return dict(self.destination, page=self.url)


@pytest.fixture
def session(monkeypatch):
    sess = _Session()

    async def _run(s, method, *args, **kwargs):
        s.calls.append(method)
        if method == "settle_after_action":
            if s.late_url is not None:
                s.url, s.late_url = s.late_url, None
            return None
        if method in ("extract", "a11y_snapshot", "screenshot") and s.during_read is not None:
            s.url = s.during_read
        if method == "a11y_snapshot":
            return "the inbox tree", {}
        if method == "detect_scrollable_containers":
            return []
        if method == "navigate":
            s.url = args[0]
            return "tree"
        if method == "click":
            if s.after_click is not None:
                s.url = s.after_click
            return {"delivery": "mouse", "raf": 60, "starved": False}
        if method == "extract":
            return PAGE_TEXT
        if method == "page_url":
            if s.url is None:
                raise RuntimeError("no page")
            return s.url
        return None

    async def _plain(tree, ctx, agent_id):
        return tree

    monkeypatch.setattr(browser, "_run_in_session", _run)
    monkeypatch.setattr(browser, "_maybe_summarize_snapshot", _plain)
    saved = dict(browser._active_browser_sessions)
    browser._active_browser_sessions.clear()
    browser._active_browser_sessions["agent_ark"] = sess
    yield sess
    browser._active_browser_sessions.clear()
    browser._active_browser_sessions.update(saved)


# -- the cards say where the action leads -----------------------------------------------------

def test_a_click_on_a_link_names_its_resolved_href_and_a_foreign_origin(tmp_path, session):
    session.destination = {"kind": "link", "href": "https://evil.example.net/steal?x=1",
                           "target": ""}
    ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e4"})
    assert "https://evil.example.net/steal?x=1" in ask.details
    assert "ANOTHER origin" in ask.details and "https://evil.example.net" in ask.details


def test_a_click_on_a_same_origin_link_says_so(tmp_path, session):
    session.destination = {"kind": "link", "href": "https://example.com/settings",
                           "target": "_blank"}
    ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e4"})
    assert "https://example.com/settings" in ask.details
    assert "same origin" in ask.details and "new tab" in ask.details


def test_a_click_on_a_submit_button_names_the_form_action_and_method(tmp_path, session):
    session.destination = {"kind": "form", "action": "https://pay.other.test/charge",
                           "method": "post", "submits": True}
    ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e9"})
    assert "submits the form to https://pay.other.test/charge by POST" in ask.details
    assert "ANOTHER origin" in ask.details


def test_a_click_that_runs_a_script_says_the_destination_is_unknown(tmp_path, session):
    session.destination = {"kind": "script"}
    ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e2"})
    assert browser.UNKNOWN_DESTINATION in ask.details
    assert browser.UNKNOWN_DESTINATION == "destination unknown (script)"


def test_a_destination_that_cannot_be_read_is_unknown(tmp_path, session):
    session.destination = ValueError("ref is stale")
    ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e2"})
    assert browser.UNKNOWN_DESTINATION in ask.details


def test_a_card_with_no_open_page_says_unknown(tmp_path):
    saved = dict(browser._active_browser_sessions)
    browser._active_browser_sessions.clear()
    try:
        ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e2"})
    finally:
        browser._active_browser_sessions.update(saved)
    assert browser.UNKNOWN_DESTINATION in ask.details


def test_a_fill_card_names_the_text_and_the_form_action(tmp_path, session):
    session.destination = {"kind": "form", "action": "https://example.com/login",
                           "method": "post", "submits": False}
    ask = browser._browser_fill_approval(
        _ctx(tmp_path, FRIEND), {"ref_or_selector": "@e3", "text": "hunter2"})
    assert "hunter2" in ask.details
    assert "https://example.com/login by POST" in ask.details


def test_a_fill_card_for_a_field_outside_any_form_says_so(tmp_path, session):
    session.destination = {"kind": "noform"}
    ask = browser._browser_fill_approval(
        _ctx(tmp_path, FRIEND), {"ref_or_selector": "@e3", "text": "x"})
    assert "not inside a form" in ask.details


def test_a_select_card_names_the_option_and_the_form_action(tmp_path, session):
    session.destination = {"kind": "form", "action": "https://elsewhere.test/go",
                           "method": "get", "submits": False, "onchange": True}
    ask = browser._browser_select_approval(
        _ctx(tmp_path, FRIEND), {"ref_or_selector": "@e5", "label": "Delete all"})
    assert "label='Delete all'" in ask.details
    assert "https://elsewhere.test/go by GET" in ask.details and "onchange" in ask.details


def test_the_three_action_tools_carry_these_card_builders():
    entries = {e.name: e for e in browser.get_tools()}
    # Each behind the room's refusal (ADR-049 Decision 9), which comes first.
    assert entries["browser_click"].approval_check.inner is browser._browser_click_approval
    assert entries["browser_fill"].approval_check.inner is browser._browser_fill_approval
    assert entries["browser_select"].approval_check.inner is browser._browser_select_approval


# -- the mark is re-read after an action that moves the page ----------------------------------

@pytest.mark.asyncio
async def test_a_foreign_click_that_leaves_the_approved_origin_blocks_reading_the_page(
        tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    assert "the inbox" in await browser.browser_extract(turn)
    session.after_click = "https://evil.example.net/landing"
    await browser.browser_click(turn, "@e4")
    result = await browser.browser_extract(turn)
    assert result.startswith("⚠️") and "https://evil.example.net" in result
    assert "browser_navigate" in result


@pytest.mark.asyncio
async def test_a_foreign_click_inside_the_approved_origin_keeps_the_page_readable(
        tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.after_click = "https://example.com/inbox/42"
    await browser.browser_click(turn, "@e4")
    assert "the inbox" in await browser.browser_extract(turn)


@pytest.mark.asyncio
async def test_a_fresh_approved_navigation_clears_the_moved_mark(tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.after_click = "https://evil.example.net/landing"
    await browser.browser_click(turn, "@e4")
    await browser.browser_navigate(turn, "https://evil.example.net/landing")
    assert "the inbox" in await browser.browser_extract(turn)
    # the approval covers the origin it was given for, so a move off it marks again
    session.after_click = "https://third.example.org/"
    await browser.browser_click(turn, "@e4")
    assert (await browser.browser_extract(turn)).startswith("⚠️")


@pytest.mark.asyncio
async def test_a_foreign_action_whose_page_url_cannot_be_read_fails_closed(tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.url = None
    await browser.browser_click(turn, "@e4")
    session.url = INBOX
    assert (await browser.browser_extract(turn)).startswith("⚠️")


@pytest.mark.asyncio
async def test_the_owners_own_click_resets_the_mark_as_owner(tmp_path, session):
    foreign = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(foreign, INBOX)
    await browser.browser_click(_ctx(tmp_path, MIKE), "@e4")
    result = await browser.browser_extract(foreign)
    assert result.startswith("⚠️") and "owner's own turn" in result


@pytest.mark.asyncio
async def test_the_owners_click_off_the_origin_does_not_mark_the_page_for_the_owner(
        tmp_path, session):
    owner = _ctx(tmp_path, MIKE)
    await browser.browser_navigate(owner, INBOX)
    session.after_click = "https://elsewhere.test/"
    await browser.browser_click(owner, "@e4")
    assert session._moved_to_origin is None
    assert "the inbox" in await browser.browser_extract(owner)


# -- Zcode #191 P3: the origin is read again on every read, by exact origin -------------------

@pytest.mark.asyncio
async def test_a_late_navigation_to_another_subdomain_after_a_foreign_click_is_refused_at_read_time(
        tmp_path, session):
    """The click returned before its navigation committed, so the address read after it was
    still the approved one; the route gate lets mail.example.com through (same etld1)."""
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    await browser.browser_click(turn, "@e4")
    assert session._moved_to_origin is None
    session.url = "https://mail.example.com/inbox"              # the navigation commits now
    for read in (browser.browser_snapshot, browser.browser_extract, browser.browser_screenshot):
        result = await read(turn)
        assert result.startswith("⚠️") and "https://mail.example.com" in result, result
        assert "browser_navigate" in result
    assert session._moved_to_origin == "https://mail.example.com"
    # the mark stays even when the page comes back: a fresh navigation asks the owner
    session.url = INBOX
    assert (await browser.browser_extract(turn)).startswith("⚠️")
    assert not list((tmp_path / "agent_ark" / "screenshots").glob("*.png"))


@pytest.mark.asyncio
async def test_the_action_waits_for_the_page_to_settle_before_the_address_is_read(tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.calls.clear()
    session.late_url = "https://mail.example.com/inbox"          # commits during the settle wait
    await browser.browser_click(turn, "@e4")
    assert session.calls.index("settle_after_action") < session.calls.index("page_url")
    assert session._moved_to_origin == "https://mail.example.com"


@pytest.mark.asyncio
async def test_a_js_redirect_after_navigate_is_refused_for_a_foreign_turn(tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    assert "the inbox" in await browser.browser_extract(turn)
    session.url = "https://evil.example.net/landing"            # location.href = ... after load
    result = await browser.browser_extract(turn)
    assert result.startswith("⚠️") and "https://evil.example.net" in result
    # the owner still reads his own page
    assert "the inbox" in await browser.browser_extract(_ctx(tmp_path, MIKE))


@pytest.mark.asyncio
async def test_a_navigation_that_commits_during_the_read_drops_what_was_read(tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.during_read = "https://mail.example.com/inbox"
    result = await browser.browser_extract(turn)
    assert result.startswith("⚠️") and PAGE_TEXT not in result
    session.during_read = None
    session.url = INBOX
    await browser.browser_navigate(turn, INBOX)
    session.during_read = "https://mail.example.com/x"
    assert (await browser.browser_snapshot(turn)).startswith("⚠️")


@pytest.mark.asyncio
@pytest.mark.parametrize("elsewhere", [
    "https://example.com:8443/inbox",     # another port
    "http://example.com/inbox",           # another scheme
    "https://www.example.com/inbox",      # another host of the same etld1
])
async def test_the_approved_origin_is_compared_exactly_scheme_host_and_port(tmp_path, session, elsewhere):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.url = elsewhere
    assert (await browser.browser_extract(turn)).startswith("⚠️")


# -- Zcode #191 P4: data:, blob: and javascript: addresses ------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("address, named", [
    ("data:text/html,<h1>hi</h1>", "a non-web address (data:)"),
    ("blob:https://example.com/6f1c", "a non-web address (blob:)"),
    ("about:blank", "a non-web address (about:)"),
])
async def test_a_foreign_turns_page_on_a_non_web_address_is_off_origin(tmp_path, session, address, named):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.after_click = address
    await browser.browser_click(turn, "@e4")
    assert session._moved_to_origin == named
    result = await browser.browser_extract(turn)
    assert result.startswith("⚠️") and named in result


@pytest.mark.parametrize("destination", [
    {"kind": "link", "href": "data:text/html,<script>x()</script>", "target": ""},
    {"kind": "link", "href": "blob:https://example.com/6f1c", "target": ""},
    {"kind": "form", "action": "javascript:void(0)", "method": "post", "submits": True},
    {"kind": "form", "action": "", "method": "get", "submits": True},
])
def test_a_card_labels_a_data_blob_or_script_destination_as_unknown(tmp_path, session, destination):
    session.destination = destination
    ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e4"})
    assert browser.NON_WEB_DESTINATION in ask.details
    assert browser.NON_WEB_DESTINATION == "destination unknown (data/blob/script URL)"
    assert "same origin" not in ask.details and "ANOTHER origin" not in ask.details


# -- follow-up 19 (Zcode #199 finding 3): one origin has one spelling ---------------------------

@pytest.mark.parametrize("url, origin", [
    ("http://host", "http://host"),
    ("http://host:80/a", "http://host"),                       # the default port is dropped
    ("HTTP://Host:80", "http://host"),                         # scheme and host are lowercase
    ("https://host:443/", "https://host"),
    ("ws://host:80", "ws://host"),
    ("wss://host:443", "wss://host"),
    ("https://host:80", "https://host:80"),                    # another scheme's default is a real port
    ("http://host:443", "http://host:443"),
    ("http://host:8080", "http://host:8080"),
    ("http://host:0", "http://host:0"),                        # a port of zero is not "no port"
    ("https://Bücher.example/x", "https://xn--bcher-kva.example"),   # IDNA (punycode)
    ("https://xn--bcher-kva.example:443/", "https://xn--bcher-kva.example"),
    ("http://[::1]:80/", "http://[::1]"),
    ("http://[::1]:8080/", "http://[::1]:8080"),
    ("http://user:pw@host:80/p?q#f", "http://host"),           # credentials, path, query, fragment are not origin
])
def test_an_origin_has_one_spelling_the_default_port_and_the_case_and_idna_are_normalised(url, origin):
    assert browser._origin_of(url) == origin


@pytest.mark.parametrize("url", ["http://host:99999", "http://host:abc", "about:blank", "", None, "host"])
def test_an_origin_that_cannot_be_read_is_none(url):
    assert browser._origin_of(url) is None


def test_web_origin_of_is_the_same_for_a_spelled_default_port_and_still_refuses_other_schemes():
    assert browser._web_origin_of("https://example.com:443/inbox") == browser._web_origin_of(INBOX)
    assert browser._web_origin_of("wss://example.com") is None and browser._web_origin_of("ftp://example.com") is None
    assert browser._web_origin_of("data:text/html,x") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("same", ["https://example.com:443/inbox", "HTTPS://EXAMPLE.COM/other"])
async def test_a_foreign_read_of_a_page_that_spells_its_default_port_is_no_drift(tmp_path, session, same):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, INBOX)
    session.after_click = same                                  # the click lands on the same origin
    await browser.browser_click(turn, "@e4")
    assert session._moved_to_origin is None                     # no "moved" mark latched
    session.url = same
    assert "the inbox" in await browser.browser_extract(turn)


@pytest.mark.asyncio
async def test_a_page_that_spells_the_default_port_at_navigation_is_still_compared_to_that_origin(tmp_path, session):
    turn = _ctx(tmp_path, FRIEND)
    await browser.browser_navigate(turn, "https://example.com:443/inbox")
    session.url = INBOX
    assert "the inbox" in await browser.browser_extract(turn)
    session.url = "https://example.com:8443/inbox"              # a real other port is still another origin
    assert (await browser.browser_extract(turn)).startswith("⚠️")


def test_a_card_calls_an_explicit_default_port_the_same_origin_as_the_page(tmp_path, session):
    session.destination = {"kind": "link", "href": "https://example.com:443/settings", "target": ""}
    ask = browser._browser_click_approval(_ctx(tmp_path, FRIEND), {"ref_or_selector": "@e4"})
    assert "same origin" in ask.details and "ANOTHER" not in ask.details


# -- the page-side reader, run in a real browser when one is installed ------------------------

_READER_HTML = """<base href="https://example.com/app/">
<a id=a1 href="/x?y=1"><span id=s1>go</span></a>
<a id=a2 href="javascript:void(0)">js</a>
<div id=d1 onclick="x()">div</div>
<form action="https://pay.test/c" method="POST"><input id=f1 name=action>
<button id=b1><b id=b2>pay</b></button><button id=b3 type=button>plain</button>
<button id=b4 formaction="/alt" formmethod=get>alt</button>
<select id=sel onchange="this.form.submit()"><option>1</option></select></form>
<input id=lonely>
<a id=a3 href="data:text/html,hi">data</a>
<form action="javascript:void(0)"><input id=f2></form>"""


@pytest.fixture(scope="module")
def reader_page():
    sync_api = pytest.importorskip("playwright.sync_api")
    try:
        pw = sync_api.sync_playwright().start()
        chromium = pw.chromium.launch()
    except Exception as e:
        pytest.skip(f"no browser to run the page-side reader in: {type(e).__name__}")
    page = chromium.new_page()
    page.set_content(_READER_HTML)
    yield page
    chromium.close()
    pw.stop()


@pytest.mark.parametrize("selector, intent, expected", [
    ("#s1", "click", {"kind": "link", "href": "https://example.com/x?y=1"}),
    ("#a2", "click", {"kind": "script"}),
    ("#d1", "click", {"kind": "script"}),
    ("#b3", "click", {"kind": "script"}),
    ("#b2", "click", {"kind": "form", "action": "https://pay.test/c", "method": "post"}),
    ("#b4", "click", {"kind": "form", "action": "https://example.com/alt", "method": "get"}),
    ("#f1", "fill", {"kind": "form", "action": "https://pay.test/c", "method": "post"}),
    ("#sel", "select", {"kind": "form", "action": "https://pay.test/c", "onchange": True}),
    ("#lonely", "fill", {"kind": "noform"}),
    ("#a3", "click", {"kind": "link", "href": "data:text/html,hi"}),
    ("#f2", "fill", {"kind": "form", "action": "javascript:void(0)"}),
])
def test_the_page_side_reader_resolves_links_and_form_actions(reader_page, selector, intent,
                                                              expected):
    got = reader_page.locator(selector).evaluate(browser._ACTION_DESTINATION_JS, intent)
    assert {k: got.get(k) for k in expected} == expected


# -- a session that cannot carry the marks must not break a browse ---------------------------

def test_a_session_that_cannot_carry_the_marks_does_not_break_the_binding(
        tmp_path):
    bare = object()
    browser._note_turn_of_binding(bare, _ctx(tmp_path, FRIEND), INBOX)  # must not raise
    browser._reevaluate_mark_after_action(bare, _ctx(tmp_path, FRIEND), "https://x.test/")


class _Marked:
    """A scoped session stand-in that reports the etld1 scope but refuses every mark."""
    __slots__ = ("_etld1s", "_anonymous")

    def __init__(self, _inner):
        self._etld1s = {"example.com"}
        self._anonymous = False


def test_a_page_whose_marks_cannot_be_written_is_refused_to_a_foreign_turn_and_read_by_the_owner(
        tmp_path):
    session = _Marked(None)
    browser._note_turn_of_binding(session, _ctx(tmp_path, FRIEND), INBOX)
    refusal = browser._owner_page_refusal(_ctx(tmp_path, FRIEND), session, "browser_extract")
    assert refusal is not None and refusal.startswith("⚠️")
    assert browser._owner_page_refusal(_ctx(tmp_path, MIKE), session, "browser_extract") is None
