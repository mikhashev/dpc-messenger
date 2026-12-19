"""An audio.cpp artifact that arrives as a `data:` URI is decoded as Base64 only when its header says `;base64`.

A percent-encoded `data:text/plain,...` payload could happen to be valid Base64 and be decoded as if it were.
"""

import base64

import pytest

from dpc_client_core.music.runner import _artifact_text

TEXT = "X:1\nK:C\nabcd\n"
B64 = base64.b64encode(TEXT.encode()).decode()


@pytest.mark.parametrize("payload", [
    B64,                                            # bare Base64
    f"data:text/plain;base64,{B64}",
    f"data:text/plain;charset=utf-8;base64,{B64}",  # another parameter before it
    f"data:;BASE64,{B64}",                          # the keyword's case
])
def test_base64_in_either_form_is_decoded(payload):
    assert _artifact_text(payload) == TEXT


@pytest.mark.parametrize("payload", [
    f"data:text/plain,{B64}",                       # no ;base64: the bytes after the comma are plain text
    f"data:text/plain;charset=utf-8,{B64}",
    "data:text/plain;base64,",                      # nothing after the comma
    "data:text/plain;base64",                       # no comma at all
    12,
])
def test_a_data_uri_that_does_not_say_base64_is_not_decoded(payload):
    assert _artifact_text(payload) is None
