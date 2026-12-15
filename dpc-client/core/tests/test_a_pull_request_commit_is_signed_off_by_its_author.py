"""The DCO check: a pull request's commit carries a Signed-off-by naming its author.

The check lives in tools/, which no package imports; the tests are here so CI
runs them.
"""
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[3] / "tools"
sys.path.insert(0, str(TOOLS))

import dco_check  # noqa: E402

AUTHOR = "ada@example.org"
SUBJECT = "fix(chat): a reply stays in its chat\n\nWhy, in a line.\n"


def test_a_signed_off_commit_passes():
    assert dco_check.refusal(AUTHOR, SUBJECT + "\nSigned-off-by: Ada L <ada@example.org>\n") is None


def test_a_commit_without_a_signoff_is_refused():
    assert dco_check.refusal(AUTHOR, SUBJECT) == "no Signed-off-by line"


def test_a_signoff_naming_someone_else_is_refused():
    why = dco_check.refusal(AUTHOR, SUBJECT + "\nSigned-off-by: Bob <bob@example.org>\n")
    assert why and "does not name the author" in why


def test_the_email_is_compared_without_case_and_among_several_signoffs():
    message = (SUBJECT + "\nSigned-off-by: Bob <bob@example.org>\n"
               "Signed-off-by: Ada L <Ada@Example.ORG>\n")
    assert dco_check.refusal("ADA@example.org", message) is None


def test_trailing_spaces_and_crlf_endings_still_count():
    message = SUBJECT.replace("\n", "\r\n") + "\r\nSigned-off-by:  Ada L  <ada@example.org>  \r\n"
    assert dco_check.refusal(AUTHOR, message) is None


def test_the_word_inside_a_sentence_is_not_a_signoff():
    message = SUBJECT + "\nThis was Signed-off-by: Ada L <ada@example.org> in the old commit.\n"
    assert dco_check.refusal(AUTHOR, message) == "no Signed-off-by line"


def test_a_bot_author_is_not_asked():
    assert dco_check.refusal("49699333+dependabot[bot]@users.noreply.github.com", SUBJECT) is None


def test_an_empty_message_is_refused():
    assert dco_check.refusal(AUTHOR, "") == "no Signed-off-by line"


def test_a_signoff_naming_the_committer_passes():
    """DCO 1.1 (b)/(c): the maintainer who cherry-picks with -s signs as committer."""
    message = SUBJECT + "\nSigned-off-by: Maint <maint@example.org>\n"
    assert dco_check.refusal(AUTHOR, message, committer_email="maint@example.org") is None


def test_a_signoff_naming_neither_author_nor_committer_is_refused():
    message = SUBJECT + "\nSigned-off-by: Bob <bob@example.org>\n"
    why = dco_check.refusal(AUTHOR, message, committer_email="maint@example.org")
    assert why and "does not name the author" in why


NOREPLY = "167093944+someone@users.noreply.github.com"
REAL = "Ada L <ada@example.org>"


def test_a_web_editor_commit_signed_with_the_real_address_passes_by_name():
    """GitHub's web editor authors as the noreply address; the person signs with their own."""
    message = SUBJECT + f"\nSigned-off-by: {REAL}\n"
    assert dco_check.refusal(NOREPLY, message, "noreply@github.com", "Ada L") is None


def test_the_name_match_ignores_case_and_extra_spaces():
    message = SUBJECT + "\nSigned-off-by: ada   l <ada@example.org>\n"
    assert dco_check.refusal(NOREPLY, message, "noreply@github.com", "Ada L") is None


def test_a_noreply_author_signed_under_another_name_is_refused():
    message = SUBJECT + "\nSigned-off-by: Bob B <bob@example.org>\n"
    why = dco_check.refusal(NOREPLY, message, "noreply@github.com", "Ada L")
    assert why and "does not name the author" in why


def test_a_name_match_does_not_pass_an_ordinary_author_address():
    """Only the web editor's private address earns the name rule; a real address must match."""
    message = SUBJECT + f"\nSigned-off-by: {REAL}\n"
    why = dco_check.refusal("ada@example.net", message, "ada@example.net", "Ada L")
    assert why and "does not name the author" in why
