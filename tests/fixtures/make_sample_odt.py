"""Regenerate tests/fixtures/sample.odt through a running lo-mcp extension.

    uv run python tests/fixtures/make_sample_odt.py

The document is built with the API itself (never by writing ODF XML), then
saved as a plain .odt that the integration tests open as an *existing*
document with pre-existing formatting, lists, a list style and a table.
The paragraph layout below is what tests/test_formatting_integration.py
relies on — update SAMPLE_LAYOUT there if you change it.
"""

import os
from pathlib import Path

from lo_mcp import http_client as lo

OUT = Path(__file__).resolve().parent / "sample.odt"


def main():
    if not lo.ping():
        raise SystemExit("lo-mcp extension not reachable; start LibreOffice with the server first")
    doc_id = lo.call("create_document")["doc_id"]
    try:
        lo.call("insert_content", {"doc_id": doc_id, "blocks": [
            {"type": "heading", "level": 1, "text": "Relazione trimestrale"},                        # 0
            {"type": "paragraph", "runs": [                                                          # 1
                "Il ", {"text": "fatturato", "bold": True}, " è cresciuto del ",
                {"text": "12%", "italic": True, "color": "#C9211E"}, " rispetto al trimestre precedente.",
            ]},
            {"type": "heading", "level": 2, "text": "Obiettivi"},                                    # 2
            {"type": "list", "kind": "number", "items": [                                            # 3-6
                "Ridurre i costi",
                {"text": "Aumentare le vendite", "items": [{"text": "Mercato estero", "kind": "bullet"}]},
                "Migliorare la qualità",
            ]},
            "Ogni obiettivo ha un responsabile; l'obiettivo principale è la qualità.",               # 7
            "Primo punto",                                                                           # 8
            "Secondo punto",                                                                         # 9
            "Terzo punto",                                                                           # 10
            {"type": "list", "list_style": "Numbering abc", "items": ["Voce alfa", "Voce beta"]},    # 11-12
            {"type": "heading", "level": 2, "text": "Conclusioni"},                                  # 13
            {"type": "paragraph", "runs": [                                                          # 14
                "Dettagli sul ", {"text": "sito aziendale", "hyperlink": "https://example.com/"}, ".",
            ]},
        ]})
        lo.call("insert_table", {"doc_id": doc_id, "rows": 2, "cols": 2, "header": True,
                                 "data": [["Voce", "Nota"], ["obiettivo", "da verificare"]]})
        tmp = str(OUT) + ".tmp.odt"
        lo.call("save_document", {"doc_id": doc_id, "path": tmp, "format": "odt"})
    finally:
        lo.call("close_document", {"doc_id": doc_id, "force": True})
    os.replace(tmp, OUT)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
