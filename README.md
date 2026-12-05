# lo-mcp

A stdio MCP server for LibreOffice Writer: create, edit, format and export
Writer documents using Writer's own features — character and paragraph
formatting, real lists, styles — through the UNO API (never by editing ODF
XML). No Calc/Impress yet — add them later if Writer proves useful.

## Why this shape

LibreOffice's own bundled Python interpreter (`LibreOfficePython`, used by
`import uno` for document automation) carries a macOS Launch Constraint —
spawning it as a subprocess from Claude Code's process tree gets SIGKILLed
by macOS (`CODESIGNING 4 Launch Constraint Violation`). Plain `soffice` does
not carry this constraint, but driving Writer interactively needs the `uno`
Python bindings, which only load correctly under LibreOffice's own bundled
interpreter (cross-interpreter `import uno` from an unrelated Python is an
ABI mismatch — observed to hang the process in uninterruptible sleep, not
fail cleanly).

So: a small LibreOffice extension (`extension/`) runs *inside* the
already-running `soffice` process, using LibreOffice's own already-correct
interpreter — no subprocess, no cross-interpreter import. It exposes a
local HTTP server. The MCP server (`src/lo_mcp/`) is a thin, unconstrained
client that talks to it over plain HTTP — same pattern as `freecad-mcp`
connecting to the AICopilot addon running inside FreeCAD.

## Setup

1. Quit LibreOffice completely (⌘Q), then build and install the extension:
   ```bash
   extension/build.sh
   /Applications/LibreOffice.app/Contents/MacOS/unopkg add --force dist/lo-mcp.oxt
   ```
   (or Tools › Extension Manager › Add… and pick `dist/lo-mcp.oxt`).
   Upgrading works the same way; `unopkg list` shows the installed version.
2. Launch (or restart) LibreOffice.
3. The server starts with LibreOffice. The **AI Assistant** menu
   (**Assistente AI** in an Italian UI) turns it on and off — *Connect the
   AI Assistant* / *Disconnect the AI Assistant* — and *Connection Status…*
   says whether it's listening. It uses
   `127.0.0.1:8794` — local-only, only listening while connected.
   No real authentication, but POSTs must carry an `X-Lo-Mcp-Client` header,
   which forces browsers to CORS-preflight cross-origin requests; since the
   server never answers with `Access-Control-Allow-Origin`, that preflight
   fails and a malicious web page can't drive it.
4. Register the MCP server:
   ```bash
   uv sync
   claude mcp add lo-mcp -- uv run --project /Volumes/Files/claude/lo-mcp lo-mcp
   ```

Call `check_connection` first in any session — if LibreOffice isn't running
or the server wasn't started, it says so.

## Tools

| Area | Tools |
|---|---|
| Connection & documents | `check_connection`, `list_documents`, `create_document`, `open_document`, `save_document`, `export_document` (pdf/docx/odt/doc/rtf/txt/html), `close_document` |
| Reading | `get_text`, `find_text`, `get_text_format`, `get_paragraph_format`, `get_paragraph_style`, `get_table_cell`, `get_styles`, `list_styles` |
| Characters | `format_text` |
| Paragraphs | `format_paragraph`, `set_paragraph_style` |
| Lists | `set_list`, `modify_list`, `remove_list` |
| Inserting | `insert_content`, `insert_markdown`, `insert_text`, `find_and_replace` |
| Tables | `list_tables`, `get_table`, `get_table_cell`, `insert_table`, `set_table_cells`, `insert_table_rows`, `delete_table_rows`, `insert_table_columns`, `delete_table_columns`, `modify_table`, `delete_table` |
| Breaks & paragraphs | `remove_breaks`, `delete_paragraphs` |
| Footnotes & endnotes | `list_notes`, `insert_note`, `edit_note`, `delete_notes` |
| Indexes | `list_indexes`, `insert_index`, `modify_index`, `update_indexes`, `delete_index`, `list_index_marks`, `insert_index_mark`, `delete_index_marks` |
| Other | `select_text`, `undo`, `redo` |

Every document tool takes a `doc_id` from `list_documents` /
`create_document` / `open_document`, or `"active"` for the document
focused in LibreOffice. The MCP tool descriptions document each parameter
in detail; this section is the overview.

### Targeting existing text

`format_text`, `get_text_format`, `format_paragraph`,
`get_paragraph_format`, `set_list`, `modify_list`, `remove_list`,
`remove_breaks`, `delete_paragraphs`, `insert_note`, `insert_index_mark`
and `select_text` all take **one** of:

- `search` — literal text (or `regex=true`), case-sensitive unless
  `match_case=false`, optionally `whole_words=true`, plus `occurrence`:
  a 1-based number, a negative number counting from the end, or `"all"`;
- `selection=true` — whatever the user has selected in the Writer window
  (for paragraph tools, a bare caret means "the paragraph it's in");
- `paragraph_index` (+ `paragraph_end`) — 0-based body paragraphs, tables
  excluded, as reported by `get_paragraph_format` and `find_text`.

**Ambiguity is never resolved by guessing.** If a search matches several
places and no `occurrence` is given, editing tools change nothing and
return `applied: false, ambiguous: true` with every match numbered, its
context (`…before [[match]] after…`), `paragraph_index`, or table/cell.
The agent then calls again with the right `occurrence`. Read-only tools
simply return all matches. `find_text` lists matches without changing
anything.

### Character formatting — `format_text` / `get_text_format`

Bold, italic, underline (styles: single, double, dotted, dash, wave, bold),
strikethrough, text colour, highlight, font family and size, superscript /
subscript, hyperlinks, character styles, and `clear_direct_formatting`
(like Format › Clear Direct Formatting: removes manual character
attributes, keeps links and character styles). Only the attributes passed
change; `false` explicitly turns one off; `"auto"` / `"none"` / `""`
remove a colour, highlight, link or character style. Text is never
retyped: properties are set on the existing range, so formatting outside
it — and inside it, for attributes not mentioned — is preserved.
`get_text_format` returns the range as runs of identically formatted text.

### Paragraph formatting — `format_paragraph` / `get_paragraph_format`

Alignment, left/right/first-line indents, space before/after, line
spacing (`1.15`, `"double"`, `"150%"`, `"exact 14pt"`, `"at_least 12pt"`),
paragraph style, page breaks before/after (optionally with a page style),
and `clear_direct_formatting`. Lengths are numbers in cm or strings with
a unit (`"12pt"`, `"1.5cm"`, `"10mm"`, `"0.5in"`). Without a target,
`get_paragraph_format` describes every paragraph — style, outline level,
list membership and label — which is the quickest map of a document.

### Lists — `set_list` / `modify_list` / `remove_list`

Lists are always native Writer lists, set through the paragraphs'
`NumberingRules`, `NumberingStyleName` and `NumberingLevel`. No "-",
"1." or "•" is ever written into the text.

- `set_list` turns paragraphs into a list: `kind` (`bullet` / `number`
  with `number_format` 1, a, A, i, I) creates direct list formatting like
  Writer's toolbar buttons; `list_style` applies a list style already in
  the document; `continue_previous` joins the nearest earlier list so its
  numbering continues. A new list is independent of other lists, even
  ones that use the same list style. `start_value` sets the first number.
- `modify_list` changes `level` / `level_delta` (Tab / Shift+Tab),
  restarts (`restart`, `start_value`) or continues numbering, and changes
  one level's numbering format, bullet, `indent` and `hanging`. For a list
  that uses a *list style* that last group would change the style for the
  whole document, so it's refused unless `modify_style=true`.
- `remove_list` turns items back into normal paragraphs, keeping their
  text and paragraph style.

### Styles — `get_styles`

Paragraph, character, page and list styles, each with `name` (LibreOffice's
internal name, the same in every UI language), `display_name` (what the
user sees, e.g. "Titolo 1" in an Italian UI), `in_use`, `user_defined`,
`parent`, and for paragraph styles `category` / `outline_level`. **Every
tool accepts either name, case-insensitively**, so nothing assumes an
English UI. Unknown names fail with suggestions. Tools only change which
style text uses; styles themselves are modified only by
`modify_list(..., modify_style=true)`.

### Structured content — `insert_content` / `insert_markdown`

`insert_content` inserts blocks — paragraphs (with runs of mixed
formatting), headings 1–10, quotes, code blocks, nested lists (bullet,
numbered, or a list style; per-item levels and kinds), horizontal rules
and page breaks — at the end or `after_paragraph` / `before_paragraph`.
New paragraphs don't inherit the neighbouring paragraph's style, list or
bold text. Everything is validated before anything is written.

`insert_markdown` converts a Markdown subset into the same blocks in the
MCP server (`src/lo_mcp/markdown.py`): headings, paragraphs, hard line
breaks, `**bold**`, `*italic*`, `~~strike~~`, `<u>underline</u>`,
`` `code` `` (Source Text style), `[links](url)`, `^sup^`, `~sub~`,
nested `-`/`1.` lists, `>` quotes, fenced code, `---` rules, and
`\pagebreak`. No Markdown markers end up in the document. Tables and
images are not converted.

### Tables

Native Writer tables, referred to by name (`Tabella1`, or one given with
`name=`) or by 1-based number in reading order from `list_tables`; the
name can be omitted when there's only one. Rows and columns are 0-based
(negative counts from the end); columns may also be given by letter
(`"B"`), and single cells by Writer's names (`A1`, `B2`).

- `insert_table` creates a table at the end or at `after_paragraph` /
  `before_paragraph`, sized by `rows`/`cols` or by `data` (up to 64
  columns). `header=true` gives the first row the Table Heading style and
  repeats it on every page.
- `get_table` returns every cell's text plus any formulas; `list_tables`
  gives size, column letters, position and a preview.
- `set_table_cells` writes cells by name and/or a block of values from a
  `start` cell, keeping their formatting. A value is text, a number
  (stored as a number), `{"formula": "sum <B2:B4>"}`, or `null` to skip.
- `insert_table_rows` / `insert_table_columns` add rows or columns at the
  end or before/after a given one, optionally filled from `data`; new rows
  take their neighbour's format but never the header style.
  `delete_table_rows` / `delete_table_columns` remove them. Adding or
  removing columns isn't possible on tables with merged cells.
- `modify_table` renames a table or changes its header row; `delete_table`
  removes it.

### Paragraph and line breaks — `remove_breaks` / `delete_paragraphs`

`remove_breaks` joins the target's paragraphs into one, exactly like
pressing Delete at the end of each: the first paragraph keeps its style,
list and formatting, and the joined text keeps its character formatting.
A single-paragraph target joins it with the next one. `breaks="line"`
removes manual line breaks (Shift+Enter) instead, keeping paragraphs
apart; `"all"` does both. `separator` is `space` (default — never
doubles an existing space), `none`, `line_break`, or any literal text.
It refuses to join across a table, a section boundary or an index.

`delete_paragraphs` removes whole paragraphs (text and break); the
following paragraph keeps its own formatting. `empty_only=true` with no
target deletes every empty paragraph in the document, skipping (and
reporting) empty ones that hold an image, field, note or page break.

### Footnotes and endnotes

Native Writer notes, numbered by Writer. `insert_note` anchors the mark
after the target text (or `position="before"`), optionally with a custom
`label` such as `*`; `"\n"` in the text starts a new paragraph inside the
note. `list_notes` gives each note its `number` (position among notes of
its kind), displayed `label`, text, context and paragraph; `edit_note`
and `delete_notes` take that number. Note text is also reachable by
`find_text`, `format_text` and `find_and_replace`.

### Indexes

`insert_index` creates a table of contents (`toc`, the default — built
from the headings like Writer's own), or an `alphabetical`, `user`,
`illustrations`, `tables`, `objects` or `bibliography` index, at the end
or at `after_paragraph` / `before_paragraph`. Settings: `title`,
`levels`, `from_outline`, `from_marks`, `from_styles` (`{"1": ["Title"]}`),
`hyperlinks`, `chapter_only`, `protected`, `caption_category`,
`user_index_name`, and the alphabetical options (`combine_entries`,
`case_sensitive`, `alphabetical_separators`, `keys_as_entries`,
`capitalize`); one that doesn't apply to the kind is refused.
`modify_index` changes them and regenerates, `update_indexes` refreshes
one or all (after editing headings or marks), `delete_index` removes one.
Indexes are referred to by name, title or number from `list_indexes`,
which also reports each index's paragraph range and entries. Index
paragraphs are generated, so the text tools refuse to join or delete them.

`insert_index_mark` marks the target text as an index entry (optionally
with its own `entry` text, `key1`/`key2`, `main_entry`, or a `level` for
toc/user marks) without changing the text; `list_index_marks` and
`delete_index_marks` manage them.

### Undo

Each editing tool call is exactly one entry in Writer's Edit › Undo list
(named "lo-mcp: …"), however many UNO calls it took. `undo` / `redo` use
that same stack.

### Threading

Requests arrive on the extension's HTTP thread, but every operation is
handed to LibreOffice's main thread (`com.sun.star.awt.AsyncCallback`) and
runs there, one at a time. On macOS, opening, closing or repainting a
document window from any other thread makes AppKit abort the whole
application. If LibreOffice is stuck in a dialog, a request gives up after
55 seconds with an error.

### Documents opened in the LibreOffice GUI

`list_documents` reflects every Writer document open in the running
LibreOffice instance (via `desktop.getComponents()`), not just the ones
lo-mcp opened or created:

- documents the user opened by hand — including never-saved "Untitled N"
  ones — get a `doc_id` the first time they're listed, and keep it for as
  long as they stay open;
- documents closed in the GUI disappear from the list and their `doc_id`
  stops working (with a clear "has been closed" error);
- each entry carries `doc_id`, `title`, `url`, `path` (`null` if unsaved),
  `modified` and `active` (the document focused in the UI).

`open_document` on a file that's already open reuses that document (same
`doc_id`, `"reused": true`, window brought to front) instead of loading a
second copy.

## Testing

```bash
uv run pytest
```

- `tests/test_document_registry.py`, `tests/test_format_helpers.py`,
  `tests/test_markdown.py` run anywhere: they exercise the document
  registry, value parsers, the block planner and the Markdown converter
  against stand-ins for the UNO modules (`tests/conftest.py`).
- `tests/test_writer_roundtrip.py`, `tests/test_formatting_integration.py`,
  `tests/test_structure_integration.py` and `tests/test_tables_integration.py`
  need LibreOffice running with the server started and skip otherwise.
  The formatting suite works on copies of `tests/fixtures/sample.odt`
  (regenerate with `uv run python tests/fixtures/make_sample_odt.py`) and
  looks localized style names up via `get_styles`, so it passes whatever
  the UI language.

## Extending to Calc/Impress

Add operations to `extension/pythonpath/lo_mcp_extension.py` (new `*Ops`
class or methods, registered in `_OPS`) and matching thin `@mcp.tool()`
wrappers in `src/lo_mcp/server.py`. UNO property helpers (formatting plans,
list rules, style name resolution) live in
`extension/pythonpath/lo_mcp_format.py`. The HTTP/extension plumbing
doesn't change.
