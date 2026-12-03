"""Integration tests for formatting, lists, styles and structured insertion,
against the real lo-mcp extension and the sample document
tests/fixtures/sample.odt (regenerate with tests/fixtures/make_sample_odt.py).

Every test works on a fresh copy of the sample, opened as an existing file.
Style names are looked up through get_styles where the UI language matters,
so the suite passes on an English, Italian or any other LibreOffice UI.

Requires LibreOffice running with the lo-mcp server started; skipped otherwise.
"""

import shutil
from pathlib import Path

import pytest

from lo_mcp import http_client as lo
from lo_mcp import server

pytestmark = pytest.mark.skipif(
    not lo.ping(), reason="lo-mcp extension not reachable; start it in LibreOffice first"
)

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "sample.odt"

# Paragraph layout of sample.odt (body paragraphs, tables excluded).
P_TITLE, P_REVENUE, P_GOALS_HEADING = 0, 1, 2
P_LIST = (3, 4, 5, 6)          # numbered list; 5 is a nested bullet
P_AMBIGUOUS = 7                # "obiettivo" twice (and once more in the table)
P_PLAIN = (8, 9, 10)           # "Primo/Secondo/Terzo punto", not a list
P_STYLE_LIST = (11, 12)        # list using the "Numbering abc" list style
P_CONCLUSIONS, P_LINK = 13, 14


def call(op, **args):
    return lo.call(op, args)


@pytest.fixture
def doc(tmp_path):
    path = tmp_path / "sample.odt"
    shutil.copy(SAMPLE, path)
    doc_id = call("open_document", path=str(path))["doc_id"]
    yield doc_id
    try:
        call("close_document", doc_id=doc_id, force=True)
    except lo.LoMcpError:
        pass  # the test closed it itself


def para(doc, index):
    return call("get_paragraph_format", doc_id=doc, paragraph_index=index)["paragraphs"][0]


def fmt(doc, **target):
    """Uniform format of a single target range (fails if mixed)."""
    ranges = call("get_text_format", doc_id=doc, **target)["ranges"]
    assert len(ranges) == 1, ranges
    assert "format" in ranges[0], f"mixed formatting: {ranges[0]['runs']}"
    return ranges[0]["format"]


def display_name(doc, family, name):
    styles = call("get_styles", doc_id=doc, families=[family])[family]
    return next(s["display_name"] for s in styles if s["name"] == name)


# --------------------------------------------------------------------------
# the fixture itself
# --------------------------------------------------------------------------

def test_sample_document_structure(doc):
    paras = call("get_paragraph_format", doc_id=doc)["paragraphs"]
    assert paras[P_TITLE]["style"] == "Heading 1" and paras[P_TITLE]["outline_level"] == 1
    assert paras[P_TITLE]["list"] is None  # outline numbering is not reported as a list
    assert [paras[i]["list"]["label"] for i in P_LIST] == ["1.", "2.", "◦", "3."]  # level 1 bullets are ◦
    assert paras[5]["list"]["level"] == 1 and paras[5]["list"]["kind"] == "bullet"
    assert all(paras[i]["list"] is None for i in P_PLAIN)
    assert [paras[i]["list"]["list_style"] for i in P_STYLE_LIST] == ["Numbering abc"] * 2
    # pre-existing character formatting survived the save/open round trip
    assert fmt(doc, search="fatturato")["bold"] is True
    assert fmt(doc, search="12%")["color"] == "#C9211E"
    assert fmt(doc, search="sito aziendale")["hyperlink"] == "https://example.com/"


# --------------------------------------------------------------------------
# targeting: search / occurrence / ambiguity / selection
# --------------------------------------------------------------------------

def test_ambiguous_search_changes_nothing_and_lists_matches(doc):
    before = call("get_text_format", doc_id=doc, search="obiettivo")
    result = call("format_text", doc_id=doc, search="obiettivo", bold=True)
    assert result["applied"] is False and result["ambiguous"] is True
    assert result["match_count"] == 3
    m = result["matches"]
    assert [x["occurrence"] for x in m] == [1, 2, 3]
    assert m[0]["paragraph_index"] == P_AMBIGUOUS and "[[obiettivo]]" in m[0]["context"]
    assert m[2]["paragraph_index"] is None and m[2]["cell"] == "A2" and m[2]["table"]
    assert call("get_text_format", doc_id=doc, search="obiettivo") == before


def test_specific_occurrence_only(doc):
    call("format_text", doc_id=doc, search="obiettivo", occurrence=2, bold=True)
    ranges = call("get_text_format", doc_id=doc, search="obiettivo")["ranges"]
    assert [r["format"]["bold"] for r in ranges] == [False, True, False]


def test_specific_occurrence_negative_and_out_of_range(doc):
    call("format_text", doc_id=doc, search="obiettivo", occurrence=-1, italic=True)
    ranges = call("get_text_format", doc_id=doc, search="obiettivo")["ranges"]
    assert [r["format"]["italic"] for r in ranges] == [False, False, True]
    with pytest.raises(lo.LoMcpError, match="out of range"):
        call("format_text", doc_id=doc, search="obiettivo", occurrence=4, italic=True)


def test_all_occurrences(doc):
    result = call("format_text", doc_id=doc, search="punto", occurrence="all", underline=True)
    assert result["range_count"] == 3
    ranges = call("get_text_format", doc_id=doc, search="punto")["ranges"]
    assert all(r["format"]["underline"] == "single" for r in ranges)


def test_no_match_is_an_error(doc):
    with pytest.raises(lo.LoMcpError, match="no match"):
        call("format_text", doc_id=doc, search="inesistente", bold=True)


def test_case_and_whole_word_and_regex(doc):
    assert call("find_text", doc_id=doc, search="OBIETTIVO")["match_count"] == 0
    assert call("find_text", doc_id=doc, search="OBIETTIVO", match_case=False)["match_count"] == 3
    assert call("find_text", doc_id=doc, search="obiettiv", whole_words=True)["match_count"] == 0
    assert call("find_text", doc_id=doc, search=r"(Primo|Terzo) punto", regex=True)["match_count"] == 2


def test_selection_target(doc):
    call("select_text", doc_id=doc, search="cresciuto")
    call("format_text", doc_id=doc, selection=True, strikethrough=True)
    assert fmt(doc, selection=True)["strikethrough"] == "single"
    assert fmt(doc, search="Il ")["strikethrough"] == "none"


def test_empty_selection_is_refused_for_characters_but_fine_for_paragraphs(doc):
    # A freshly opened document has just a caret at the start.
    with pytest.raises(lo.LoMcpError, match="nothing is selected"):
        call("format_text", doc_id=doc, selection=True, bold=True)
    call("format_paragraph", doc_id=doc, selection=True, alignment="center")  # the caret's paragraph
    assert para(doc, P_TITLE)["alignment"] == "center"
    call("select_text", doc_id=doc, search="Primo punto")
    call("format_paragraph", doc_id=doc, selection=True, alignment="right")
    assert para(doc, P_PLAIN[0])["alignment"] == "right"


def test_only_one_target_mode(doc):
    with pytest.raises(lo.LoMcpError, match="only one way"):
        call("format_text", doc_id=doc, search="Primo", paragraph_index=1, bold=True)
    with pytest.raises(lo.LoMcpError, match="say what to target"):
        call("format_text", doc_id=doc, bold=True)


# --------------------------------------------------------------------------
# character formatting
# --------------------------------------------------------------------------

def test_character_attributes_round_trip(doc):
    strong = display_name(doc, "character", "Strong Emphasis")  # localized, e.g. "Enfasi forte"
    call("format_text", doc_id=doc, search="Secondo punto", italic=True, underline="double",
         strikethrough=True, color="#1E6A39", highlight="yellow", font_name="Liberation Sans",
         font_size=14, char_style=strong)
    f = fmt(doc, search="Secondo punto")
    assert f["italic"] is True and f["underline"] == "double" and f["strikethrough"] == "single"
    assert f["color"] == "#1E6A39" and f["highlight"] == "#FFFF00"
    assert f["font_name"] == "Liberation Sans" and f["font_size"] == 14.0
    assert f["char_style"] == "Strong Emphasis" and f["char_style_display"] == strong
    # A hyperlink shows through Writer's "Internet Link" character style,
    # which takes precedence over direct underline/colour by design.
    call("format_text", doc_id=doc, search="Terzo punto", hyperlink="https://example.org/x")
    assert fmt(doc, search="Terzo punto")["hyperlink"] == "https://example.org/x"


def test_superscript_subscript(doc):
    call("format_text", doc_id=doc, search="12", position="superscript")
    assert fmt(doc, search="12")["position"] == "superscript"
    call("format_text", doc_id=doc, search="12", position="subscript")
    assert fmt(doc, search="12")["position"] == "subscript"
    call("format_text", doc_id=doc, search="12", position="normal")
    assert fmt(doc, search="12")["position"] == "normal"


def test_formatting_part_of_a_run_preserves_the_rest(doc):
    # "fatturato" is bold already; italicise only "fattu" and change nothing else.
    call("format_text", doc_id=doc, search="fattu", italic=True)
    runs = call("get_text_format", doc_id=doc, search="fatturato")["ranges"][0]["runs"]
    assert [(r["text"], r["format"]["bold"], r["format"]["italic"]) for r in runs] == [
        ("fattu", True, True), ("rato", True, False)]
    assert fmt(doc, search="12%")["color"] == "#C9211E"  # untouched neighbour
    assert call("get_text", doc_id=doc)["text"].count("fatturato") == 1  # text not rebuilt


def test_turning_attributes_off(doc):
    call("format_text", doc_id=doc, search="fatturato", bold=False)
    assert fmt(doc, search="fatturato")["bold"] is False


def test_clear_direct_formatting_keeps_links_and_char_styles(doc):
    call("format_text", doc_id=doc, search="sito aziendale", bold=True, color="red", font_size=20,
         char_style="Strong Emphasis")
    call("format_text", doc_id=doc, search="sito aziendale", clear_direct_formatting=True)
    f = fmt(doc, search="sito aziendale")
    assert f["font_size"] == 12.0 and f["hyperlink"] == "https://example.com/"
    assert f["char_style"] == "Strong Emphasis"
    # ...which go away only when asked explicitly
    call("format_text", doc_id=doc, search="sito aziendale", hyperlink="", char_style="none")
    f = fmt(doc, search="sito aziendale")
    assert f["hyperlink"] is None and f["char_style"] is None
    assert "sito aziendale" in call("get_text", doc_id=doc)["text"]


def test_highlight_and_color_removal(doc):
    call("format_text", doc_id=doc, search="Terzo", highlight="#00FF00", color="blue")
    call("format_text", doc_id=doc, search="Terzo", highlight="none", color="auto")
    f = fmt(doc, search="Terzo")
    assert f["highlight"] is None and f["color"] is None


def test_invalid_character_arguments_change_nothing(doc):
    before = call("get_text_format", doc_id=doc, search="Primo punto")
    for bad in ({"color": "nope"}, {"underline": "zigzag"}, {"char_style": "Nessuno stile così"}):
        with pytest.raises(lo.LoMcpError):
            call("format_text", doc_id=doc, search="Primo punto", bold=True, **bad)
    assert call("get_text_format", doc_id=doc, search="Primo punto") == before


def test_unknown_style_error_suggests_names(doc):
    with pytest.raises(lo.LoMcpError, match="get_styles"):
        call("format_text", doc_id=doc, search="Primo", char_style="Strong Emphasys")


# --------------------------------------------------------------------------
# paragraph formatting
# --------------------------------------------------------------------------

def test_paragraph_attributes_round_trip(doc):
    call("format_paragraph", doc_id=doc, paragraph_index=P_REVENUE, alignment="justify", indent_left="1.5cm",
         indent_right=0.5, first_line_indent="-0.5cm", space_before="12pt", space_after="6mm",
         line_spacing=1.5)
    p = para(doc, P_REVENUE)
    assert p["alignment"] == "justify"
    # Writer stores lengths in twips internally: allow its rounding.
    assert (p["indent_left"], p["indent_right"], p["first_line_indent"]) == pytest.approx((1.5, 0.5, -0.5), abs=0.005)
    assert p["space_before"] == pytest.approx(0.423, abs=0.002) and p["space_after"] == 0.6
    assert p["line_spacing"] == "150%"
    call("format_paragraph", doc_id=doc, paragraph_index=P_REVENUE, line_spacing="exact 18pt")
    assert para(doc, P_REVENUE)["line_spacing"] == "exact 18.0pt"
    # the text and its character formatting are untouched
    assert fmt(doc, search="fatturato")["bold"] is True


def test_paragraph_range_and_search_targets(doc):
    result = call("format_paragraph", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1],
                  alignment="right")
    assert result["paragraph_indexes"] == list(P_PLAIN)
    call("format_paragraph", doc_id=doc, search="Conclusioni", alignment="center")
    assert para(doc, P_CONCLUSIONS)["alignment"] == "center"
    assert [para(doc, i)["alignment"] for i in P_PLAIN] == ["right"] * 3


def test_paragraph_style_by_localized_name_does_not_touch_the_style(doc):
    heading3 = display_name(doc, "paragraph", "Heading 3")
    before = [s for s in call("get_styles", doc_id=doc, families=["paragraph"])["paragraph"] if s["name"] == "Heading 3"]
    call("format_paragraph", doc_id=doc, paragraph_index=P_PLAIN[0], style=heading3)
    p = para(doc, P_PLAIN[0])
    assert p["style"] == "Heading 3" and p["style_display"] == heading3
    after = [s for s in call("get_styles", doc_id=doc, families=["paragraph"])["paragraph"] if s["name"] == "Heading 3"]
    assert after[0]["user_defined"] == before[0]["user_defined"] and after[0]["in_use"] is True


def test_page_breaks(doc):
    call("format_paragraph", doc_id=doc, paragraph_index=P_CONCLUSIONS, page_break="before")
    assert para(doc, P_CONCLUSIONS)["page_break"] == "before"
    call("format_paragraph", doc_id=doc, paragraph_index=P_CONCLUSIONS, page_break="none")
    assert para(doc, P_CONCLUSIONS)["page_break"] == "none"
    call("format_paragraph", doc_id=doc, paragraph_index=P_LINK, page_break="after")
    assert para(doc, P_LINK)["page_break"] == "after"
    first_page = display_name(doc, "page", "First Page")
    call("format_paragraph", doc_id=doc, paragraph_index=P_CONCLUSIONS, page_style=first_page)
    p = para(doc, P_CONCLUSIONS)
    assert p["page_break"] == "before" and p["page_style"] == "First Page"


def test_paragraph_clear_direct_formatting(doc):
    call("format_paragraph", doc_id=doc, paragraph_index=P_REVENUE, alignment="center", indent_left=2)
    call("format_paragraph", doc_id=doc, paragraph_index=P_REVENUE, clear_direct_formatting=True)
    p = para(doc, P_REVENUE)
    assert p["alignment"] in ("left", "start") and p["indent_left"] == 0.0
    assert p["style"] == "Standard"


def test_set_paragraph_style_accepts_localized_name(doc):
    heading2 = display_name(doc, "paragraph", "Heading 2")
    call("set_paragraph_style", doc_id=doc, style=heading2, paragraph_index=P_PLAIN[1])
    assert call("get_paragraph_style", doc_id=doc, paragraph_index=P_PLAIN[1])["style"] == "Heading 2"


# --------------------------------------------------------------------------
# lists
# --------------------------------------------------------------------------

def labels(doc, indexes):
    return [para(doc, i)["list"]["label"] if para(doc, i)["list"] else None for i in indexes]


def test_convert_paragraphs_to_numbered_list(doc):
    result = call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], kind="number")
    assert [p["label"] for p in result["paragraphs"]] == ["1.", "2.", "3."]  # a new list restarts at 1
    text = call("get_text", doc_id=doc)["text"]
    assert "Primo punto" in text and "1." not in text  # the numbers are not in the text


def test_bullets_and_number_formats(doc):
    call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], kind="bullet")
    assert [para(doc, i)["list"]["kind"] for i in P_PLAIN] == ["bullet"] * 3
    call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], kind="number",
         number_format="I")
    assert labels(doc, P_PLAIN) == ["I.", "II.", "III."]


def test_multilevel_with_level_changes(doc):
    call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], kind="number")
    call("modify_list", doc_id=doc, paragraph_index=P_PLAIN[1], level_delta=1)
    assert [para(doc, i)["list"]["level"] for i in P_PLAIN] == [0, 1, 0]
    assert labels(doc, P_PLAIN) == ["1.", "1.", "2."]
    call("modify_list", doc_id=doc, paragraph_index=P_PLAIN[1], level_delta=-1)
    assert labels(doc, P_PLAIN) == ["1.", "2.", "3."]
    with pytest.raises(lo.LoMcpError):
        call("modify_list", doc_id=doc, paragraph_index=P_PLAIN[1], level=10)


def test_continue_and_restart_numbering(doc):
    call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], continue_previous=True)
    assert labels(doc, P_PLAIN) == ["4.", "5.", "6."]  # continues 1.-3. of the Obiettivi list
    call("modify_list", doc_id=doc, paragraph_index=P_PLAIN[1], restart=True)
    assert labels(doc, P_PLAIN) == ["4.", "1.", "2."]
    call("modify_list", doc_id=doc, paragraph_index=P_PLAIN[1], start_value=10)
    assert labels(doc, P_PLAIN) == ["4.", "10.", "11."]


def test_new_list_with_start_value(doc):
    call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], kind="number",
         start_value=5)
    assert labels(doc, P_PLAIN) == ["5.", "6.", "7."]


def test_apply_existing_list_style_by_localized_name(doc):
    numbering_abc = display_name(doc, "list", "Numbering abc")
    call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], list_style=numbering_abc)
    infos = [para(doc, i)["list"] for i in P_PLAIN]
    assert [i["list_style"] for i in infos] == ["Numbering abc"] * 3
    assert [i["label"] for i in infos] == ["a.", "b.", "c."]  # own list, doesn't continue P_STYLE_LIST
    assert labels(doc, P_STYLE_LIST) == ["a.", "b."]


def test_list_indent_of_direct_list(doc):
    call("modify_list", doc_id=doc, paragraph_index=P_LIST[0], indent="2cm", hanging="0.8cm")
    infos = [para(doc, i)["list"] for i in (P_LIST[0], P_LIST[3])]
    for i in infos:  # every item of the list at that level
        assert (i["indent"], i["hanging"]) == pytest.approx((2.0, 0.8), abs=0.005)
    assert para(doc, P_LIST[2])["list"]["indent"] == pytest.approx(1.905, abs=0.005)  # other level untouched


def test_list_style_is_protected_unless_modify_style(doc):
    with pytest.raises(lo.LoMcpError, match="modify_style"):
        call("modify_list", doc_id=doc, paragraph_index=P_STYLE_LIST[0], number_format="I")
    assert labels(doc, P_STYLE_LIST) == ["a.", "b."]
    call("modify_list", doc_id=doc, paragraph_index=P_STYLE_LIST[0], number_format="I", modify_style=True)
    assert labels(doc, P_STYLE_LIST) == ["I.", "II."]


def test_remove_list_items(doc):
    result = call("remove_list", doc_id=doc, paragraph_index=P_LIST[3])
    assert result["still_in_list"] == []
    p = para(doc, P_LIST[3])
    assert p["list"] is None and p["text"] == "Migliorare la qualità" and p["style"] == "Standard"
    assert labels(doc, P_LIST[:2]) == ["1.", "2."]


def test_remove_list_that_comes_from_the_paragraph_style(doc):
    # A paragraph style that carries a list ("List Bullet"-like): the list
    # must go for these paragraphs only, leaving the style alone.
    call("format_paragraph", doc_id=doc, paragraph_index=P_PLAIN[0], style="Numbering 1")
    if para(doc, P_PLAIN[0])["list"] is None:
        pytest.skip("this LibreOffice version's 'Numbering 1' paragraph style has no list attached")
    call("remove_list", doc_id=doc, paragraph_index=P_PLAIN[0])
    p = para(doc, P_PLAIN[0])
    assert p["list"] is None and p["style"] == "Numbering 1"


def test_modify_list_refuses_non_list_paragraphs(doc):
    with pytest.raises(lo.LoMcpError, match="not list items"):
        call("modify_list", doc_id=doc, paragraph_index=P_PLAIN[0], level_delta=1)


# --------------------------------------------------------------------------
# styles
# --------------------------------------------------------------------------

def test_get_styles_families_and_names(doc):
    styles = call("get_styles", doc_id=doc)
    assert set(styles) == {"paragraph", "character", "page", "list"}
    names = {s["name"] for s in styles["paragraph"]}
    assert {"Standard", "Heading 1", "Heading 2"} <= names
    h1 = next(s for s in styles["paragraph"] if s["name"] == "Heading 1")
    assert h1["display_name"] and h1["in_use"] is True and h1["outline_level"] == 1
    assert "Numbering abc" in {s["name"] for s in styles["list"]}
    used = call("get_styles", doc_id=doc, families=["paragraph"], used_only=True)["paragraph"]
    assert {s["name"] for s in used} >= {"Heading 1", "Heading 2", "Standard"}
    assert all(s["in_use"] for s in used)


def test_style_names_are_case_insensitive_in_either_language(doc):
    display = display_name(doc, "paragraph", "Heading 2")
    for name in ("heading 2", display.upper()):
        call("format_paragraph", doc_id=doc, paragraph_index=P_PLAIN[2], style=name)
        assert para(doc, P_PLAIN[2])["style"] == "Heading 2"


# --------------------------------------------------------------------------
# structured insertion
# --------------------------------------------------------------------------

def test_insert_content_mixed_formatting_and_lists(doc):
    n_before = call("get_paragraph_format", doc_id=doc)["paragraph_count"]
    result = call("insert_content", doc_id=doc, after_paragraph=P_CONCLUSIONS, blocks=[
        {"type": "paragraph", "runs": ["Nuovo ", {"text": "grassetto", "bold": True}, " e ",
                                        {"text": "link", "hyperlink": "https://example.net/"}]},
        {"type": "list", "kind": "number", "items": ["uno", {"text": "due", "items": ["due.a"]}, "tre"]},
        {"type": "heading", "level": 3, "text": "Sezione"},
    ])
    first, last = result["paragraph_range"]
    assert (first, last) == (P_CONCLUSIONS + 1, P_CONCLUSIONS + 6)
    assert call("get_paragraph_format", doc_id=doc)["paragraph_count"] == n_before + 6
    assert para(doc, first)["style"] == "Standard"  # not "Heading 2" inherited from the paragraph above
    assert fmt(doc, search="Nuovo ")["bold"] is False
    assert fmt(doc, search="grassetto")["bold"] is True
    assert fmt(doc, search="link", occurrence=1)["hyperlink"] == "https://example.net/"
    assert labels(doc, range(first + 1, first + 5)) == ["1.", "2.", "1.", "3."]
    assert para(doc, first + 3)["list"]["level"] == 1
    assert para(doc, last)["style"] == "Heading 3" and para(doc, last)["list"] is None
    assert para(doc, last + 1)["text"] == "Dettagli sul sito aziendale."  # following text intact


def test_insert_content_does_not_inherit_from_a_list_or_bold_text(doc):
    # Inserting right after a list item must not produce another list item.
    first = call("insert_content", doc_id=doc, after_paragraph=P_LIST[-1], blocks=["normale"])["paragraph_range"][0]
    assert para(doc, first)["list"] is None
    # ...and text after bold text isn't bold.
    call("format_paragraph", doc_id=doc, paragraph_index=P_PLAIN[0], style="Standard")
    call("format_text", doc_id=doc, paragraph_index=P_PLAIN[0], bold=True)
    first = call("insert_content", doc_id=doc, after_paragraph=P_PLAIN[0], blocks=["dopo"])["paragraph_range"][0]
    assert fmt(doc, paragraph_index=first)["bold"] is False


def test_insert_content_before_paragraph_and_at_end(doc):
    call("insert_content", doc_id=doc, before_paragraph=0, blocks=[{"type": "paragraph", "text": "Prima di tutto"}])
    assert para(doc, 0)["text"] == "Prima di tutto" and para(doc, 1)["text"] == "Relazione trimestrale"
    result = call("insert_content", doc_id=doc, blocks=["In fondo"])
    last = result["paragraph_range"][1]
    assert para(doc, last)["text"] == "In fondo"


def test_insert_content_line_break_page_break_quote_code(doc):
    result = call("insert_content", doc_id=doc, blocks=[
        "riga uno\nriga due",
        {"type": "page_break"},
        {"type": "quote", "text": "citazione"},
        {"type": "code", "text": "a = 1\nb = 2"},
    ])
    first, last = result["paragraph_range"]
    assert last - first == 3
    assert para(doc, first)["text"] == "riga uno\nriga due"  # one paragraph, line break inside
    assert para(doc, first + 1)["page_break"] == "before" and para(doc, first + 1)["style"] == "Quotations"
    assert [para(doc, i)["style"] for i in (first + 2, first + 3)] == ["Preformatted Text"] * 2


def test_insert_content_validates_before_writing(doc):
    before = call("get_text", doc_id=doc)["text"]
    with pytest.raises(lo.LoMcpError, match=r"blocks\[1\]"):
        call("insert_content", doc_id=doc, blocks=["ok", {"type": "paragraph", "runs": [{"text": "x", "color": "??"}]}])
    assert call("get_text", doc_id=doc)["text"] == before


def test_insert_markdown_creates_native_elements(doc):
    result = server.insert_markdown(doc, (
        "## Novità\n\n"
        "Testo con **grassetto**, *corsivo*, `codice` e [un link](https://example.org/md).\n\n"
        "- primo\n- secondo\n  1. sotto\n\n"
        "> una citazione\n"
    ))
    first, last = result["paragraph_range"]
    text = call("get_text", doc_id=doc)["text"]
    for marker in ("##", "**", "`", "](", "- primo", "> "):
        assert marker not in text
    assert para(doc, first)["style"] == "Heading 2"
    assert fmt(doc, search="grassetto")["bold"] is True
    assert fmt(doc, search="corsivo")["italic"] is True
    assert fmt(doc, search="codice")["char_style"] == "Source Text"
    assert fmt(doc, search="un link")["hyperlink"] == "https://example.org/md"
    items = [para(doc, i)["list"] for i in range(first + 2, first + 5)]
    assert [(i["kind"], i["level"]) for i in items] == [("bullet", 0), ("bullet", 0), ("number", 1)]
    assert items[2]["label"] == "1."
    assert para(doc, last)["style"] == "Quotations"


# --------------------------------------------------------------------------
# undo, saving, unsaved documents
# --------------------------------------------------------------------------

def test_each_tool_call_is_one_undo_step(doc):
    before_text = call("get_text", doc_id=doc)["text"]
    before_fmt = call("get_text_format", doc_id=doc, search="punto")
    call("format_text", doc_id=doc, search="punto", occurrence="all", bold=True, color="red")
    call("insert_content", doc_id=doc, blocks=["a", {"type": "list", "items": ["b", "c"]}])
    undone = call("undo", doc_id=doc)["undone"]
    assert undone == ["lo-mcp: insert content"]
    assert call("get_text", doc_id=doc)["text"] == before_text
    assert call("undo", doc_id=doc)["undone"] == ["lo-mcp: format text"]
    assert call("get_text_format", doc_id=doc, search="punto") == before_fmt
    assert call("redo", doc_id=doc, steps=2)["redone"] == ["lo-mcp: format text", "lo-mcp: insert content"]


def test_formatting_and_lists_survive_save_and_reopen(doc, tmp_path):
    call("format_text", doc_id=doc, search="Primo punto", italic=True, highlight="#FFFF00")
    call("set_list", doc_id=doc, paragraph_index=P_PLAIN[0], paragraph_end=P_PLAIN[-1], kind="number",
         number_format="a")
    out = str(tmp_path / "saved.odt")
    call("save_document", doc_id=doc, path=out)
    reopened = call("open_document", path=str(tmp_path / "saved.odt"))["doc_id"]
    assert reopened == doc  # same open document: reused, not loaded twice
    call("close_document", doc_id=doc)
    doc2 = call("open_document", path=out)["doc_id"]
    try:
        assert fmt(doc2, search="Primo punto")["italic"] is True
        assert fmt(doc2, search="Primo punto")["highlight"] == "#FFFF00"
        assert labels(doc2, P_PLAIN) == ["a.", "b.", "c."]
    finally:
        call("close_document", doc_id=doc2, force=True)


def test_unsaved_document_supports_everything():
    doc_id = call("create_document")["doc_id"]
    try:
        call("insert_content", doc_id=doc_id, blocks=[{"type": "heading", "level": 1, "text": "Bozza"},
                                                   {"type": "list", "kind": "number", "items": ["x", "y"]}])
        call("format_text", doc_id=doc_id, search="Bozza", italic=True)
        assert fmt(doc_id, search="Bozza")["italic"] is True
        assert labels(doc_id, (1, 2)) == ["1.", "2."]
        entry = next(d for d in call("list_documents")["documents"] if d["doc_id"] == doc_id)
        assert entry["path"] is None and entry["modified"] is True
    finally:
        call("close_document", doc_id=doc_id, force=True)


def test_active_document_alias(doc):
    active = [d for d in call("list_documents")["documents"] if d["active"]]
    if not active:
        pytest.skip("no document is focused in this LibreOffice instance")
    expected = call("get_text", doc_id=active[0]["doc_id"])["text"]
    assert call("get_text", doc_id="active")["text"] == expected
