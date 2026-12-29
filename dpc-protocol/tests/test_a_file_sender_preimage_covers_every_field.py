"""The signature naming the agent a file is from covers every field, under its own tag (DPTP 1.28)."""

import hashlib

import pytest

from dpc_protocol.message_signing import (
    FILE_SENDER_PREIMAGE_VERSION,
    file_sender_content_hash,
    file_sender_preimage,
    vision_content_hash,
)

NODE = "dpc-node-" + "a" * 32
FIELDS = dict(conversation_id="group-0000000000aa", message_id="m-1", sender_node_id=NODE,
              hash="4" * 64, sender_name="Reviewer", sender_type="agent", agent_owner=NODE, text="the fix")


def test_the_preimage_is_the_tag_then_the_fields_in_order():
    values = [FILE_SENDER_PREIMAGE_VERSION, *FIELDS.values()]
    expected = "".join(f"{len(v.encode())}:{v}" for v in values).encode()
    assert file_sender_preimage(**FIELDS) == expected
    assert expected.startswith(b"19:dptp-file-sender-v1")
    assert file_sender_content_hash(**FIELDS) == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("field", list(FIELDS))
def test_every_field_changes_the_hash(field):
    assert file_sender_content_hash(**dict(FIELDS, **{field: "x"})) != file_sender_content_hash(**FIELDS)


def test_a_boundary_moved_between_fields_changes_the_hash():
    moved = dict(FIELDS, sender_name="Reviewera", sender_type="gent")
    assert file_sender_content_hash(**moved) != file_sender_content_hash(**FIELDS)


def test_it_never_equals_an_image_descriptions_hash_over_the_same_strings():
    assert file_sender_content_hash(**FIELDS) != vision_content_hash(
        conversation_id=FIELDS["conversation_id"], message_id="m-1", sender_node_id=NODE,
        hash=FIELDS["hash"], filename="Reviewer", vision_result="agent")
