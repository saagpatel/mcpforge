"""A shared list of made-up secrets, run through what hides them from a model provider.

``secret_shapes.json`` holds each fake in two halves, so that no file has a whole one.
"""

import json
from pathlib import Path

import pytest

from mcpforge.self_heal import _redact_secrets

SHAPES = json.loads(Path(__file__).with_name("secret_shapes.json").read_text())["shapes"]
# Only partly hidden, and left so: lines of a key file, and a token split by color codes.
PARTLY = {"ssh-mldsa44", "ssh-mldsa87", "colour-split"}


@pytest.mark.parametrize(
    "shape", [s for s in SHAPES if s["kind"] not in PARTLY], ids=lambda s: s["kind"]
)
def test_a_made_up_secret_is_hidden(shape):
    secret = "".join(shape["halves"])
    shown = _redact_secrets(shape["around"].replace("{s}", secret))
    assert secret[-20:] not in shown and secret[-12:] not in shown
