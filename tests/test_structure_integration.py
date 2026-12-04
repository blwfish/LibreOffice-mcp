"""Integration tests for paragraph breaks, footnotes/endnotes and indexes,
against the real lo-mcp extension. Each test builds its own document with
insert_content, so paragraph indexes are known.

Requires LibreOffice running with the lo-mcp server started; skipped otherwise.
"""

import pytest

from lo_mcp import http_client as lo
from lo_mcp import server

pytestmark = pytest.mark.skipif(
    not lo.ping(), reason="lo-mcp extension not reachable; start it in LibreOffice first"
)

BLOCKS = [
    {"type": "heading", "level": 1, "text": "Capitolo uno"},        # 0
    "Riga spezzata dal PDF che",                                     # 1
    "continua qui e",                                                # 2
    "finisce qui.",                                                  # 3
    "",                                                              # 4
    "",                                                              # 5
    {"type": "paragraph", "text": "Una riga\ncon a capo\ndentro."},  # 6
    {"type": "heading", "level": 2, "text": "Sezione 1.1"},          # 7
    "Testo con parola chiave importante.",                           # 8
    {"type": "heading", "level": 1, "text": "Capitolo due"},         # 9
    "Fine.",                                                         # 10
]


def call(op, **args):
    return lo.call(op, args)


@pytest.fixture
def doc():
    doc_id = call("create_document")["doc_id"]
    call("insert_content", doc_id=doc_id, blocks=BLOCKS)
    yield doc_id
    try:
        call("close_document", doc_id=doc_id, force=True)
    except lo.LoMcpError:
        pass


def texts(doc):
    return [p["text"] for p in call("get_paragraph_format", doc_id=doc)["paragraphs"]]


def styles_of(doc):
    return [p["style"] for p in call("get_paragraph_format", doc_id=doc)["paragraphs"]]


# --------------------------------------------------------------------------
# paragraph and line breaks
# --------------------------------------------------------------------------

def test_join_paragraph_range(doc):
    r = server.remove_breaks(doc, paragraph_index=1, paragraph_end=3)
    assert r["paragraph_breaks_removed"] == 2
    assert texts(doc)[1] == "Riga spezzata dal PDF che continua qui e finisce qui."
    assert len(texts(doc)) == len(BLOCKS) - 2
    # one undo step restores the three paragraphs
    call("undo", doc_id=doc)
    assert texts(doc)[1:4] == BLOCKS[1:4]


def test_single_paragraph_joins_with_next_and_keeps_first_style(doc):
    server.remove_breaks(doc, search="Capitolo uno", separator="line_break")
    assert texts(doc)[0] == "Capitolo uno\nRiga spezzata dal PDF che"
    assert styles_of(doc)[0] == "Heading 1"


def test_join_through_empty_paragraphs(doc):
    server.remove_breaks(doc, paragraph_index=3, paragraph_end=6, separator="line_break")
    assert texts(doc)[3] == "finisce qui.\nUna riga\ncon a capo\ndentro."
    assert texts(doc)[4] == "Sezione 1.1"


def test_remove_line_breaks_only(doc):
    r = server.remove_breaks(doc, search="Una riga", breaks="line")
    assert r["line_breaks_removed"] == 2 and r["paragraph_breaks_removed"] == 0
    assert texts(doc)[6] == "Una riga con a capo dentro."
    assert len(texts(doc)) == len(BLOCKS)


def test_join_refuses_last_paragraph_and_tables(doc):
    with pytest.raises(lo.LoMcpError, match="last paragraph"):
        server.remove_breaks(doc, paragraph_index=-1)
    call("insert_table", doc_id=doc, rows=1, cols=1, data=[["cella"]])
    call("insert_content", doc_id=doc, blocks=["Dopo"])
    with pytest.raises(lo.LoMcpError, match="table"):
        server.remove_breaks(doc, search="Fine.")
    assert "cella" in call("get_text", doc_id=doc)["text"]


def test_delete_empty_paragraphs(doc):
    r = server.delete_paragraphs(doc, empty_only=True)
    assert r["deleted"] == 2
    assert "" not in texts(doc)


def test_delete_paragraph_keeps_following_style(doc):
    server.delete_paragraphs(doc, search="Sezione 1.1")
    assert texts(doc)[7] == "Testo con parola chiave importante."
    assert styles_of(doc)[7] == "Standard"


def test_delete_paragraphs_needs_a_target(doc):
    with pytest.raises(lo.LoMcpError, match="say which paragraphs"):
        server.delete_paragraphs(doc)


# --------------------------------------------------------------------------
# footnotes and endnotes
# --------------------------------------------------------------------------

def test_footnote_lifecycle(doc):
    r = server.insert_note(doc, "Una nota.", search="importante")
    (note,) = r["inserted"]
    assert note["label"] == "1" and note["paragraph_index"] == 8
    assert note["context"].endswith("importante[[1]].")
    server.insert_note(doc, "Prima.", search="Capitolo uno")  # earlier in the text: becomes number 1
    notes = server.list_notes(doc, kind="footnote")["footnotes"]
    assert [n["text"] for n in notes] == ["Prima.", "Una nota."]
    assert [n["label"] for n in notes] == ["1", "2"]

    server.edit_note(doc, number=2, text="Nota modificata", label="*")
    notes = server.list_notes(doc, kind="footnote")["footnotes"]
    assert notes[1]["text"] == "Nota modificata" and notes[1]["label"] == "*" and notes[1]["custom_label"]

    server.delete_notes(doc, numbers=[1])
    notes = server.list_notes(doc, kind="footnote")["footnotes"]
    assert [n["text"] for n in notes] == ["Nota modificata"]


def test_endnote_with_paragraphs(doc):
    server.insert_note(doc, "Riga uno\nRiga due", search="Fine", kind="endnote")
    notes = server.list_notes(doc)
    assert notes["footnotes"] == []
    assert notes["endnotes"][0]["text"] == "Riga uno\nRiga due"
    server.delete_notes(doc, numbers="all", kind="endnote")
    assert server.list_notes(doc, kind="endnote")["endnotes"] == []


def test_note_number_out_of_range(doc):
    with pytest.raises(lo.LoMcpError, match="no footnotes"):
        server.edit_note(doc, number=1, text="x")


# --------------------------------------------------------------------------
# indexes
# --------------------------------------------------------------------------

def test_table_of_contents(doc):
    r = server.insert_index(doc, before_paragraph=0, title="Indice", hyperlinks=True)
    ix = r["index"]
    assert ix["kind"] == "toc" and ix["from_outline"] is True and ix["hyperlinks"] is True
    assert [e.split("\t")[0] for e in ix["entries"]] == ["Capitolo uno", "Sezione 1.1", "Capitolo due"]
    assert ix["paragraph_range"] == [0, 3]
    assert texts(doc)[4] == "Capitolo uno"  # no stray empty paragraph after the index

    # generated paragraphs are not edited as text
    with pytest.raises(lo.LoMcpError, match="modify_index"):
        server.remove_breaks(doc, paragraph_index=1)

    ix = server.modify_index(doc, levels=1, hyperlinks=False)["index"]
    assert ix["levels"] == 1 and ix["hyperlinks"] is False
    assert [e.split("\t")[0] for e in ix["entries"]] == ["Capitolo uno", "Capitolo due"]

    # headings change -> update_indexes picks it up
    call("find_and_replace", doc_id=doc, search="Capitolo due", replace="Conclusioni")
    (ix,) = server.update_indexes(doc)["updated"]
    assert ix["entries"][-1].startswith("Conclusioni")

    server.delete_index(doc)
    assert server.list_indexes(doc)["indexes"] == []
    assert texts(doc)[0] == "Capitolo uno"


def test_toc_from_styles(doc):
    ix = server.insert_index(doc, before_paragraph=0, from_outline=False,
                             from_styles={"1": ["Heading 2"]})["index"]
    assert ix["from_styles"] and list(ix["from_styles"]) == ["1"]
    assert [e.split("\t")[0] for e in ix["entries"]] == ["Sezione 1.1"]


def test_alphabetical_index_with_marks(doc):
    server.insert_index_mark(doc, search="chiave")
    server.insert_index_mark(doc, search="Fine", entry="Conclusione", key1="Varie")
    marks = server.list_index_marks(doc)["marks"]
    assert [(m["entry"], m.get("key1")) for m in marks] == [("chiave", None), ("Conclusione", "Varie")]
    assert texts(doc)[8] == "Testo con parola chiave importante."  # text untouched

    ix = server.insert_index(doc, kind="alphabetical", title="Indice analitico")["index"]
    assert [e.split("\t")[0] for e in ix["entries"]] == ["chiave", "Varie", "Conclusione"]

    server.delete_index_marks(doc, numbers=[1])
    (ix,) = server.update_indexes(doc, index=ix["name"])["updated"]
    assert [e.split("\t")[0] for e in ix["entries"]] == ["Varie", "Conclusione"]


def test_index_option_not_for_kind(doc):
    with pytest.raises(lo.LoMcpError, match="does not apply"):
        server.insert_index(doc, kind="alphabetical", levels=2)
    assert server.list_indexes(doc)["indexes"] == []
