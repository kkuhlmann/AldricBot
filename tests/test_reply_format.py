"""Every prompt's example reply must be accepted by the response parser."""

import json
import re
from pathlib import Path

import pytest

from aldricbot.events import _parse_json_response

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("source, count", [
    ("aldricbot/events.py", 3),
    ("aldricbot/chat_handler.py", 2),
    ("daemon.py", 1),
])
def test_prompt_examples_are_parseable(source, count):
    text = (ROOT / source).read_text()
    # Join adjacent string literals so multi-line examples become one string.
    joined = re.sub(r"""['"]\n\s*f?['"]""", "", text)
    examples = re.findall(r"""Example: (.*?)(?:\\n|['"]\s*$)""", joined, re.M)
    assert len(examples) == count
    for example in examples:
        # Undo f-string brace escaping.
        example = example.replace("{{", "{").replace("}}", "}")
        assert _parse_json_response(example) is not None, example
