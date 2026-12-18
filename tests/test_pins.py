"""The image installs requirements.txt, so its fieldkit pin must be the tag requirements.in names.
`uv pip compile` writes the tag's commit instead; put the tag back by hand."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def pin(name: str) -> str:
    found = re.findall(r"^fieldkit\S* @ \S+@(\S+)$", (ROOT / name).read_text(), re.M)
    assert len(found) == 1, name
    return found[0]


def test_the_lock_file_pins_the_fieldkit_tag_requirements_in_names():
    assert re.fullmatch(r"v\d+\.\d+\.\d+", pin("requirements.in"))
    assert pin("requirements.txt") == pin("requirements.in")
