"""Rules: a skill split into single instructions, one found, one removed (SP24 spec §5)."""

import re
from pathlib import Path

import pytest

from kengash_ai.model import UserError
from kengash_ai.ops import rules as R

_LIST_OR_ROW = re.compile(r"^\s*((\d+\.|[-*])\s|\|)")
ROOT = Path(__file__).resolve().parent.parent


def test_numbered_items_and_nested_bullets_are_rules() -> None:
    found = R.rules("1. a\n2. b\n   - c\n   - d\n")
    assert [r.text for r in found] == ["1. a", "2. b", "- c", "- d"]
    assert [r.depth for r in found] == [0, 0, 1, 1]
    assert [r.parent for r in found] == [None, None, 1, 1]
    assert [(r.start, r.end) for r in found] == [(0, 1), (1, 4), (2, 3), (3, 4)]


def test_code_fences_headings_and_frontmatter_hold_no_rules() -> None:
    body = (
        "---\nname: x\n---\n# Title\n\n**Label:**\n**Bold only**\n\n"
        "```\n1. not a rule\nSome sentence. Another one.\n```\n\n"
        "| h1 | h2 |\n|----|----|\n| a | b |\n"
    )
    assert [r.text for r in R.rules(body)] == ["| a | b |"]


def test_prose_splits_into_sentences() -> None:
    found = R.rules("Edit nothing. Read the diff first.")
    assert [r.text for r in found] == ["Edit nothing.", "Read the diff first."]


def test_find_returns_the_deepest_rule() -> None:
    body = "1. outer thing\n   - inner thing\n"
    assert R.find(body, "inner thing") == 1
    assert R.find(body, "outer   thing") == 0


def test_find_refuses_an_ambiguous_phrase() -> None:
    with pytest.raises(UserError) as err:
        R.find("1. keep it small\n2. keep it simple\n", "keep it")
    assert "matches 2 rules: 1. keep it small; 2. keep it simple" in str(err.value)
    with pytest.raises(UserError, match="is in no rule"):
        R.find("1. a\n", "zzz")
    with pytest.raises(UserError, match="is in no rule"):
        R.find("1. a\n", "A")


def test_without_a_parent_drops_its_children_and_nothing_else() -> None:
    body = "# T\n\n1. a\n2. b\n   more b\n   - c\n   - d\n3. e\n\nTail.\n"
    assert R.without(body, 1) == "# T\n\n1. a\n3. e\n\nTail.\n"
    assert R.without(body, 3) == "# T\n\n1. a\n2. b\n   more b\n   - c\n3. e\n\nTail.\n"


def test_without_a_sentence_keeps_the_rest_of_the_paragraph() -> None:
    body = "One. Two. Three.\nFour here.\n"
    assert R.without(body, 1) == "One. Three.\nFour here.\n"
    assert R.without(body, 0) == "Two. Three.\nFour here.\n"
    assert R.without(body, 3) == "One. Two. Three.\n"
    assert R.without("Only one.\n\nNext.\n", 0) == "\nNext.\n"


def test_without_a_table_row_drops_that_row() -> None:
    body = "| h |\n|---|\n| a |\n| b |\n"
    assert R.without(body, 0) == "| h |\n|---|\n| b |\n"


def _skills() -> list[Path]:
    found = sorted((ROOT / "src/kengash_ai/roles").glob("*/SKILL.md"))
    return found + sorted((ROOT / "skills").glob("*/SKILL.md"))


def test_every_packaged_skill_splits() -> None:
    files = _skills()
    assert files
    for path in files:
        body = path.read_text(encoding="utf-8")
        found = R.rules(body)
        assert found, path
        lines = body.split("\n")
        for i, rule in enumerate(found):
            assert len(R.without(body, i)) < len(body), (path, i)
            if _LIST_OR_ROW.match(lines[rule.start]):
                assert R.without(body, i).split("\n") == lines[: rule.start] + lines[rule.end :], (
                    path,
                    i,
                )
            if rule.end - rule.start == 1:
                assert R.find(body, rule.text) == i, (path, i)
