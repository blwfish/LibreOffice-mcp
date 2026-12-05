from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from . import http_client as lo
from .markdown import to_blocks

mcp = FastMCP(
    "lo-mcp",
    instructions="""Drives LibreOffice Writer documents through native Writer features (UNO API).

Workflow: list_documents (or doc_id="active" for the document the user is looking at)
-> inspect with get_text / get_paragraph_format / find_text / get_text_format
-> change with format_text, format_paragraph, set_list / modify_list / remove_list,
insert_content / insert_markdown. Every change is one undoable step in Writer.
Tables: list_tables / get_table, insert_table, set_table_cells, insert_table_rows /
delete_table_rows, insert_table_columns / delete_table_columns, modify_table, delete_table.
Structure: remove_breaks (join paragraphs / drop line breaks), delete_paragraphs,
footnotes/endnotes (list_notes, insert_note, edit_note, delete_notes), indexes
(list_indexes, insert_index, modify_index, update_indexes, delete_index,
insert_index_mark / list_index_marks / delete_index_marks).

Rules of thumb:
- Never type list markers ("- ", "1. ", "•") into the text: use set_list or list blocks.
- Never retype a paragraph to change its formatting: target the existing text.
- Never retype text to join paragraphs or drop empty ones: use remove_breaks / delete_paragraphs.
- Never type note numbers or a table of contents by hand: use insert_note / insert_index.
  Index paragraphs are generated: change them with modify_index, not as text.
- If a search is ambiguous, nothing is changed and the matches come back numbered;
  call again with occurrence=<n> (or "all").
- Style names may be given as shown in the user's UI language or as LibreOffice's
  internal English names; get_styles lists both.
""",
)

# --------------------------------------------------------------------------
# shared parameter types
# --------------------------------------------------------------------------

DocId = Annotated[
    str,
    Field(description='doc_id from list_documents/create_document/open_document, or "active" for the document focused in LibreOffice.'),
]
Search = Annotated[
    str | None,
    Field(description="Target: text to find (literal unless regex=true). Case-sensitive unless match_case=false."),
]
Occurrence = Annotated[
    int | Literal["all"] | None,
    Field(
        description=(
            "Which match of `search` to use: 1-based number (negative counts from the end) or \"all\". "
            "Leave unset first: if several places match, nothing is changed and the numbered matches "
            "(with context and paragraph_index) are returned so you can choose."
        )
    ),
]
Regex = Annotated[bool, Field(description="Treat `search` as an ICU regular expression.")]
MatchCase = Annotated[bool, Field(description="Case-sensitive search (default true).")]
WholeWords = Annotated[bool, Field(description="Match whole words only.")]
Selection = Annotated[
    bool,
    Field(description="Target: the text currently selected by the user in the LibreOffice window (instead of search)."),
]
ParagraphIndex = Annotated[
    int | None,
    Field(description="Target: 0-based body paragraph index (tables excluded; negative counts from the end), as reported by get_paragraph_format / find_text."),
]
ParagraphEnd = Annotated[
    int | None,
    Field(description="With paragraph_index: last paragraph (inclusive) of a range."),
]
Length = Annotated[
    float | str | None,
    Field(description="Number in cm, or a string with unit: '1.5cm', '12pt', '10mm', '0.5in'."),
]


def _args(**kwargs: Any) -> dict:
    """Drop unset (None) arguments; False is meaningful and is kept."""
    return {k: v for k, v in kwargs.items() if v is not None}


def _target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end) -> dict:
    return _args(
        search=search,
        occurrence=occurrence,
        regex=regex or None,
        match_case=None if match_case else False,
        whole_words=whole_words or None,
        selection=selection or None,
        paragraph_index=paragraph_index,
        paragraph_end=paragraph_end,
    )


@mcp.tool()
def check_connection() -> dict:
    """Check whether the lo-mcp LibreOffice extension is reachable.

    Call this first. If not connected, LibreOffice needs to be running with
    the lo-mcp extension's server started (AI Assistant menu > Connect the AI Assistant).
    """
    if lo.ping():
        return {"connected": True}
    return {
        "connected": False,
        "hint": "Launch LibreOffice, then use the AI Assistant menu > Connect the AI Assistant (Italian UI: Assistente AI > Attiva il collegamento con l'assistente).",
    }


@mcp.tool()
def create_document() -> dict:
    """Create a new, blank Writer document. Returns a doc_id for later calls."""
    return lo.call("create_document")


@mcp.tool()
def open_document(path: str) -> dict:
    """Open an existing document from disk. Returns a doc_id.

    If the file is already open in LibreOffice (through lo-mcp or by hand in
    the GUI), that document is reused and brought to front instead of being
    loaded again; the result then has reused=True and the existing doc_id.
    """
    return lo.call("open_document", {"path": path})


@mcp.tool()
def list_documents() -> dict:
    """List all Writer documents open in LibreOffice, including ones opened by hand in the GUI.

    Each entry has doc_id, title (as shown in the window, e.g. "Untitled 1"
    for a never-saved document), url and path (empty/None if unsaved),
    modified, and active (True for the document currently focused in the
    LibreOffice UI). Documents not yet known to lo-mcp get a doc_id here;
    known ones keep theirs. Documents closed in the GUI drop off the list.
    Call this to get a doc_id for a document the user opened themselves.
    """
    return lo.call("list_documents")


@mcp.tool()
def get_text(doc_id: DocId) -> dict:
    """Read the full text content of a Writer document."""
    return lo.call("get_text", {"doc_id": doc_id})


@mcp.tool()
def insert_text(
    doc_id: str,
    text: str,
    break_before: str = "none",
    bold: bool = False,
    italic: bool = False,
    underline: bool = False,
    style: str | None = None,
    char_style: str | None = None,
) -> dict:
    """Append text at the end of a Writer document.

    break_before controls what precedes the text: "none" (default, keeps
    typing in the current paragraph), "line" (soft line break, same
    paragraph), "paragraph" (starts a new paragraph), or "page" (starts a
    new paragraph on a new page).

    bold/italic/underline apply direct character formatting to just the text
    being inserted. style is a paragraph style name (e.g. "Heading 1",
    "Title") applied to the paragraph the text lands in; char_style is a
    character style name (e.g. "Emphasis", "Strong Emphasis") applied to
    just the inserted run. Style names may be internal (English) or as shown
    in the user's UI language; use get_styles to see what's available.

    For anything richer (several paragraphs, mixed formatting, lists) use
    insert_content or insert_markdown instead of several insert_text calls.
    """
    return lo.call(
        "insert_text",
        {
            "doc_id": doc_id,
            "text": text,
            "break_before": break_before,
            "bold": bold,
            "italic": italic,
            "underline": underline,
            "style": style,
            "char_style": char_style,
        },
    )


@mcp.tool()
def set_paragraph_style(doc_id: str, style: str, paragraph_index: int | None = None) -> dict:
    """Apply a paragraph style (e.g. "Heading 1", "Title") to an existing paragraph.

    Defaults to the last paragraph if paragraph_index is omitted. Index is
    0-based (negative indices count from the end, Python-style) and counts
    paragraphs only — tables don't count.
    """
    return lo.call(
        "set_paragraph_style",
        {"doc_id": doc_id, "style": style, "paragraph_index": paragraph_index},
    )


@mcp.tool()
def get_paragraph_style(doc_id: str, paragraph_index: int | None = None) -> dict:
    """Read a paragraph's style name and break type. Defaults to the last paragraph.

    paragraph_index is 0-based; negative indices count from the end, Python-style.
    """
    return lo.call(
        "get_paragraph_style",
        {"doc_id": doc_id, "paragraph_index": paragraph_index},
    )


@mcp.tool()
def list_styles(doc_id: str, family: str = "ParagraphStyles") -> dict:
    """List internal style names of one family (kept for compatibility; prefer get_styles).

    family is one of "ParagraphStyles" (default), "CharacterStyles",
    "PageStyles", "FrameStyles", "NumberingStyles". Use this before calling
    insert_text(style=...)/char_style=.../set_paragraph_style to find valid
    names instead of guessing — built-in style sets vary slightly by
    LibreOffice version and locale, and documents can also define custom
    styles.
    """
    return lo.call("list_styles", {"doc_id": doc_id, "family": family})


@mcp.tool()
def get_table_cell(doc_id: str, cell: str, table_name: str | None = None) -> dict:
    """Read a table cell's text (e.g. cell="A1"). Uses the first table if table_name is omitted."""
    return lo.call(
        "get_table_cell",
        {"doc_id": doc_id, "cell": cell, "table_name": table_name},
    )


@mcp.tool()
def find_and_replace(doc_id: str, search: str, replace: str, regex: bool = False) -> dict:
    """Replace all occurrences of `search` with `replace` in a document. Returns the count replaced."""
    return lo.call(
        "find_and_replace",
        {"doc_id": doc_id, "search": search, "replace": replace, "regex": regex},
    )


@mcp.tool()
def save_document(doc_id: str, path: str | None = None, format: str | None = None) -> dict:
    """Save a document in place (if it already has a location) or to a new path."""
    return lo.call("save_document", {"doc_id": doc_id, "path": path, "format": format})


@mcp.tool()
def export_document(doc_id: str, path: str, format: str | None = None) -> dict:
    """Export a document to `path`. Format is inferred from the extension if omitted.

    Supported formats: odt, pdf, docx, doc, rtf, txt, html.
    """
    return lo.call("export_document", {"doc_id": doc_id, "path": path, "format": format})


@mcp.tool()
def close_document(doc_id: str, force: bool = False) -> dict:
    """Close a document. Refuses if there are unsaved changes unless force=True."""
    return lo.call("close_document", {"doc_id": doc_id, "force": force})


# --------------------------------------------------------------------------
# finding and selecting text
# --------------------------------------------------------------------------


@mcp.tool()
def find_text(
    doc_id: DocId,
    search: str,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    limit: int = 50,
) -> dict:
    """Find all occurrences of text without changing anything.

    Returns numbered matches (occurrence, text, context with the match in
    [[...]], paragraph_index or table/cell). Use it to pick the `occurrence`
    for format_text and the other targeted tools.
    """
    return lo.call("find_text", _args(doc_id=doc_id, search=search, regex=regex or None,
                                      match_case=None if match_case else False,
                                      whole_words=whole_words or None, limit=limit))


@mcp.tool()
def select_text(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
) -> dict:
    """Select text in the LibreOffice window (shows the user what you mean, or sets up selection=true calls)."""
    return lo.call("select_text", {"doc_id": doc_id, **_target(
        search, occurrence, regex, match_case, whole_words, False, paragraph_index, paragraph_end)})


# --------------------------------------------------------------------------
# character formatting
# --------------------------------------------------------------------------


@mcp.tool()
def format_text(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    bold: bool | None = None,
    italic: bool | None = None,
    underline: Annotated[bool | Literal["single", "double", "dotted", "dash", "wave", "bold", "none"] | None,
                         Field(description="true/false or an underline style.")] = None,
    strikethrough: Annotated[bool | Literal["single", "double", "bold", "slash", "x", "none"] | None,
                             Field(description="true/false or a strikethrough style.")] = None,
    color: Annotated[str | None, Field(description="Text colour: '#RRGGBB', '#RGB', a basic name ('red'), or 'auto' to remove the direct colour.")] = None,
    highlight: Annotated[str | None, Field(description="Highlight (background) colour, or 'none' to remove it.")] = None,
    font_name: Annotated[str | None, Field(description="Font family, e.g. 'Liberation Sans'.")] = None,
    font_size: Annotated[float | None, Field(description="Font size in points.")] = None,
    position: Annotated[Literal["normal", "superscript", "subscript"] | None, Field(description="Superscript/subscript, or normal to undo them.")] = None,
    hyperlink: Annotated[str | None, Field(description="URL to link the text to; '' removes the link (the text stays). Linked text is displayed with Writer's 'Internet Link' character style, which overrides direct underline/colour.")] = None,
    char_style: Annotated[str | None, Field(description="Character style (internal or UI-language name, see get_styles); 'none' removes it.")] = None,
    clear_direct_formatting: Annotated[bool, Field(description="First remove direct character formatting (like Format > Clear Direct Formatting); links and character styles are kept. Other arguments are applied afterwards.")] = False,
) -> dict:
    """Change character formatting of EXISTING text, in place (one undo step).

    Choose exactly one target: search (+ occurrence), selection=true (the
    user's selection in LibreOffice) or paragraph_index (+ paragraph_end) for
    whole paragraphs. Only the attributes you pass change; everything else
    (including other formatting of the same text) is preserved. bold=false,
    italic=false etc. explicitly turn an attribute off.

    If search matches several places and occurrence is unset, nothing is
    changed: the result has applied=false, ambiguous=true and numbered
    matches with context — call again with the right occurrence (or "all").
    Don't retype text to format it, and don't use this to make lists
    (use set_list).
    """
    return lo.call("format_text", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
        **_args(bold=bold, italic=italic, underline=underline, strikethrough=strikethrough, color=color,
                highlight=highlight, font_name=font_name, font_size=font_size, position=position,
                hyperlink=hyperlink, char_style=char_style,
                clear_direct_formatting=clear_direct_formatting or None),
    })


@mcp.tool()
def get_text_format(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    limit: int = 20,
) -> dict:
    """Read the character formatting of text: bold, italic, underline, strikethrough,
    color, highlight, font_name, font_size, position, hyperlink, char_style.

    Same targets as format_text, except that an ambiguous search returns every
    match. Each range comes back as `runs` of identically formatted text
    (`paragraph` is the 0-based paragraph within the range); `format` is set
    when the whole range is formatted uniformly.
    """
    return lo.call("get_text_format", {
        "doc_id": doc_id, "limit": limit,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
    })


# --------------------------------------------------------------------------
# paragraph formatting
# --------------------------------------------------------------------------


@mcp.tool()
def format_paragraph(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    style: Annotated[str | None, Field(description="Paragraph style (internal or UI-language name, e.g. 'Heading 2' / 'Titolo 2').")] = None,
    alignment: Literal["left", "center", "right", "justify"] | None = None,
    indent_left: Length = None,
    indent_right: Length = None,
    first_line_indent: Annotated[float | str | None, Field(description="First-line indent (negative = hanging). Number in cm or string with unit.")] = None,
    space_before: Length = None,
    space_after: Length = None,
    line_spacing: Annotated[float | str | None, Field(description="Multiplier (1, 1.15, 1.5, 2), 'single', 'double', '150%', or 'exact 14pt' / 'at_least 12pt' / 'leading 2pt'.")] = None,
    page_break: Annotated[Literal["before", "after", "none"] | None, Field(description="Page break before/after the paragraph, or none to remove one.")] = None,
    page_style: Annotated[str | None, Field(description="Start a new page with this page style before the paragraph.")] = None,
    clear_direct_formatting: Annotated[bool, Field(description="First remove direct paragraph formatting (alignment, indents, spacing...) so the paragraph style shows; style, list and page breaks are kept.")] = False,
) -> dict:
    """Change formatting of whole paragraphs (one undo step).

    Targets: paragraph_index (+ paragraph_end), search (the paragraphs
    containing the matches; ambiguity handled as in format_text), or
    selection=true (paragraphs touched by the user's selection or caret).
    Only what you pass changes. Lengths are cm unless a unit is given.
    The paragraph style itself is never modified — only which style the
    paragraphs use. For headings use style "Heading N".
    """
    return lo.call("format_paragraph", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
        **_args(style=style, alignment=alignment, indent_left=indent_left, indent_right=indent_right,
                first_line_indent=first_line_indent, space_before=space_before, space_after=space_after,
                line_spacing=line_spacing, page_break=page_break, page_style=page_style,
                clear_direct_formatting=clear_direct_formatting or None),
    })


@mcp.tool()
def get_paragraph_format(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    limit: int = 200,
) -> dict:
    """Describe paragraphs: index, text, style (internal + display name), alignment,
    indents/spacing (cm), line_spacing, page_break, outline_level for headings,
    and `list` (null, or level, label as displayed e.g. "2.", list_style,
    kind, number_format, list_id, restart, indent, hanging).

    With no target it lists every body paragraph — the best way to get an
    overview of a document's structure and the paragraph_index values the
    other tools take.
    """
    return lo.call("get_paragraph_format", {
        "doc_id": doc_id, "limit": limit,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
    })


# --------------------------------------------------------------------------
# lists
# --------------------------------------------------------------------------

ListLevel = Annotated[int | None, Field(description="List level, 0 = top level (up to 9).")]
NumberFormat = Annotated[Literal["1", "a", "A", "i", "I"] | None, Field(description="Numbering: 1 2 3, a b c, A B C, i ii iii, I II III.")]


@mcp.tool()
def set_list(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    kind: Annotated[Literal["bullet", "number"] | None, Field(description="Create a new bulleted or numbered list with direct list formatting (like Writer's toolbar buttons).")] = None,
    number_format: NumberFormat = None,
    bullet_char: Annotated[str | None, Field(description="Bullet character for kind='bullet' (default •, ◦, ▪ by level).")] = None,
    list_style: Annotated[str | None, Field(description="Use a list style already in the document (internal or UI name, see get_styles family 'list').")] = None,
    continue_previous: Annotated[bool, Field(description="Join the nearest earlier list so numbering continues from it.")] = False,
    level: ListLevel = None,
    start_value: Annotated[int | None, Field(description="Start numbering at this number.")] = None,
) -> dict:
    """Turn existing paragraphs into a native Writer list (or change which list they belong to).

    Give exactly one of kind, list_style or continue_previous. A new list
    (kind or list_style) starts its own numbering; continue_previous carries
    on from the closest list above. Uses the paragraphs' NumberingRules /
    NumberingStyleName / NumberingLevel — the text is not touched, so never
    add "1." or "-" to it yourself. Returns each paragraph's level and
    displayed label. To add new list items, use insert_content or
    insert_markdown.
    """
    return lo.call("set_list", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
        **_args(kind=kind, number_format=number_format, bullet_char=bullet_char, list_style=list_style,
                continue_previous=continue_previous or None, level=level, start_value=start_value),
    })


@mcp.tool()
def modify_list(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    level: ListLevel = None,
    level_delta: Annotated[int | None, Field(description="Demote (+1, like Tab) or promote (-1, like Shift+Tab) items.")] = None,
    restart: Annotated[bool | None, Field(description="true: numbering restarts at the first targeted item; false: stop restarting there.")] = None,
    start_value: Annotated[int | None, Field(description="Restart numbering at the first targeted item with this number.")] = None,
    continue_previous: Annotated[bool, Field(description="Make the targeted items continue the numbering of the nearest earlier list.")] = False,
    kind: Annotated[Literal["bullet", "number"] | None, Field(description="Switch the list level (rule_level) to bullets or numbers.")] = None,
    number_format: NumberFormat = None,
    bullet_char: Annotated[str | None, Field(description="New bullet character for the level.")] = None,
    indent: Annotated[float | str | None, Field(description="Where the item text starts for the level (cm or string with unit).")] = None,
    hanging: Annotated[float | str | None, Field(description="Room for the bullet/number before the text (cm or string with unit).")] = None,
    rule_level: Annotated[int | None, Field(description="Level whose numbering/indent kind, number_format, bullet_char, indent and hanging change (default: the first targeted item's level).")] = None,
    modify_style: Annotated[bool, Field(description="Required to change numbering/indents when the list uses a list STYLE: that changes the style for every list using it. Only set it if the user asked for that.")] = False,
) -> dict:
    """Change existing list items: level, restart/continue numbering, numbering format, bullets, indents.

    Level changes and restart/continue affect only the targeted items.
    kind/number_format/bullet_char/indent/hanging change one level of the
    list's numbering rules, i.e. every item of that list at that level. For
    a list with direct formatting that's just that list; for a list that
    uses a list style it would alter the style document-wide, so it is
    refused unless modify_style=true.
    """
    return lo.call("modify_list", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
        **_args(level=level, level_delta=level_delta, restart=restart, start_value=start_value,
                continue_previous=continue_previous or None, kind=kind, number_format=number_format,
                bullet_char=bullet_char, indent=indent, hanging=hanging, rule_level=rule_level,
                modify_style=modify_style or None),
    })


@mcp.tool()
def remove_list(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
) -> dict:
    """Turn list items back into normal paragraphs (text and paragraph style unchanged).

    Removing items from the middle splits the list; the items after keep
    their numbering sequence. Non-list paragraphs in the target are ignored.
    """
    return lo.call("remove_list", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
    })


# --------------------------------------------------------------------------
# tables
# --------------------------------------------------------------------------

TableRef = Annotated[
    str | int | None,
    Field(description="Which table: its name (e.g. 'Tabella1', as list_tables shows) or its 1-based number "
                      "in document order. May be omitted when the document has only one table."),
]
CellValue = str | float | int | dict[str, str] | None
TableData = Annotated[
    list[list[CellValue]] | None,
    Field(description='Rows of cell values. A value is text, a number (stored as a number Writer can calculate '
                      'with), {"formula": "sum <B2:B4>"} (Writer formula syntax), or null to leave the cell as it is.'),
]


@mcp.tool()
def list_tables(doc_id: DocId) -> dict:
    """List the document's tables in reading order.

    Each has number, name, rows, columns, column_names (the letters used in
    cell names: A, B, ...), repeat_header / header_rows, after_paragraph
    (index of the body paragraph just before it; -1 = top of the document)
    and a preview of the first rows. Rows and columns are 0-based in the
    other table tools; cell names (A1, B2, ...) are Writer's own.
    """
    return lo.call("list_tables", {"doc_id": doc_id})


@mcp.tool()
def get_table(
    doc_id: DocId,
    table: TableRef = None,
    max_rows: Annotated[int, Field(description="Return at most this many rows.")] = 500,
) -> dict:
    """Read a whole table: `cells` is a list of rows of cell texts (as displayed;
    null for a position covered by a merged cell), plus `formulas` by cell name."""
    return lo.call("get_table", _args(doc_id=doc_id, table=table, max_rows=max_rows))


@mcp.tool()
def insert_table(
    doc_id: DocId,
    rows: Annotated[int | None, Field(description="Number of rows (default: from data).")] = None,
    cols: Annotated[int | None, Field(description="Number of columns, up to 64 (default: from data).")] = None,
    data: TableData = None,
    header: Annotated[bool, Field(description="First row is a header: Table Heading style, repeated on every page.")] = False,
    name: Annotated[str | None, Field(description="Table name (no spaces or dots); default Writer's own (Tabella1, Table1, ...).")] = None,
    after_paragraph: Annotated[int | None, Field(description="Insert after this paragraph (0-based).")] = None,
    before_paragraph: Annotated[int | None, Field(description="Insert before this paragraph (0-based); 0 = top of the document.")] = None,
) -> dict:
    """Create a native Writer table, at the end of the document or at a given paragraph.

    Give rows/cols, or just data (its size sets the table's). Values beyond
    rows/cols are ignored. Returns the table as list_tables describes it.
    One undo step.
    """
    return lo.call("insert_table", _args(doc_id=doc_id, rows=rows, cols=cols, data=data, header=header or None,
                                         name=name, after_paragraph=after_paragraph,
                                         before_paragraph=before_paragraph))


@mcp.tool()
def set_table_cells(
    doc_id: DocId,
    table: TableRef = None,
    cells: Annotated[dict[str, CellValue] | None, Field(
        description='Values by cell name, e.g. {"B2": "testo", "C3": 12, "C5": {"formula": "sum <C2:C4>"}}.')] = None,
    values: TableData = None,
    start: Annotated[str, Field(description="With values: cell where the block's top-left value goes.")] = "A1",
) -> dict:
    """Change the contents of existing cells: individual cells by name, and/or a
    rectangular block of values written from `start`.

    The cells' formatting is kept. Writing outside the table is refused:
    add rows or columns first with insert_table_rows / insert_table_columns.
    """
    return lo.call("set_table_cells", _args(doc_id=doc_id, table=table, cells=cells, values=values,
                                            start=start if values is not None else None))


@mcp.tool()
def insert_table_rows(
    doc_id: DocId,
    table: TableRef = None,
    before_row: Annotated[int | None, Field(description="Insert before this row (0-based; negative from the end).")] = None,
    after_row: Annotated[int | None, Field(description="Insert after this row (0-based; -1 = after the last).")] = None,
    count: Annotated[int | None, Field(description="How many rows (default: len(data), or 1).")] = None,
    data: TableData = None,
) -> dict:
    """Add rows to an existing table - appended at the bottom unless before_row/after_row is given.

    New rows take the format of the neighbouring row (but never the
    header's style), and are filled from data if given (one list per row).
    """
    return lo.call("insert_table_rows", _args(doc_id=doc_id, table=table, before_row=before_row,
                                              after_row=after_row, count=count, data=data))


@mcp.tool()
def delete_table_rows(
    doc_id: DocId,
    row: Annotated[int, Field(description="First row to delete (0-based; negative counts from the end).")],
    table: TableRef = None,
    count: Annotated[int, Field(description="How many consecutive rows.")] = 1,
) -> dict:
    """Delete rows from a table (use delete_table to remove the whole table)."""
    return lo.call("delete_table_rows", _args(doc_id=doc_id, table=table, row=row, count=count))


ColumnRef = int | str


@mcp.tool()
def insert_table_columns(
    doc_id: DocId,
    table: TableRef = None,
    before_column: Annotated[ColumnRef | None, Field(description="Insert before this column: 0-based number or letter ('B').")] = None,
    after_column: Annotated[ColumnRef | None, Field(description="Insert after this column: 0-based number or letter.")] = None,
    count: Annotated[int | None, Field(description="How many columns (default: len(data), or 1).")] = None,
    data: Annotated[list[list[CellValue]] | None, Field(
        description="Values per NEW COLUMN, top to bottom: [[header, row1, row2, ...], ...]. "
                    "Same value types as insert_table.")] = None,
) -> dict:
    """Add columns to an existing table - appended at the right unless before_column/after_column is given.

    The table keeps its width: Writer narrows the columns to make room.
    Not possible on tables with merged or split cells.
    """
    return lo.call("insert_table_columns", _args(doc_id=doc_id, table=table, before_column=before_column,
                                                 after_column=after_column, count=count, data=data))


@mcp.tool()
def delete_table_columns(
    doc_id: DocId,
    column: Annotated[ColumnRef, Field(description="First column to delete: 0-based number (negative from the end) or letter ('B').")],
    table: TableRef = None,
    count: Annotated[int, Field(description="How many consecutive columns.")] = 1,
) -> dict:
    """Delete columns from a table. Not possible on tables with merged or split cells."""
    return lo.call("delete_table_columns", _args(doc_id=doc_id, table=table, column=column, count=count))


@mcp.tool()
def modify_table(
    doc_id: DocId,
    table: TableRef = None,
    name: Annotated[str | None, Field(description="New table name (no spaces or dots).")] = None,
    header: Annotated[bool | None, Field(description="true: first row gets the Table Heading style; false: Table Contents.")] = None,
    repeat_header: Annotated[bool | int | None, Field(
        description="Repeat the first row (true), the first N rows (a number) or none (false) on every page.")] = None,
) -> dict:
    """Rename a table or change its header row. To change contents use set_table_cells; for
    character/paragraph formatting of cell text use format_text / format_paragraph with search."""
    return lo.call("modify_table", _args(doc_id=doc_id, table=table, name=name, header=header,
                                         repeat_header=repeat_header))


@mcp.tool()
def delete_table(doc_id: DocId, table: TableRef = None) -> dict:
    """Delete a whole table and its contents."""
    return lo.call("delete_table", _args(doc_id=doc_id, table=table))


# --------------------------------------------------------------------------
# paragraph and line breaks
# --------------------------------------------------------------------------


@mcp.tool()
def remove_breaks(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    breaks: Annotated[Literal["paragraph", "line", "all"], Field(
        description="'paragraph': join paragraphs (remove Enter breaks); 'line': remove manual line breaks "
                    "(Shift+Enter) inside the paragraphs, keeping them separate; 'all': both.")] = "paragraph",
    separator: Annotated[str | None, Field(
        description="What replaces each removed break: 'space' (default; never doubles an existing space), "
                    "'none', 'line_break' (paragraphs become lines of one paragraph; breaks='paragraph' only), "
                    "or any literal text such as ' / '.")] = None,
) -> dict:
    """Remove paragraph breaks ("a capo") by joining paragraphs, and/or manual line breaks.

    The target's paragraphs are joined into one, like pressing Delete at
    the end of each: the first paragraph keeps its style, list and
    formatting, the text of the others keeps its character formatting.
    A target of a single paragraph joins it with the NEXT one. Typical use:
    text pasted from a PDF with a break at the end of every line ->
    paragraph_index=first, paragraph_end=last.

    Refused (nothing changed) when a table lies between the paragraphs,
    when they are in different sections, or when they belong to an index
    (tables of contents are regenerated: use modify_index). To delete
    whole paragraphs, e.g. empty ones, use delete_paragraphs.
    """
    return lo.call("remove_breaks", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
        **_args(breaks=breaks, separator=separator),
    })


@mcp.tool()
def delete_paragraphs(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    paragraph_end: ParagraphEnd = None,
    empty_only: Annotated[bool, Field(
        description="Only delete the empty (or whitespace-only) paragraphs of the target. With no target: "
                    "every empty paragraph in the document.")] = False,
) -> dict:
    """Delete whole paragraphs - text and paragraph break - e.g. the empty lines of a document.

    The paragraph after the deleted ones keeps its own style and
    formatting. Everything in a deleted paragraph goes with it (notes,
    images anchored to it, index marks). With empty_only=true, empty
    paragraphs that hold an image, field, note or page break are skipped
    and reported in `skipped`. A document or table cell always keeps at
    least one paragraph; paragraphs inside an index are never deleted (use
    delete_index). One undo step.
    """
    return lo.call("delete_paragraphs", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, paragraph_end),
        **_args(empty_only=empty_only or None),
    })


# --------------------------------------------------------------------------
# footnotes and endnotes
# --------------------------------------------------------------------------

NoteKind = Annotated[Literal["footnote", "endnote"], Field(description="Footnote (bottom of the page) or endnote (end of the document).")]


@mcp.tool()
def list_notes(
    doc_id: DocId,
    kind: Annotated[Literal["footnote", "endnote", "all"], Field(description="Which notes to list.")] = "all",
) -> dict:
    """List footnotes and endnotes in document order.

    Each note has `number` (1-based position among notes of its kind - what
    edit_note / delete_notes take), `label` (the mark shown in the text:
    "1", "i", or a custom one like "*"), `custom_label`, `text`, `context`
    (the text around its anchor, mark in [[...]]) and paragraph_index (or
    table/cell). The notes' text is also searchable with find_text and
    can be formatted with format_text.
    """
    return lo.call("list_notes", {"doc_id": doc_id, "kind": kind})


@mcp.tool()
def insert_note(
    doc_id: DocId,
    text: Annotated[str, Field(description='The note\'s text; "\\n" starts a new paragraph inside the note.')],
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    kind: NoteKind = "footnote",
    position: Annotated[Literal["after", "before"], Field(description="Put the note mark after (default) or before the target text.")] = "after",
    label: Annotated[str | None, Field(description="Custom mark instead of automatic numbering, e.g. '*'.")] = None,
) -> dict:
    """Insert a native Writer footnote or endnote anchored at the target text.

    The mark goes right after the matched text (or at the end of the
    paragraph for paragraph_index, or at the caret for selection=true) and
    is numbered automatically. Never type note numbers or "[1]" into the
    text yourself. Returns the new note(s) as list_notes describes them.
    """
    return lo.call("insert_note", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, None),
        **_args(text=text, kind=kind, position=position, label=label),
    })


@mcp.tool()
def edit_note(
    doc_id: DocId,
    number: Annotated[int, Field(description="1-based note number from list_notes (negative counts from the end).")],
    kind: NoteKind = "footnote",
    text: Annotated[str | None, Field(description='New text of the note (replaces it all; "\\n" = new paragraph).')] = None,
    label: Annotated[str | None, Field(description="New custom mark; '' returns to automatic numbering.")] = None,
) -> dict:
    """Change the text and/or the mark of an existing footnote or endnote.

    To change only part of a note's text or its formatting, use
    find_and_replace / format_text instead: they reach note text too.
    """
    return lo.call("edit_note", _args(doc_id=doc_id, number=number, kind=kind, text=text, label=label))


@mcp.tool()
def delete_notes(
    doc_id: DocId,
    numbers: Annotated[list[int] | int | Literal["all"], Field(description="Note number(s) from list_notes, or 'all'.")],
    kind: NoteKind = "footnote",
) -> dict:
    """Delete footnotes or endnotes (the mark in the text and the note itself). The others renumber."""
    return lo.call("delete_notes", {"doc_id": doc_id, "numbers": numbers, "kind": kind})


# --------------------------------------------------------------------------
# indexes: tables of contents, alphabetical indexes, ...
# --------------------------------------------------------------------------

IndexRef = Annotated[
    str | int | None,
    Field(description="Which index: its name or title, or its 1-based number from list_indexes. "
                      "May be omitted when the document has only one."),
]
IndexTitle = Annotated[str | None, Field(description="Heading shown above the index ('' for none).")]
IndexLevels = Annotated[int | None, Field(description="toc/user: how many outline levels to include (1-10).")]
FromOutline = Annotated[bool | None, Field(description="toc: build from the headings (outline). Default true for a new toc.")]
FromMarks = Annotated[bool | None, Field(description="toc/user: include entries added with insert_index_mark.")]
FromStyles = Annotated[
    dict[str, list[str] | str] | None,
    Field(description='toc/user: also include paragraphs with these styles, per level, e.g. {"1": ["Title"], "2": ["Subtitle"]}. '
                      "Replaces the previous mapping; {} turns it off."),
]
Hyperlinks = Annotated[bool | None, Field(description="toc/user/illustrations/tables/objects: entries are clickable links to their target.")]
ChapterOnly = Annotated[bool | None, Field(description="Only the chapter the index is in, instead of the whole document.")]
Protected = Annotated[bool | None, Field(description="Protect the index against manual changes (Writer's default: true).")]
CaptionCategory = Annotated[str | None, Field(description="illustrations/tables: caption category to collect, e.g. 'Figure', 'Illustration', 'Table'.")]
UserIndexName = Annotated[str | None, Field(description="user: name of the user-defined index type.")]
AlphaOption = Annotated[bool | None, Field(description="alphabetical index option.")]


def _index_options(**kw: Any) -> dict:
    return _args(**kw)


@mcp.tool()
def list_indexes(doc_id: DocId) -> dict:
    """List the document's indexes: tables of contents, alphabetical, illustration, table, user indexes, bibliographies.

    Each has number, name, kind, title, its settings (levels, from_outline,
    from_marks, from_styles, hyperlinks, protected, ...), paragraph_range
    (the body paragraphs it occupies - never edit those directly: Writer
    regenerates them) and its current entries.
    """
    return lo.call("list_indexes", {"doc_id": doc_id})


@mcp.tool()
def insert_index(
    doc_id: DocId,
    kind: Annotated[Literal["toc", "alphabetical", "illustrations", "tables", "objects", "user", "bibliography"],
                    Field(description="toc = table of contents (Indice generale); alphabetical = Indice analitico.")] = "toc",
    title: IndexTitle = None,
    after_paragraph: Annotated[int | None, Field(description="Insert after this paragraph (0-based).")] = None,
    before_paragraph: Annotated[int | None, Field(description="Insert before this paragraph (0-based); 0 = top of the document.")] = None,
    levels: IndexLevels = None,
    from_outline: FromOutline = None,
    from_marks: FromMarks = None,
    from_styles: FromStyles = None,
    hyperlinks: Hyperlinks = None,
    chapter_only: ChapterOnly = None,
    protected: Protected = None,
    caption_category: CaptionCategory = None,
    user_index_name: UserIndexName = None,
    combine_entries: AlphaOption = None,
    case_sensitive: AlphaOption = None,
    alphabetical_separators: AlphaOption = None,
    keys_as_entries: AlphaOption = None,
    capitalize: AlphaOption = None,
) -> dict:
    """Insert a native Writer index (Insert > Table of Contents and Index) and fill it.

    Inserted at the end of the document unless after_paragraph /
    before_paragraph is given (a table of contents usually goes at
    before_paragraph=0 or after the title). A toc is built from the
    headings like Writer's own; alphabetical/user indexes collect entries
    added with insert_index_mark. Settings that don't apply to the kind
    are refused. Returns the index as list_indexes describes it.
    """
    return lo.call("insert_index", {"doc_id": doc_id, "kind": kind, **_index_options(
        title=title, after_paragraph=after_paragraph, before_paragraph=before_paragraph, levels=levels,
        from_outline=from_outline, from_marks=from_marks, from_styles=from_styles, hyperlinks=hyperlinks,
        chapter_only=chapter_only, protected=protected, caption_category=caption_category,
        user_index_name=user_index_name, combine_entries=combine_entries, case_sensitive=case_sensitive,
        alphabetical_separators=alphabetical_separators, keys_as_entries=keys_as_entries, capitalize=capitalize)})


@mcp.tool()
def modify_index(
    doc_id: DocId,
    index: IndexRef = None,
    title: IndexTitle = None,
    levels: IndexLevels = None,
    from_outline: FromOutline = None,
    from_marks: FromMarks = None,
    from_styles: FromStyles = None,
    hyperlinks: Hyperlinks = None,
    chapter_only: ChapterOnly = None,
    protected: Protected = None,
    caption_category: CaptionCategory = None,
    user_index_name: UserIndexName = None,
    combine_entries: AlphaOption = None,
    case_sensitive: AlphaOption = None,
    alphabetical_separators: AlphaOption = None,
    keys_as_entries: AlphaOption = None,
    capitalize: AlphaOption = None,
) -> dict:
    """Change an existing index's settings (title, levels, sources, links, ...) and regenerate it.

    Only the settings passed change. This is the way to edit a table of
    contents: its paragraphs are generated, so never edit them as text.
    """
    return lo.call("modify_index", {"doc_id": doc_id, **_index_options(
        index=index, title=title, levels=levels, from_outline=from_outline, from_marks=from_marks,
        from_styles=from_styles, hyperlinks=hyperlinks, chapter_only=chapter_only, protected=protected,
        caption_category=caption_category, user_index_name=user_index_name, combine_entries=combine_entries,
        case_sensitive=case_sensitive, alphabetical_separators=alphabetical_separators,
        keys_as_entries=keys_as_entries, capitalize=capitalize)})


@mcp.tool()
def update_indexes(doc_id: DocId, index: IndexRef = None) -> dict:
    """Regenerate one index or (default) all of them, like Tools > Update > Update All.

    Run it after changing headings, adding/removing index marks, or any
    edit that moves page numbers.
    """
    return lo.call("update_indexes", _args(doc_id=doc_id, index=index))


@mcp.tool()
def delete_index(doc_id: DocId, index: IndexRef = None) -> dict:
    """Delete an index (the whole table of contents / index section). Index marks in the text are kept."""
    return lo.call("delete_index", _args(doc_id=doc_id, index=index))


MarkKind = Annotated[Literal["alphabetical", "toc", "user"], Field(description="Which kind of index the entry feeds.")]


@mcp.tool()
def list_index_marks(
    doc_id: DocId,
    kind: Annotated[Literal["alphabetical", "toc", "user", "all"], Field(description="Which marks to list.")] = "all",
) -> dict:
    """List index entries marked in the text (Insert > Table of Contents and Index > Index Entry).

    Each mark has number (for delete_index_marks), kind, entry (what the
    index shows), text (the marked text, '' for a point mark with its own
    entry), key1/key2, main_entry, level, paragraph_index and context.
    """
    return lo.call("list_index_marks", {"doc_id": doc_id, "kind": kind})


@mcp.tool()
def insert_index_mark(
    doc_id: DocId,
    search: Search = None,
    occurrence: Occurrence = None,
    regex: Regex = False,
    match_case: MatchCase = True,
    whole_words: WholeWords = False,
    selection: Selection = False,
    paragraph_index: ParagraphIndex = None,
    kind: MarkKind = "alphabetical",
    entry: Annotated[str | None, Field(description="Text shown in the index, if different from the target text.")] = None,
    key1: Annotated[str | None, Field(description="alphabetical: first-level key; the entry is listed under it.")] = None,
    key2: Annotated[str | None, Field(description="alphabetical: second-level key (needs key1).")] = None,
    main_entry: Annotated[bool | None, Field(description="alphabetical: main entry (its page number is emphasized).")] = None,
    level: Annotated[int | None, Field(description="toc/user: level of the entry (1-10).")] = None,
    user_index_name: UserIndexName = None,
) -> dict:
    """Mark text as an index entry (for an alphabetical index, a user index, or an extra toc entry).

    The target text is not changed. occurrence='all' marks every match
    (e.g. every occurrence of a term). Run update_indexes afterwards so the
    indexes show the new entries.
    """
    return lo.call("insert_index_mark", {
        "doc_id": doc_id,
        **_target(search, occurrence, regex, match_case, whole_words, selection, paragraph_index, None),
        **_args(kind=kind, entry=entry, key1=key1, key2=key2, main_entry=main_entry, level=level,
                user_index_name=user_index_name),
    })


@mcp.tool()
def delete_index_marks(
    doc_id: DocId,
    numbers: Annotated[list[int] | int | Literal["all"], Field(description="Mark number(s) from list_index_marks (with the same kind), or 'all'.")],
    kind: Annotated[Literal["alphabetical", "toc", "user", "all"], Field(description="Kind filter, as used with list_index_marks.")] = "all",
) -> dict:
    """Remove index entries from the text (the text itself stays). Run update_indexes afterwards."""
    return lo.call("delete_index_marks", {"doc_id": doc_id, "numbers": numbers, "kind": kind})


# --------------------------------------------------------------------------
# styles
# --------------------------------------------------------------------------


@mcp.tool()
def get_styles(
    doc_id: DocId,
    families: Annotated[list[Literal["paragraph", "character", "page", "list"]] | None,
                        Field(description="Which families to return (default: all four).")] = None,
    used_only: Annotated[bool, Field(description="Only styles actually used in the document.")] = False,
) -> dict:
    """List the styles available in a document, grouped as paragraph, character, page and list styles.

    Each style has `name` (LibreOffice's internal name, identical in every
    UI language) and `display_name` (what the user sees, e.g. "Titolo 1" in
    Italian), plus in_use, user_defined, parent, and for paragraph styles
    category/outline_level. Every tool accepts either name; prefer
    display_name when talking to the user. Hidden styles are omitted.
    """
    return lo.call("get_styles", _args(doc_id=doc_id, families=families, used_only=used_only or None))


# --------------------------------------------------------------------------
# structured insertion
# --------------------------------------------------------------------------

Blocks = Annotated[
    list[dict[str, Any] | str],
    Field(description="Content blocks; see the tool description for the schema."),
]
AfterParagraph = Annotated[int | None, Field(description="Insert after this paragraph (0-based) instead of at the end.")]
BeforeParagraph = Annotated[int | None, Field(description="Insert before this paragraph (0-based) instead of at the end.")]


@mcp.tool()
def insert_content(
    doc_id: DocId,
    blocks: Blocks,
    after_paragraph: AfterParagraph = None,
    before_paragraph: BeforeParagraph = None,
) -> dict:
    """Insert structured content as native Writer paragraphs, headings and lists (one undo step).

    Inserted at the end of the document unless after_paragraph/before_paragraph
    is given. Blocks (a plain string is a paragraph):
      {"type":"paragraph", "text"|"runs", "style"?, "alignment"?, "indent_left"?,
       "indent_right"?, "first_line_indent"?, "space_before"?, "space_after"?, "line_spacing"?}
      {"type":"heading", "level":1-10, "text"|"runs", ...same paragraph settings}
      {"type":"quote", "text"|"runs"}                 -> "Quotations" style
      {"type":"code", "text":"multi\nline"}           -> "Preformatted Text", one paragraph per line
      {"type":"list", "kind":"bullet"|"number", "number_format"?, "list_style"?,
       "continue_previous"?, "start_value"?, "style"?,
       "items":[ "text" | {"text"|"runs", "level"?, "kind"?, "number_format"?, "items"?: [...nested]} ]}
      {"type":"horizontal_rule"}, {"type":"page_break"}  (page break before the next block)
    runs: [ "plain" | {"text", "bold"?, "italic"?, "underline"?, "strikethrough"?, "color"?,
            "highlight"?, "font_name"?, "font_size"?, "position"?, "hyperlink"?, "char_style"?,
            "code"?: true (Source Text style)} ]
    "\n" inside text is a line break within the paragraph; use separate
    blocks for separate paragraphs. Lists are real Writer lists (nested
    "items" go one level deeper) — never put "-" or "1." in item text.
    Everything is validated before anything is written. Returns
    paragraph_range, the indexes of the new paragraphs.
    """
    return lo.call("insert_content", _args(doc_id=doc_id, blocks=blocks,
                                           after_paragraph=after_paragraph, before_paragraph=before_paragraph))


@mcp.tool()
def insert_markdown(
    doc_id: DocId,
    markdown: str,
    after_paragraph: AfterParagraph = None,
    before_paragraph: BeforeParagraph = None,
) -> dict:
    """Insert Markdown as native Writer formatting — no Markdown markers end up in the document.

    Supported: # headings (and === / --- underlines), paragraphs, **bold**,
    *italic*, ***both***, ~~strike~~, <u>underline</u>, `code`, [links](url),
    <https://autolinks>, ^super^, ~sub~, hard line breaks (two trailing
    spaces or a backslash), - * + bullet and 1. numbered lists (nested by
    indentation, start number kept), > quotes, ``` fenced code, --- rules,
    and a line with \\pagebreak for a page break. Tables and images are not
    converted (they stay as plain text). One undo step. Use insert_content
    when you need styles, colours, fonts or other settings Markdown can't express.
    """
    blocks = to_blocks(markdown)
    if not blocks:
        raise ValueError("the markdown contains no content")
    result = lo.call("insert_content", _args(doc_id=doc_id, blocks=blocks,
                                             after_paragraph=after_paragraph, before_paragraph=before_paragraph))
    result["block_count"] = len(blocks)
    return result



@mcp.tool()
def undo(doc_id: DocId, steps: int = 1) -> dict:
    """Undo the last change(s) in a document, exactly like Edit > Undo in Writer.

    Each lo-mcp editing tool call is a single undo step (named "lo-mcp: ..."),
    so steps=1 reverts one whole tool call. Returns the titles undone and
    what would be undone next. Edits the user made by hand are on the same
    undo stack — check `undone` and next_undo before undoing more.
    """
    return lo.call("undo", {"doc_id": doc_id, "steps": steps})


@mcp.tool()
def redo(doc_id: DocId, steps: int = 1) -> dict:
    """Redo changes previously reverted with undo (Edit > Redo)."""
    return lo.call("redo", {"doc_id": doc_id, "steps": steps})


def main():
    mcp.run()
