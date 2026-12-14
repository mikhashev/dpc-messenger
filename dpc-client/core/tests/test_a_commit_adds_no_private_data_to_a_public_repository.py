"""The public repository refuses private data: addresses, keys, home paths and the names on the private denylist.

The hook lives in `tools/git-hooks/`, which no package imports, so its tests are here for CI. Every sample is put
together at run time: written out, the hook would refuse this file.
"""
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[3] / "tools" / "git-hooks"
sys.path.insert(0, str(HOOKS))

import commit_msg_check as message_hook  # noqa: E402
import private_data_check as hook  # noqa: E402

AT = "@"
PRIVATE = [
    "peer at " + ".".join(["93", "184", "216", "34"]),
    "peer at " + ":".join(["2606", "4700", "4700", "", "1111"]),
    "write to jane.roe" + AT + "mail.ru",
    "C:" + chr(92) + "Users" + chr(92) + "janeroe" + chr(92) + "Music",
    "/home/" + "janeroe/.dpc",
    "key sk-" + "a1b2" * 6,
    "heard The Example Band today",
]
FINE = [
    "peer at 192.0.2.7, 192.168.1.20 and 127.0.0.1, resolver 8.8.8.8",
    "write to someone@example.com or git@github.com",
    "C:" + chr(92) + "Users" + chr(92) + "<user>" + chr(92) + ".dpc and /home/user/.dpc",
    "version 1.2.3, a sung Russian track",
]


@pytest.mark.parametrize("line", PRIVATE)
def test_private_data_is_found(line):
    assert hook.findings_in(line, ["example band"])


@pytest.mark.parametrize("line", FINE)
def test_placeholders_and_local_addresses_pass(line):
    assert hook.findings_in(line, ["example band"]) == []


def test_only_added_lines_are_read_and_each_is_named_by_its_line():
    diff = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -3 +3,2 @@\n-old " + PRIVATE[0] + "\n"
            "+first\n+++ second\n")
    assert hook.added_lines(diff) == [("x.py:3", "first"), ("x.py:4", "++ second")]


def test_a_finding_is_reported_masked():
    said = hook.report([("x.py:1", PRIVATE[2])], [])
    assert said and "jane.roe" + AT + "mail.ru" not in said[0] and said[0].startswith("x.py:1: e-mail")


def test_the_message_hook_refuses_a_denylisted_name_and_passes_without_it(tmp_path, monkeypatch):
    deny = tmp_path / "deny.txt"
    deny.write_text("# names\nexample band\n", encoding="utf-8")
    monkeypatch.setenv("DPC_COMMIT_DENYLIST", str(deny))
    msg = tmp_path / "msg"
    msg.write_text("fix: a thing\n\nHeard on The Example Band.\n", encoding="utf-8")
    assert message_hook.main(["x", str(msg)]) == 1
    # Git's own template block (three or more trailing `#` lines) is not stored, so a name
    # there passes; a lone `#` line is stored with -m or -F, so it is checked like the rest.
    msg.write_text("fix: a thing\n\nHeard on a sung track.\n\n# The Example Band\n#\n"
                   "# On branch dev\n", encoding="utf-8")
    assert message_hook.main(["x", str(msg)]) == 0
    msg.write_text("fix: a thing\n\nHeard on a sung track.\n# The Example Band\n", encoding="utf-8")
    assert message_hook.main(["x", str(msg)]) == 1


def test_a_long_body_is_counted_without_its_trailer():
    message = "fix: x\n\n" + "why\n" * 13 + "\nCo-Authored-By: A <a@example.com>\n"
    assert message_hook.body_lines(message) == 13


def test_pre_commit_stops_a_commit_that_adds_private_data(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.name", "t")
    git("config", "user.email", "t@example.com")
    git("config", "core.hooksPath", str(HOOKS))
    (tmp_path / "a.txt").write_text(PRIVATE[0] + "\n", encoding="utf-8")
    git("add", "a.txt")
    refused = git("commit", "-m", "add a")
    assert refused.returncode != 0 and "pre-commit: refused" in refused.stderr
    (tmp_path / "a.txt").write_text("peer at 192.0.2.7\n", encoding="utf-8")
    git("add", "a.txt")
    assert git("commit", "-m", "add a").returncode == 0
