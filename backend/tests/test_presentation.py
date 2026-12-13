"""The product document (docs/presentation): every number comes from data.json, every picture exists."""

import importlib.util
import json
import re
import sys

import pytest

from conftest import ROOT_DIR, SCRIPTS_DIR

DOCS = ROOT_DIR / "docs" / "presentation"
HTML = (DOCS / "index.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def build():
    """scripts/build_presentation.py, which needs none of the document's extra libraries until it prints."""
    sys.path.insert(0, str(SCRIPTS_DIR))
    try:
        spec = importlib.util.spec_from_file_location("build_presentation", SCRIPTS_DIR / "build_presentation.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(SCRIPTS_DIR))


def test_no_number_is_typed_into_the_text(build):
    assert build.typed_numbers(HTML) == []
    assert build.typed_numbers('<p>We had <b data-v="x">0</b> fans and 40 clips. C2PA in 3D.</p>') == [
        "line 1: fans and 40 clips. C2PA in 3D."]


def test_every_value_and_every_picture_of_the_document_exists():
    data = json.loads((DOCS / "data.json").read_text(encoding="utf-8"))
    for key in re.findall(r'data-v="([\w.]+)"', HTML):
        value = data
        for part in key.split("."):
            assert part in value, key
            value = value[part]
        assert value not in (None, ""), key
    for shot in re.findall(r'data-shot="([\w-]+)"', HTML):
        assert (DOCS / "shots" / f"{shot}.png").stat().st_size > 5_000, shot


def test_the_presentation_never_uses_the_real_data_folder(build):
    from app import config
    assert build.state.DATA_DIR.resolve() != (config.ROOT_DIR / "data").resolve()
    assert build.state.environment()["AFTERGLOW_DATA_DIR"] == str(build.state.DATA_DIR)
    assert build.state.environment()["AFTERGLOW_SCAN_MODE"] == "mock"
