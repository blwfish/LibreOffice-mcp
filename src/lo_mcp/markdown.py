"""Markdown subset -> insert_content blocks.

Runs in the MCP server (plain Python), not in LibreOffice: it only turns
Markdown into the same structured blocks `insert_content` accepts, so the
document is still built exclusively through native Writer elements —
paragraph styles, character attributes, hyperlinks and real lists. No
Markdown markers end up in the document.

Supported:
  blocks   # .. ###### headings (also Setext === / ---), paragraphs,
           - * + bullet lists and 1. 1) numbered lists (nested by
           indentation), > block quotes, ``` / ~~~ fenced code,
           --- *** ___ horizontal rules, a line with just \\pagebreak or
           \\newpage for a page break
  inline   **bold** __bold__ *italic* _italic_ ***both*** ~~strike~~
           `code` [text](url) <https://autolink> <u>underline</u>
           ^superscript^ ~subscript~, backslash escapes, and a line ending
           in two spaces or a backslash for a line break

Not supported (kept as plain text): tables, images, HTML other than <u>,
reference-style links, footnotes.
"""

import re

_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_HR = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_QUOTE = re.compile(r"^ {0,3}> ?(.*)$")
_BULLET = re.compile(r"^([ \t]*)([-*+])[ \t]+(.*)$")
_ORDERED = re.compile(r"^([ \t]*)(\d{1,9})([.)])[ \t]+(.*)$")
_PAGEBREAK = re.compile(r"^[ \t]*\\(?:pagebreak|newpage)[ \t]*$")

_ESCAPABLE = "\\`*_{}[]()#+-.!~^<>|"
_ESC_BASE = 0xE000  # private-use code points stand in for escaped characters


def _indent_width(s):
    return len(s.expandtabs(4))


def _protect_escapes(text):
    return re.sub(
        r"\\([" + re.escape(_ESCAPABLE) + r"])",
        lambda m: chr(_ESC_BASE + ord(m.group(1))),
        text,
    )


def _restore(text):
    return "".join(
        chr(ord(c) - _ESC_BASE) if _ESC_BASE <= ord(c) < _ESC_BASE + 128 else c for c in text
    )


# Order matters on ties: longer delimiters first.
_INLINE = [
    ("code", re.compile(r"(`+)(.+?)(?<!`)\1(?!`)", re.S)),
    ("link", re.compile(r"\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")),
    ("autolink", re.compile(r"<((?:https?|ftp)://[^>\s]+|mailto:[^>\s]+)>")),
    ("bold_italic", re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*|___(?=\S)(.+?)(?<=\S)___", re.S)),
    ("bold", re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__", re.S)),
    ("strikethrough", re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.S)),
    ("underline", re.compile(r"<u>(.+?)</u>", re.S | re.I)),
    ("italic", re.compile(r"\*(?=\S)(.+?)(?<=\S)\*|(?<![\w])_(?=\S)(.+?)(?<=\S)_(?![\w])", re.S)),
    ("superscript", re.compile(r"\^(?=\S)([^\s^]+?)\^")),
    ("subscript", re.compile(r"(?<!~)~(?=\S)([^\s~]+?)~(?!~)")),
]


def parse_inline(text, base=None):
    """Inline Markdown -> runs ([{"text", ...format}]); "\\n" = line break."""
    return _merge(_inline(_protect_escapes(text), dict(base or {})))


def _inline(text, fmt):
    runs = []
    pos = 0
    while pos < len(text):
        best = None
        for kind, rx in _INLINE:
            m = rx.search(text, pos)
            if m and (best is None or m.start() < best[1].start()):
                best = (kind, m)
        if best is None:
            break
        kind, m = best
        if m.start() > pos:
            runs.append({"text": text[pos:m.start()], **fmt})
        inner = next((g for g in m.groups()[1 if kind == "code" else 0:] if g is not None), "")
        if kind == "code":
            runs.append({"text": _restore(inner.strip(" ") or inner), **fmt, "code": True})
        elif kind == "link":
            runs += _inline(inner, {**fmt, "hyperlink": _restore(m.group(2))})
        elif kind == "autolink":
            runs.append({"text": m.group(1), **fmt, "hyperlink": m.group(1)})
        elif kind == "bold_italic":
            runs += _inline(inner, {**fmt, "bold": True, "italic": True})
        elif kind in ("superscript", "subscript"):
            runs += _inline(inner, {**fmt, "position": kind})
        else:
            runs += _inline(inner, {**fmt, kind: True})
        pos = m.end()
    if pos < len(text):
        runs.append({"text": text[pos:], **fmt})
    for r in runs:
        r["text"] = _restore(r["text"])
    return runs


def _merge(runs):
    out = []
    for r in runs:
        if not r["text"]:
            continue
        if out and {k: v for k, v in out[-1].items() if k != "text"} == {k: v for k, v in r.items() if k != "text"}:
            out[-1]["text"] += r["text"]
        else:
            out.append(dict(r))
    return out


def _join_lines(lines):
    """Paragraph lines -> one string; hard breaks (two trailing spaces or a
    trailing backslash) become "\\n", soft wraps become spaces."""
    parts = []
    for i, line in enumerate(lines):
        last = i == len(lines) - 1
        hard = not last and (line.endswith("  ") or line.endswith("\\"))
        stripped = line.rstrip()
        if hard and stripped.endswith("\\"):
            stripped = stripped[:-1].rstrip()
        parts.append(stripped.strip() if i else stripped.lstrip())
        if not last:
            parts.append("\n" if hard else " ")
    return "".join(parts)


def _is_block_start(line):
    return bool(
        _HEADING.match(line) or _FENCE.match(line) or _HR.match(line) or _QUOTE.match(line)
        or _BULLET.match(line) or _ORDERED.match(line) or _PAGEBREAK.match(line)
    )


def to_blocks(markdown):
    """Markdown text -> list of insert_content blocks."""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        if _PAGEBREAK.match(line):
            blocks.append({"type": "page_break"})
            i += 1
            continue

        m = _FENCE.match(line)
        if m:
            fence = m.group(2)
            body = []
            i += 1
            while i < n and not re.match(r"^ {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*$", lines[i]):
                body.append(lines[i])
                i += 1
            i += 1  # closing fence (or end of input)
            blocks.append({"type": "code", "text": "\n".join(body)})
            continue

        m = _HEADING.match(line)
        if m:
            blocks.append({"type": "heading", "level": len(m.group(1)), "runs": parse_inline(m.group(2) or "")})
            i += 1
            continue

        if _HR.match(line):
            blocks.append({"type": "horizontal_rule"})
            i += 1
            continue

        if _QUOTE.match(line):
            quoted = []
            while i < n and _QUOTE.match(lines[i]):
                quoted.append(_QUOTE.match(lines[i]).group(1))
                i += 1
            # Blank quoted lines separate quote paragraphs.
            para = []
            for q in quoted + [""]:
                if q.strip():
                    para.append(q)
                elif para:
                    blocks.append({"type": "quote", "runs": parse_inline(_join_lines(para))})
                    para = []
            continue

        if _BULLET.match(line) or _ORDERED.match(line):
            i = _parse_list(lines, i, blocks)
            continue

        # Paragraph (possibly a Setext heading).
        para = [line]
        i += 1
        while i < n and lines[i].strip() and not _is_block_start(lines[i]) and not _SETEXT.match(lines[i]):
            para.append(lines[i])
            i += 1
        if i < n and _SETEXT.match(lines[i]) and lines[i].strip():
            level = 1 if lines[i].strip().startswith("=") else 2
            blocks.append({"type": "heading", "level": level, "runs": parse_inline(_join_lines(para))})
            i += 1
            continue
        if i < n and _HR.match(lines[i]) and lines[i].strip().startswith("-") and len(para) >= 1:
            # "text\n---" is a Setext level-2 heading, not a rule.
            blocks.append({"type": "heading", "level": 2, "runs": parse_inline(_join_lines(para))})
            i += 1
            continue
        blocks.append({"type": "paragraph", "runs": parse_inline(_join_lines(para))})
    return blocks


def _list_marker(line):
    m = _BULLET.match(line)
    if m and not _HR.match(line):
        return _indent_width(m.group(1)), "bullet", None, m.group(3)
    m = _ORDERED.match(line)
    if m:
        return _indent_width(m.group(1)), "number", int(m.group(2)), m.group(4)
    return None


def _parse_list(lines, i, blocks):
    """Consume one list (with nested sub-lists) starting at lines[i]."""
    first = _list_marker(lines[i])
    _, kind, start, _ = first
    items = []  # (level, kind, [lines])
    indents = []  # indentation of each open nesting level
    n = len(lines)
    while i < n:
        line = lines[i]
        marker = _list_marker(line)
        if marker:
            indent, ikind, _, text = marker
            # One nesting level per distinctly deeper indentation; a
            # one-column wobble counts as the same level.
            if not indents:
                indents.append(indent)
            elif indent > indents[-1] + 1:
                indents.append(indent)
            else:
                while len(indents) > 1 and indent < indents[-1] - 1:
                    indents.pop()
            level = len(indents) - 1
            if level == 0 and items and ikind != kind:
                break  # a different kind of top-level list starts here
            items.append([level, ikind, [text]])
            i += 1
            continue
        if not line.strip():
            # A blank line continues the list only if another item follows.
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n and _list_marker(lines[j]):
                i = j
                continue
            break
        if items and not _is_block_start(line):
            items[-1][2].append(line)  # continuation of the item's text
            i += 1
            continue
        break

    block = {"type": "list", "kind": kind, "items": []}
    if kind == "number" and start not in (None, 1):
        block["start_value"] = start
    seen_levels = {}
    for level, ikind, text_lines in items:
        item = {"runs": parse_inline(_join_lines(text_lines)), "level": level}
        if ikind != kind and level not in seen_levels:
            item["kind"] = ikind
        seen_levels.setdefault(level, ikind)
        block["items"].append(item)
    blocks.append(block)
    return i
