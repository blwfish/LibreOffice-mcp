"""Offline unit tests for lo_mcp_format: value parsers, plan building and
insert_content block validation. No LibreOffice needed (see conftest.py)."""

import pytest


class FakeStyles:
    """StyleNames stand-in: programmatic name -> localized display name."""

    TABLES = {
        "ParagraphStyles": {
            "Standard": "Stile del paragrafo predefinito",
            "Heading 1": "Titolo 1",
            "Heading 2": "Titolo 2",
            "Quotations": "Citazioni",
            "Preformatted Text": "Testo preformattato",
            "Horizontal Line": "Linea orizzontale",
        },
        "CharacterStyles": {"Strong Emphasis": "Enfasi forte", "Source Text": "Testo sorgente"},
        "NumberingStyles": {"Numbering 123": "Numerazione 123", "List 1": "Punto •"},
        "PageStyles": {"Standard": "Stile di pagina predefinito", "First Page": "Prima pagina"},
    }

    def resolve(self, family, name):
        table = self.TABLES[family]
        if name in table:
            return name
        for prog, disp in table.items():
            if name.casefold() in (prog.casefold(), disp.casefold()):
                return prog
        raise ValueError(f"no style {name!r}")

    def exists(self, family, name):
        return name in self.TABLES[family]


@pytest.fixture
def styles():
    return FakeStyles()


def _ops(plan):
    return {op[1]: (op[0], op[2] if op[0] == "set" else None) for op in plan}


# ---- parsers ---------------------------------------------------------------

@pytest.mark.parametrize("value,hmm", [
    (1, 1000), (1.5, 1500), ("2cm", 2000), ("10mm", 1000), ("1in", 2540),
    ("72pt", 2540), ("0,5cm", 500), (" 3 mm ", 300), ("-0.5cm", -500), ("1.2", 1200),
])
def test_parse_length(lof, value, hmm):
    assert lof.parse_length(value) == hmm


@pytest.mark.parametrize("bad", ["", "abc", "1 km", True, "1cm2"])
def test_parse_length_rejects(lof, bad):
    with pytest.raises(ValueError):
        lof.parse_length(bad)


@pytest.mark.parametrize("value,expected", [
    ("#FF0000", 0xFF0000), ("ff0000", 0xFF0000), ("#f00", 0xFF0000), ("red", 0xFF0000),
    ("Yellow", 0xFFFF00), ("auto", None), ("none", None),
])
def test_parse_color(lof, value, expected):
    assert lof.parse_color(value) == expected


def test_parse_color_rejects(lof):
    with pytest.raises(ValueError):
        lof.parse_color("#12345")


def test_color_to_hex(lof):
    assert lof.color_to_hex(0xC9211E) == "#C9211E"
    assert lof.color_to_hex(-1) is None  # COL_AUTO
    assert lof.color_to_hex(None) is None


@pytest.mark.parametrize("value,expected", [
    (1, (0, 100)), (1.15, (0, 115)), ("double", (0, 200)), ("150%", (0, 150)), ("1.5", (0, 150)),
    ("exact 14pt", (3, 494)), ("at_least 0.5cm", (1, 500)), ("leading 2pt", (2, 71)),
])
def test_parse_line_spacing(lof, value, expected):
    assert lof.parse_line_spacing(value) == expected


@pytest.mark.parametrize("bad", [0, 20, "triple", "exact", True])
def test_parse_line_spacing_rejects(lof, bad):
    with pytest.raises(ValueError):
        lof.parse_line_spacing(bad)


def test_format_line_spacing_round_trips(lof):
    import types
    for text in ("150%", "exact 14.0pt", "at_least 12.0pt"):
        mode, height = lof.parse_line_spacing(text)
        assert lof.format_line_spacing(types.SimpleNamespace(Mode=mode, Height=height)) == text


# ---- character plans ---------------------------------------------------------

def test_char_plan_sets_only_requested_attributes(lof, styles):
    ops = _ops(lof.char_plan({"bold": True, "color": "#00FF00"}, styles))
    assert ops["CharWeight"] == ("set", 150.0)
    assert ops["CharColor"] == ("set", 0x00FF00)
    assert "CharPosture" not in ops and "CharUnderline" not in ops


def test_char_plan_false_turns_attribute_off(lof, styles):
    ops = _ops(lof.char_plan({"bold": False, "italic": False, "underline": False}, styles))
    assert ops["CharWeight"] == ("set", 100.0)
    assert ops["CharPosture"][1].value == "NONE"
    assert ops["CharUnderline"] == ("set", 0)


def test_char_plan_styles_and_resets(lof, styles):
    ops = _ops(lof.char_plan({"underline": "double", "strikethrough": True, "color": "auto",
                              "highlight": "none", "position": "normal", "hyperlink": "",
                              "char_style": "Enfasi forte"}, styles))
    assert ops["CharUnderline"] == ("set", 2)
    assert ops["CharStrikeout"] == ("set", 1)
    assert ops["CharColor"][0] == "reset"
    assert ops["CharBackColor"][0] == "reset"
    assert ops["CharEscapement"][0] == "reset"
    assert ops["HyperLinkURL"][0] == "reset"
    assert ops["CharStyleName"] == ("set", "Strong Emphasis")  # localized name resolved


def test_char_plan_superscript(lof, styles):
    ops = _ops(lof.char_plan({"position": "superscript"}, styles))
    assert ops["CharEscapement"] == ("set", 33)
    assert ops["CharEscapementHeight"] == ("set", 58)


def test_char_plan_clear_keeps_links_and_char_styles(lof, styles):
    names = {op[1] for op in lof.char_plan({}, styles, clear=True)}
    assert {"CharWeight", "CharColor", "CharHeight", "CharBackColor"} <= names
    assert "HyperLinkURL" not in names and "CharStyleName" not in names


@pytest.mark.parametrize("fmt", [
    {"underline": "zigzag"}, {"color": "nope"}, {"font_size": 0}, {"position": "up"},
    {"char_style": "No Such Style"}, {"font_name": "  "}, {"blink": True},
])
def test_char_plan_rejects_bad_values(lof, styles, fmt):
    with pytest.raises(ValueError):
        lof.char_plan(fmt, styles)


# ---- paragraph plans ----------------------------------------------------------

def test_para_plan(lof, styles):
    ops = _ops(lof.para_plan({"style": "Titolo 2", "alignment": "justify", "indent_left": "1cm",
                              "first_line_indent": -0.5, "space_after": "6pt", "line_spacing": "double",
                              "page_break": "before", "page_style": "Prima pagina"}, styles))
    assert ops["ParaStyleName"] == ("set", "Heading 2")
    assert ops["ParaAdjust"][1].value == "BLOCK"
    assert ops["ParaLeftMargin"] == ("set", 1000)
    assert ops["ParaFirstLineIndent"] == ("set", -500)
    assert ops["ParaBottomMargin"] == ("set", 212)
    assert (ops["ParaLineSpacing"][1].Mode, ops["ParaLineSpacing"][1].Height) == (0, 200)
    assert ops["BreakType"][1].value == "PAGE_BEFORE"
    assert ops["PageDescName"] == ("set", "First Page")


def test_para_plan_page_break_none_removes_page_style(lof, styles):
    ops = _ops(lof.para_plan({"page_break": "none"}, styles))
    assert ops["BreakType"][1].value == "NONE"
    assert ops["PageDescName"][0] == "reset"


@pytest.mark.parametrize("fmt", [
    {"alignment": "middle"}, {"space_before": "-1cm"}, {"page_break": "sometimes"},
    {"page_break": "after", "page_style": "First Page"}, {"style": "Heading 99"},
])
def test_para_plan_rejects(lof, styles, fmt):
    with pytest.raises(ValueError):
        lof.para_plan(fmt, styles)


def test_list_level_props(lof):
    assert lof.level_props_for("number", "a")["NumberingType"] == lof.NT_LOWER_LETTER
    assert lof.level_props_for("number", "I")["Suffix"] == "."
    bullet = lof.level_props_for("bullet", level=1)
    assert bullet["NumberingType"] == lof.NT_CHAR_SPECIAL and bullet["BulletChar"] == "◦"
    with pytest.raises(ValueError):
        lof.level_props_for("number", "x")
    with pytest.raises(ValueError):
        lof.level_props_for("roman")


# ---- insert_content planning ------------------------------------------------------

def test_plan_blocks_paragraph_heading_quote_code(lof, styles):
    specs, lists = lof.plan_blocks([
        {"type": "heading", "level": 2, "text": "Title"},
        "plain string paragraph",
        {"type": "paragraph", "runs": ["a ", {"text": "b", "bold": True}], "alignment": "center"},
        {"type": "quote", "text": "q"},
        {"type": "code", "text": "x = 1\n\ny = 2\n"},
        {"type": "page_break"},
        {"type": "horizontal_rule"},
    ], styles)
    assert lists == []
    style_of = [_ops(s["para_plan"])["ParaStyleName"][1] for s in specs]
    assert style_of == ["Heading 2", "Standard", "Standard", "Quotations",
                        "Preformatted Text", "Preformatted Text", "Preformatted Text", "Horizontal Line"]
    assert [r[0] for r in specs[2]["runs"]] == ["a ", "b"]
    assert _ops(specs[2]["runs"][1][1])["CharWeight"] == ("set", 150.0)
    assert specs[2]["runs"][0][1] == []  # unformatted run: no plan
    assert [s["runs"] for s in specs[4:7]] == [[("x = 1", [])], [], [("y = 2", [])]]
    assert specs[-1]["page_break"] is True and not any(s["page_break"] for s in specs[:-1])


def test_plan_blocks_nested_list(lof, styles):
    specs, lists = lof.plan_blocks([
        {"type": "list", "kind": "number", "number_format": "1", "start_value": 3, "items": [
            "one",
            {"text": "two", "items": [{"text": "two.a", "kind": "bullet"}, "two.b"]},
            {"runs": [{"text": "three", "italic": True}]},
        ]},
    ], styles)
    assert [(s["runs"][0][0], s["level"], s["list"]) for s in specs] == [
        ("one", 0, 0), ("two", 0, 0), ("two.a", 1, 0), ("two.b", 1, 0), ("three", 0, 0)]
    assert lists == [{"kind": "number", "number_format": "1", "style_name": None, "start_value": 3,
                      "continue_previous": False, "level_kinds": {1: ("bullet", "1")}}]


def test_plan_blocks_list_style_by_display_name(lof, styles):
    _, lists = lof.plan_blocks([{"type": "list", "list_style": "Numerazione 123", "items": ["x"]}], styles)
    assert lists[0]["style_name"] == "Numbering 123" and lists[0]["kind"] is None


def test_plan_blocks_code_run_uses_source_text_style(lof, styles):
    specs, _ = lof.plan_blocks([{"type": "paragraph", "runs": [{"text": "x()", "code": True}]}], styles)
    assert _ops(specs[0]["runs"][0][1])["CharStyleName"] == ("set", "Source Text")


@pytest.mark.parametrize("blocks,msg", [
    ([], "non-empty"),
    ([{"type": "table"}], "unknown type"),
    ([{"type": "heading", "level": 0, "text": "x"}], "level"),
    ([{"type": "paragraph", "text": "x", "runs": []}], "either text or runs"),
    ([{"type": "paragraph", "runs": [{"txt": "x"}]}], "text"),
    ([{"type": "paragraph", "runs": [{"text": "x", "color": "nope"}]}], "colour"),
    ([{"type": "paragraph", "text": "x", "bold": True}], "unknown keys"),
    ([{"type": "list", "items": []}], "items"),
    ([{"type": "list", "kind": "bullet", "list_style": "List 1", "items": ["x"]}], "mutually exclusive"),
    ([{"type": "list", "items": [{"text": "x", "level": 12}]}], "level"),
    ([{"type": "list", "continue_previous": True, "start_value": 2, "items": ["x"]}], "contradicts"),
])
def test_plan_blocks_rejects(lof, styles, blocks, msg):
    with pytest.raises(ValueError, match=msg):
        lof.plan_blocks(blocks, styles)


# ---- indexes ---------------------------------------------------------------

def test_index_plan_toc(lof, styles):
    plan, level_styles, links = lof.index_plan(
        "toc", {"title": "Indice", "levels": 3, "from_outline": True, "hyperlinks": True}, styles)
    assert _ops(plan) == {"Title": ("set", "Indice"), "Level": ("set", 3), "CreateFromOutline": ("set", True)}
    assert level_styles is None and links is True


def test_index_plan_from_styles_resolves_display_names(lof, styles):
    plan, level_styles, _ = lof.index_plan("toc", {"from_styles": {"1": "Titolo 1", 2: ["Heading 2", "Citazioni"]}}, styles)
    assert level_styles == {1: ["Heading 1"], 2: ["Heading 2", "Quotations"]}
    assert _ops(plan)["CreateFromLevelParagraphStyles"] == ("set", True)
    plan, level_styles, _ = lof.index_plan("toc", {"from_styles": {}}, styles)
    assert level_styles == {} and _ops(plan)["CreateFromLevelParagraphStyles"] == ("set", False)


def test_index_plan_caption_category_switches_labels_on(lof, styles):
    plan, _, _ = lof.index_plan("illustrations", {"caption_category": "Figure"}, styles)
    assert _ops(plan) == {"LabelCategory": ("set", "Figure"), "CreateFromLabels": ("set", True)}


@pytest.mark.parametrize("kind,opts,msg", [
    ("index", {}, "kind must be"),
    ("alphabetical", {"levels": 2}, "does not apply"),
    ("toc", {"combine_entries": True}, "does not apply"),
    ("bibliography", {"hyperlinks": True}, "does not apply"),
    ("toc", {"levels": 11}, "1-10"),
    ("toc", {"levels": True}, "1-10"),
    ("toc", {"from_outline": "yes"}, "true or false"),
    ("toc", {"from_styles": {"0": ["Heading 1"]}}, "1-10"),
    ("toc", {"from_styles": {"x": ["Heading 1"]}}, "not a number"),
    ("toc", {"from_styles": {"1": ["Nope"]}}, "no style"),
    ("toc", {"from_styles": ["Heading 1"]}, "map a level"),
    ("user", {"user_index_name": " "}, "empty"),
    ("toc", {"colour": "red"}, "unknown index option"),
])
def test_index_plan_rejects(lof, styles, kind, opts, msg):
    with pytest.raises(ValueError, match=msg):
        lof.index_plan(kind, opts, styles)


def _types(tokens):
    return [t["TokenType"] for t in tokens]


def test_with_hyperlink_tokens_adds_and_removes(lof):
    plain = [{"TokenType": "TokenEntryNumber"}, {"TokenType": "TokenEntryText"},
             {"TokenType": "TokenTabStop", "TabStopRightAligned": True}, {"TokenType": "TokenPageNumber"}]
    linked = lof.with_hyperlink_tokens(plain, True)
    assert _types(linked) == ["TokenHyperlinkStart", "TokenEntryNumber", "TokenEntryText", "TokenHyperlinkEnd",
                              "TokenTabStop", "TokenPageNumber"]
    assert linked[4]["TabStopRightAligned"] is True  # other token settings survive
    assert lof.with_hyperlink_tokens(linked, True) == linked  # idempotent
    assert lof.with_hyperlink_tokens(linked, False) == plain
    assert lof.with_hyperlink_tokens([{"TokenType": "TokenPageNumber"}], True) == [{"TokenType": "TokenPageNumber"}]


# ---- joining paragraphs --------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (None, " "), ("space", " "), ("none", ""), ("line_break", "\n"), (" / ", " / "),
])
def test_parse_separator(lof, value, expected):
    assert lof.parse_separator(value) == expected


@pytest.mark.parametrize("before,after,sep,gap", [
    ("che", "continua", " ", " "),
    ("che ", "continua", " ", ""),      # never doubles a space
    ("che", " continua", " ", ""),
    ("", "continua", " ", ""),          # joining an empty paragraph adds nothing
    ("che", "", "\n", ""),
    ("uno", "due", "\n", "\n"),
    ("uno", "due", " / ", " / "),
    ("uno", "due", "", ""),
])
def test_join_gap(lof, before, after, sep, gap):
    assert lof.join_gap(before, after, sep) == gap


# ---- tables ------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("testo", "testo"), (12, 12.0), (1.5, 1.5), (None, None), ("", ""),
    ({"formula": "=sum <A1:A3>"}, {"formula": "sum <A1:A3>"}),
])
def test_check_cell_value(lof, value, expected):
    assert lof.check_cell_value(value, "x") == expected


@pytest.mark.parametrize("value", [True, [1], {"formula": ""}, {"formula": "x", "other": 1}, {"text": "x"}])
def test_check_cell_value_rejects(lof, value):
    with pytest.raises(ValueError, match="cell value|true/false"):
        lof.check_cell_value(value, "x")


def test_check_table_data(lof):
    data, width = lof.check_table_data([["a", 1], ["b"]])
    assert data == [["a", 1.0], ["b"]] and width == 2
    with pytest.raises(ValueError, match="list of rows"):
        lof.check_table_data(["a", "b"])
    with pytest.raises(ValueError, match=r"data\[1\]\[0\]"):
        lof.check_table_data([["a"], [True]])
    with pytest.raises(ValueError, match="3 values but the table has 2 columns"):
        lof.check_table_data([["a", "b", "c"]], width=2)


def test_check_count_and_column_letters(lof):
    assert lof.check_count(None) == 1 and lof.check_count(3) == 3
    for bad in (0, -1, True, "2"):
        with pytest.raises(ValueError):
            lof.check_count(bad)
    assert lof.column_letters("AB12") == "AB" and lof.column_letters("c3") == "c"
