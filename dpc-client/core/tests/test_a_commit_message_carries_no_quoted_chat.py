"""The hook that would have stopped ten commits from carrying somebody's chat.

Mike found his own words in the body of a public commit on 2026-08-28 — in
Russian, profanity included. Ten of the 432 commits on `dev` were like it, the
oldest three weeks old. The rule was written down the same evening; this is the
part that does not depend on anyone remembering it.

The tests are here rather than beside the hook so CI runs them: the hook lives
in `tools/git-hooks/`, which no package imports.
"""
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[3] / "tools" / "git-hooks"
sys.path.insert(0, str(HOOKS))

import commit_msg_check as hook  # noqa: E402


GOOD = """fix(group): the history doors ask the roster

Mike's call, 2026-08-28: take the gate to every door at once. The three
GROUP_HISTORY_* handlers refused nothing before this.
"""


class TestWhatIsRefused:
    def test_a_quoted_russian_line_is_refused(self):
        refusals, _ = hook.check(
            "feat(ui): one control instead of two\n\n"
            "Mike, 2026-08-28: «нахуя там два».\n"
        )
        assert len(refusals) == 1
        assert "line 3" in refusals[0]

    def test_every_offending_line_is_named_not_just_the_first(self):
        refusals, _ = hook.check(
            "docs: something\n\nтекст one\nplain english\nтекст two\n"
        )
        assert len(refusals) == 2

    def test_an_ordinary_english_message_passes(self):
        refusals, warnings = hook.check(GOOD)
        assert refusals == []
        assert warnings == []

    def test_typography_is_not_language(self):
        """Em dashes, guillemets and § are how this repo writes English."""
        refusals, _ = hook.check(
            "docs(adr): keep the evidence — drop what rots\n\n"
            "The rule sits in §3, and the phrase «measured before ordered» is ours.\n"
        )
        assert refusals == []

    def test_git_s_own_commentary_is_not_the_message(self):
        """Git's own template (a trailing block of `#` lines) is not stored, in any language."""
        template = ("\n# Please enter the commit message\n# на русском\n#\n"
                    "# #12 is not a reference here\n# On branch dev\n")
        refusals, _ = hook.check(GOOD + template)
        assert refusals == []
        assert hook.chat_numbers(GOOD + template) == []

    def test_a_hash_line_git_would_store_is_checked(self):
        """With -m or -F git keeps a `#` line; only a block shaped like its template is dropped."""
        refusals, _ = hook.check("fix: thing\n# на русском\n")
        assert len(refusals) == 1
        assert len(hook.chat_numbers("#112: do the thing\n")) == 1
        assert len(hook.chat_numbers("fix: thing\n\n#112 discussion in the body\n")) == 1


class TestABareChatNumberIsRefused:
    """GitHub links `#N` to issue N of the public repository; ours are team chat numbers."""

    def test_a_bare_chat_number_is_refused_in_subject_and_body(self):
        assert len(hook.chat_numbers("fix: Zcode review #109\n\nMike, team chat #47.\n")) == 2

    def test_team_chat_n_and_a_named_issue_pass(self):
        text = ("fix: thing (team chat 109)\n\nFixes #12. See issue #7 and PR #8, pull request #9.\n"
                "Closes #3; resolved #4.\n")
        assert hook.chat_numbers(text) == []

    def test_a_named_reference_with_a_colon_or_a_plural_passes(self):
        assert hook.chat_numbers("fix: x\n\nFixes: #12\nCloses: #13\nSee issues #7 and PRs #8.\n") == []

    def test_a_keyword_earlier_in_the_line_does_not_cover_a_later_number(self):
        assert len(hook.chat_numbers("fix: issue tracker, see #12\n")) == 1

    def test_a_hash_inside_a_word_an_entity_or_a_url_passes(self):
        assert hook.chat_numbers("fix: C# 7, &#38; and https://x.org/a#12 and a##3\n") == []

    def test_the_hook_exits_nonzero_on_a_bare_number(self, tmp_path):
        message = tmp_path / "MSG"
        message.write_text("fix: thing\n\nZcode's review, #440.\n", encoding="utf-8")
        assert hook.main(["commit-msg", str(message)]) == 1
        message.write_text("fix: thing\n\nZcode's review, team chat 440.\n", encoding="utf-8")
        assert hook.main(["commit-msg", str(message)]) == 0


class TestWhatOnlyWarns:
    def test_a_name_beside_a_quotation_warns_but_does_not_refuse(self):
        refusals, warnings = hook.check(
            "fix(x): y\n\nMike, reading the gate: \"why is this comment a poem?\"\n"
        )
        assert refusals == []
        assert len(warnings) == 1

    def test_attribution_without_the_sentence_is_silent(self):
        refusals, warnings = hook.check(
            "fix(x): y\n\nMike's call, 2026-08-28: one control here is enough.\n"
        )
        assert (refusals, warnings) == ([], [])


class TestTheHookItself:
    def test_it_exits_nonzero_on_a_refused_message(self, tmp_path):
        path = tmp_path / "COMMIT_EDITMSG"
        path.write_text("docs: x\n\nпривет\n", encoding="utf-8")
        assert hook.main(["commit-msg", str(path)]) == 1

    def test_it_exits_zero_on_an_acceptable_one(self, tmp_path):
        path = tmp_path / "COMMIT_EDITMSG"
        path.write_text(GOOD, encoding="utf-8")
        assert hook.main(["commit-msg", str(path)]) == 0

    def test_a_missing_argument_is_an_error_not_a_pass(self):
        assert hook.main(["commit-msg"]) == 1


class TestTheWrapperRunsEverywhere:
    """The shell file git actually calls. It sat in the index as 100644 from 2026-08-28 to
    2026-09-05, and git skipped it on every Linux and macOS clone with a one-line hint
    nobody read — the rule held only on Windows. These are the checks that would have said so."""

    WRAPPER = HOOKS / "commit-msg"

    def test_the_wrapper_is_executable_where_git_checks_the_bit(self):
        import os
        import sys
        if sys.platform == "win32":
            pytest.skip("git ignores the mode bit on Windows")
        assert os.access(self.WRAPPER, os.X_OK), (
            "tools/git-hooks/commit-msg is not executable — git skips it silently; "
            "fix with: git update-index --chmod=+x tools/git-hooks/commit-msg")

    def test_the_wrapper_is_a_posix_shell_script_with_lf_endings(self):
        raw = self.WRAPPER.read_bytes()
        assert raw.startswith(b"#!/bin/sh\n")
        assert b"\r" not in raw, "CRLF makes the shebang unreadable on Linux"

    def test_the_wrapper_reaches_the_check_end_to_end(self, tmp_path):
        import shutil
        import subprocess
        sh = shutil.which("sh")
        if not sh:
            pytest.skip("no POSIX shell on this machine")
        refused = tmp_path / "refused"
        refused.write_text("docs: x\n\nпривет\n", encoding="utf-8")
        accepted = tmp_path / "accepted"
        accepted.write_text(GOOD, encoding="utf-8")
        assert subprocess.run([sh, str(self.WRAPPER), str(refused)]).returncode == 1
        assert subprocess.run([sh, str(self.WRAPPER), str(accepted)]).returncode == 0


AT = "@"


class TestASignOffIsNotALeak:
    """CONTRIBUTING.md asks for `git commit -s`, which writes the author's real
    e-mail into the message; the hook must not refuse what the guide asks for."""

    def test_a_signed_off_by_with_a_real_address_passes(self):
        message = GOOD + f"\nSigned-off-by: Alice A <alice{AT}gmail.com>\n"
        assert hook.private_findings(message, []) == []

    def test_a_lowercase_co_authored_by_trailer_passes_too(self):
        message = GOOD + f"\nCo-authored-by: Bob B <bob{AT}gmail.com>\n"
        assert hook.private_findings(message, []) == []

    def test_the_same_address_in_the_body_is_still_refused(self):
        message = GOOD + f"\nwrite to alice{AT}gmail.com for the logs\n"
        assert len(hook.private_findings(message, [])) == 1

    def test_a_trailer_does_not_hide_an_address_after_it_or_a_denylisted_name(self):
        message = GOOD + f"\nSigned-off-by: Alice A <alice{AT}gmail.com> cc carol{AT}gmail.com\n"
        assert len(hook.private_findings(message, [])) == 1
        message = GOOD + f"\nSigned-off-by: Secret Name <alice{AT}gmail.com>\n"
        assert len(hook.private_findings(message, ["Secret Name"])) == 1

    def test_the_hook_accepts_a_signed_off_commit_end_to_end(self, tmp_path):
        path = tmp_path / "msg"
        path.write_text(GOOD + f"\nSigned-off-by: Alice A <alice{AT}gmail.com>\n", encoding="utf-8")
        assert hook.main(["commit-msg", str(path)]) == 0


class TestTheCommittersOwnSignOffPasses:
    """`git commit -s` writes the committer's own name, and a denylist that holds that
    name refused every signed commit (2026-12-15). Exactly the committer's own trailer
    passes; the name anywhere else, another name, or a tail after the address does not
    (Mike's call, team chat 218)."""

    NAME = "Secret Name"
    DENY = ["Secret Name", "Hidden Word"]

    def _findings(self, line, committer=NAME):
        return hook.private_findings(GOOD + "\n" + line + "\n", self.DENY, committer)

    def test_the_committers_exact_sign_off_passes(self):
        assert self._findings(f"Signed-off-by: Secret Name <s{AT}example.org>") == []

    def test_a_co_author_trailer_in_any_key_case_passes_too(self):
        assert self._findings(f"Co-Authored-By: Secret Name <s{AT}example.org>") == []
        assert self._findings(f"co-authored-by: Secret Name <s{AT}example.org>") == []

    def test_the_same_name_in_the_body_is_still_refused(self):
        assert len(self._findings("as Secret Name said in the room")) == 1

    def test_a_tail_after_the_address_is_still_checked(self):
        # The whole line is checked then, the name in front included.
        tail = self._findings(f"Signed-off-by: Secret Name <s{AT}example.org> Hidden Word")
        assert any("Hid***rd" in f for f in tail)
        assert self._findings(f"Signed-off-by: Secret Name <s{AT}example.org> Secret Name")

    def test_another_denylisted_name_in_a_trailer_is_still_refused(self):
        assert len(self._findings(f"Signed-off-by: Hidden Word <h{AT}example.org>")) == 1

    def test_the_name_in_another_case_is_not_the_committers(self):
        assert len(self._findings(f"Signed-off-by: secret name <s{AT}example.org>")) == 1

    def test_without_a_committer_name_nothing_is_excused(self):
        for committer in (None, "", "   "):
            assert len(self._findings(f"Signed-off-by: Secret Name <s{AT}example.org>", committer)) == 1

    def test_a_trailer_without_an_address_is_not_excused(self):
        assert len(self._findings("Signed-off-by: Secret Name")) == 1

    def test_the_hook_reads_the_committer_from_git_end_to_end(self, tmp_path, monkeypatch):
        deny = tmp_path / "deny.txt"
        deny.write_text("Secret Name\n", encoding="utf-8")
        monkeypatch.setenv("DPC_COMMIT_DENYLIST", str(deny))
        monkeypatch.setenv("GIT_COMMITTER_NAME", "Secret Name")
        monkeypatch.setenv("GIT_COMMITTER_EMAIL", f"s{AT}example.org")
        signed = tmp_path / "signed"
        signed.write_text(GOOD + f"\nSigned-off-by: Secret Name <s{AT}example.org>\n", encoding="utf-8")
        assert hook.main(["commit-msg", str(signed)]) == 0
        quoted = tmp_path / "quoted"
        quoted.write_text(GOOD + "\nSecret Name asked for this\n", encoding="utf-8")
        assert hook.main(["commit-msg", str(quoted)]) == 1
        monkeypatch.setenv("GIT_COMMITTER_NAME", "Someone Else")
        assert hook.main(["commit-msg", str(signed)]) == 1
