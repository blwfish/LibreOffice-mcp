"""Integration tests for table tools: creating tables anywhere, reading
them, editing cells, adding/removing rows and columns, deleting tables.

Requires LibreOffice running with the lo-mcp server started; skipped otherwise.
"""

import pytest

from lo_mcp import http_client as lo
from lo_mcp import server

pytestmark = pytest.mark.skipif(
    not lo.ping(), reason="lo-mcp extension not reachable; start it in LibreOffice first"
)

DATA = [["Nome", "Qtà"], ["bullone", 12], ["dado", 8]]


def call(op, **args):
    return lo.call(op, args)


@pytest.fixture
def doc():
    doc_id = call("create_document")["doc_id"]
    call("insert_content", doc_id=doc_id, blocks=["Primo", "Secondo", "Terzo"])
    yield doc_id
    try:
        call("close_document", doc_id=doc_id, force=True)
    except lo.LoMcpError:
        pass


@pytest.fixture
def parts(doc):
    server.insert_table(doc, data=DATA, header=True, name="Ricambi", after_paragraph=0)
    return doc


def cells(doc, table="Ricambi"):
    return server.get_table(doc, table=table)["cells"]


def style_at(doc, text):
    return call("get_paragraph_format", doc_id=doc, search=text)["paragraphs"][0]["style"]


def test_insert_table_from_data_at_position(parts):
    (t,) = server.list_tables(parts)["tables"]
    assert (t["name"], t["rows"], t["columns"], t["after_paragraph"]) == ("Ricambi", 3, 2, 0)
    assert t["repeat_header"] is True and t["header_rows"] == 1
    assert cells(parts) == [["Nome", "Qtà"], ["bullone", "12"], ["dado", "8"]]
    assert style_at(parts, "Nome") == "Table Heading"
    # the surrounding paragraphs are untouched
    texts = [p["text"] for p in call("get_paragraph_format", doc_id=parts)["paragraphs"]]
    assert texts[:3] == ["Primo", "Secondo", "Terzo"]


def test_insert_table_at_top_and_numbering(parts):
    server.insert_table(parts, rows=1, cols=3, before_paragraph=0)
    tables = server.list_tables(parts)["tables"]
    assert [t["after_paragraph"] for t in tables] == [-1, 0]
    assert tables[1]["name"] == "Ricambi" and tables[1]["number"] == 2
    with pytest.raises(lo.LoMcpError, match="2 tables"):
        server.get_table(parts)  # ambiguous without table=


def test_append_and_insert_rows(parts):
    server.insert_table_rows(parts, table="Ricambi", data=[["vite", 5]])
    server.insert_table_rows(parts, table="Ricambi", after_row=0, data=[["rondella", 3]])
    assert [r[0] for r in cells(parts)] == ["Nome", "rondella", "bullone", "dado", "vite"]
    # new body rows never inherit the header style
    assert style_at(parts, "rondella") == "Table Contents"
    r = server.insert_table_rows(parts, table="Ricambi", before_row=-1, count=2)
    assert r["inserted_rows"] == [4, 5] and r["table"]["rows"] == 7


def test_insert_and_delete_columns(parts):
    r = server.insert_table_columns(parts, table="Ricambi", data=[["Prezzo", 1.5, 0.25]])
    assert r["inserted_columns"] == ["C"]
    server.insert_table_columns(parts, table="Ricambi", before_column="B")
    assert [row[1] for row in cells(parts)] == ["", "", ""]
    assert cells(parts)[0] == ["Nome", "", "Qtà", "Prezzo"]
    server.delete_table_columns(parts, table="Ricambi", column="B")
    assert cells(parts)[0] == ["Nome", "Qtà", "Prezzo"]
    server.delete_table_columns(parts, table="Ricambi", column=-1)
    assert cells(parts)[0] == ["Nome", "Qtà"]
    with pytest.raises(lo.LoMcpError, match="delete_table"):
        server.delete_table_columns(parts, table="Ricambi", column=0, count=2)


def test_delete_rows(parts):
    server.delete_table_rows(parts, table="Ricambi", row=-1)
    assert cells(parts) == [["Nome", "Qtà"], ["bullone", "12"]]
    with pytest.raises(lo.LoMcpError, match="don't exist"):
        server.delete_table_rows(parts, table="Ricambi", row=1, count=5)
    with pytest.raises(lo.LoMcpError, match="delete_table"):
        server.delete_table_rows(parts, table="Ricambi", row=0, count=2)


def test_set_cells_by_name_block_and_formula(parts):
    server.insert_table_rows(parts, table="Ricambi", data=[["Totale", {"formula": "sum <B2:B3>"}]])
    t = server.get_table(parts, table="Ricambi")
    assert t["cells"][3] == ["Totale", "20"] and t["formulas"] == {"B4": "sum <B2:B3>"}
    server.set_table_cells(parts, table="Ricambi", cells={"A2": "vite"}, values=[[30], [40]], start="B2")
    assert cells(parts)[1:4] == [["vite", "30"], ["dado", "40"], ["Totale", "70"]]  # formula recalculated
    with pytest.raises(lo.LoMcpError, match="insert_table_rows"):
        server.set_table_cells(parts, table="Ricambi", values=[["x"]] * 9)
    with pytest.raises(lo.LoMcpError, match="no cell 'Z9'"):
        server.set_table_cells(parts, table="Ricambi", cells={"Z9": "x"})


def test_modify_and_delete_table(parts):
    t = server.modify_table(parts, table="Ricambi", name="Pezzi", repeat_header=False, header=False)["table"]
    assert t["name"] == "Pezzi" and t["repeat_header"] is False
    assert style_at(parts, "Nome") == "Table Contents"
    server.delete_table(parts, table="Pezzi")
    assert server.list_tables(parts)["tables"] == []
    call("undo", doc_id=parts)
    assert [t["name"] for t in server.list_tables(parts)["tables"]] == ["Pezzi"]


def test_rejects_bad_input(doc):
    with pytest.raises(lo.LoMcpError, match="no tables"):
        server.get_table(doc)
    with pytest.raises(lo.LoMcpError, match="at most 64"):
        server.insert_table(doc, rows=1, cols=65)
    with pytest.raises(lo.LoMcpError, match="cell value"):
        call("insert_table", doc_id=doc, data=[[True]])
    assert server.list_tables(doc)["tables"] == []
