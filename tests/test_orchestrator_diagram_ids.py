"""Ensure every XML id in orchestrator-loop.svg is unique."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections import Counter

import paths

DIAGRAM_PATH = paths.REPO_ROOT / "orchestrator-loop.svg"
XML_ID_ATTR = "{http://www.w3.org/XML/1998/namespace}id"


def test_diagram_ids_are_unique() -> None:
    tree = ET.parse(DIAGRAM_PATH)
    ids: list[str] = []
    for element in tree.iter():
        for attr in ("id", XML_ID_ATTR):
            value = element.attrib.get(attr)
            if value is not None:
                ids.append(value)

    assert ids, f"{DIAGRAM_PATH} contains no elements with id attributes"
    duplicates = {element_id: count for element_id, count in Counter(ids).items() if count > 1}
    assert not duplicates, f"{DIAGRAM_PATH} contains duplicate id(s): {duplicates}"
