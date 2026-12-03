"""Offline tests for the Markdown -> insert_content blocks converter."""

import pytest

from lo_mcp.markdown import parse_inline, to_blocks


def test_inline_formats():
    assert parse_inline("a **b** *c* ***d*** ~~e~~ `f` <u>g</u> x^2^ H~2~O") == [
        {"text": "a "}, {"text": "b", "bold": True}, {"text": " "}, {"text": "c", "italic": True},
        {"text": " "}, {"text": "d", "bold": True, "italic": True}, {"text": " "},
        {"text": "e", "strikethrough": True}, {"text": " "}, {"text": "f", "code": True}, {"text": " "},
        {"text": "g", "underline": True}, {"text": " x"}, {"text": "2", "position": "superscript"},
        {"text": " H"}, {"text": "2", "position": "subscript"}, {"text": "O"},
    ]


def test_inline_links():
    assert parse_inline("see [the **site**](https://x.org) or <https://y.org>") == [
        {"text": "see "}, {"text": "the ", "hyperlink": "https://x.org"},
        {"text": "site", "hyperlink": "https://x.org", "bold": True},
        {"text": " or "}, {"text": "https://y.org", "hyperlink": "https://y.org"},
    ]


def test_inline_nesting_and_underscores():
    assert parse_inline("**bold _it_ end**") == [
        {"text": "bold ", "bold": True}, {"text": "it", "bold": True, "italic": True},
        {"text": " end", "bold": True},
    ]
    # Underscores inside words are not emphasis.
    assert parse_inline("snake_case_name and __init__") == [{"text": "snake_case_name and "}, {"text": "init", "bold": True}]


def test_inline_escapes_and_code_is_literal():
    assert parse_inline(r"\*not italic\* and `**raw**`") == [
        {"text": "*not italic* and "}, {"text": "**raw**", "code": True}]


def test_inline_unclosed_markers_stay_text():
    assert parse_inline("2 * 3 = 6 and a ** b") == [{"text": "2 * 3 = 6 and a ** b"}]


def test_headings_paragraphs_and_breaks():
    blocks = to_blocks("# One #\n\nline one\nline two  \nline three\\\nfour\n\nTitle\n=====\nSub\n---\n")
    assert blocks == [
        {"type": "heading", "level": 1, "runs": [{"text": "One"}]},
        {"type": "paragraph", "runs": [{"text": "line one line two\nline three\nfour"}]},
        {"type": "heading", "level": 1, "runs": [{"text": "Title"}]},
        {"type": "heading", "level": 2, "runs": [{"text": "Sub"}]},
    ]


def test_nested_lists_with_mixed_kinds():
    blocks = to_blocks("- a\n- b\n  - b1\n    1. deep\n- c\n")
    assert blocks == [{"type": "list", "kind": "bullet", "items": [
        {"runs": [{"text": "a"}], "level": 0},
        {"runs": [{"text": "b"}], "level": 0},
        {"runs": [{"text": "b1"}], "level": 1},
        {"runs": [{"text": "deep"}], "level": 2, "kind": "number"},
        {"runs": [{"text": "c"}], "level": 0},
    ]}]


def test_ordered_list_start_and_loose_items():
    blocks = to_blocks("3. three\n\n4) four\n   continued\n")
    assert blocks == [{"type": "list", "kind": "number", "start_value": 3, "items": [
        {"runs": [{"text": "three"}], "level": 0},
        {"runs": [{"text": "four continued"}], "level": 0},
    ]}]


def test_bullet_then_numbered_are_two_lists():
    blocks = to_blocks("- a\n1. b\n")
    assert [b["kind"] for b in blocks] == ["bullet", "number"]


def test_quote_code_rule_pagebreak():
    blocks = to_blocks("> q1\n> q1b\n>\n> q2\n\n```py\nx = 1\n  y\n```\n\n***\n\\pagebreak\nend\n")
    assert blocks == [
        {"type": "quote", "runs": [{"text": "q1 q1b"}]},
        {"type": "quote", "runs": [{"text": "q2"}]},
        {"type": "code", "text": "x = 1\n  y"},
        {"type": "horizontal_rule"},
        {"type": "page_break"},
        {"type": "paragraph", "runs": [{"text": "end"}]},
    ]


def test_unclosed_fence_takes_rest():
    assert to_blocks("```\ncode\nmore") == [{"type": "code", "text": "code\nmore"}]


@pytest.mark.parametrize("md", ["", "\n\n  \n"])
def test_empty(md):
    assert to_blocks(md) == []


def test_output_never_contains_markers():
    md = "# H\n\n**b** *i* `c` [l](http://x)\n\n- item **x**\n1. n\n> q\n"
    texts = []
    for block in to_blocks(md):
        for run in block.get("runs", []):
            texts.append(run["text"])
        for item in block.get("items", []):
            texts += [r["text"] for r in item["runs"]]
    joined = "".join(texts)
    for marker in ("#", "**", "`", "](", "- ", "1. ", "> "):
        assert marker not in joined
