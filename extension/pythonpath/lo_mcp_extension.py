"""lo-mcp LibreOffice extension.

Runs INSIDE the soffice process (loaded via LibreOffice's own Python UNO
component mechanism), so it uses LibreOffice's own already-initialized
interpreter and `ctx` — no subprocess, no cross-interpreter `import uno`.
Exposes a small local HTTP server so an external, unconstrained MCP client
process can drive Writer without ever spawning or dlopen-ing anything
belonging to the signed LibreOffice app bundle.

Starts with LibreOffice (Jobs.xcu) and is turned on and off from the
"AI Assistant" / "Assistente AI" menu (Addons.xcu), which also shows the
connection status.
"""

import http.server
import json
import logging
import os
import sys
import threading
import traceback
import unicodedata
import uuid
from contextlib import contextmanager

import uno
import unohelper
from com.sun.star.awt import XCallback
from com.sun.star.task import XJobExecutor
from com.sun.star.task import XJob
from com.sun.star.lang import XServiceInfo
from com.sun.star.beans import PropertyValue
from com.sun.star.text.ControlCharacter import LINE_BREAK, PARAGRAPH_BREAK
from com.sun.star.style.BreakType import PAGE_BEFORE as BREAK_PAGE_BEFORE

EXTENSION_ID = "net.blw.lomcp"  # description.xml <identifier>


def _own_directory():
    """Directory holding this file inside the installed extension.

    LibreOffice's Python loader only puts a `pythonpath` folder that sits
    *next to* a component file on sys.path; this component lives *inside*
    pythonpath/, so its sibling modules have to be added explicitly. The
    loader sets __file__; the package registry is the fallback.
    """
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except NameError:
        pass
    try:
        pip = uno.getComponentContext().getByName(
            "/singletons/com.sun.star.deployment.PackageInformationProvider"
        )
        return os.path.join(uno.fileUrlToSystemPath(pip.getPackageLocation(EXTENSION_ID)), "pythonpath")
    except Exception:
        return None


_here = _own_directory()
if _here and _here not in sys.path:
    sys.path.append(_here)

import lo_mcp_format as lof  # noqa: E402  (sibling module, see above)

IMPLEMENTATION_NAME = "net.blw.lomcp.Extension"
# JobExecutor: the "AI Assistant" menu (Addons.xcu) dispatches
# service:net.blw.lomcp.Extension?start / ?stop / ?status to trigger().
# Job: Jobs.xcu registers this same implementation to auto-run on the
# OnStartApp / onFirstVisibleTask application events, via execute().
SERVICE_NAMES = ("com.sun.star.task.JobExecutor", "com.sun.star.task.Job")

HOST = "127.0.0.1"
PORT = 8794
# Requiring a custom header forces browsers to CORS-preflight cross-origin
# POSTs; since this server never answers with Access-Control-Allow-Origin,
# the preflight fails and the browser blocks the request before it's sent.
# Without this, a "simple" request (e.g. Content-Type: text/plain) from any
# page the user has open would skip preflight and reach do_POST directly.
REQUIRED_HEADER = "X-Lo-Mcp-Client"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("lo_mcp")


def _prop(name, value):
    p = PropertyValue()
    p.Name = name
    p.Value = value
    return p


def _iter_enum(enum):
    while enum.hasMoreElements():
        yield enum.nextElement()


_BREAK_BEFORE_VALUES = {"none", "line", "paragraph", "page"}


def _break_type_name(break_type):
    # com.sun.star.style.BreakType is an IDL *enum* (unlike FontWeight/
    # FontSlant/FontUnderline, which are *constants* groups of plain
    # numbers) — PyUNO wraps enum values as uno.Enum objects whose .value
    # is the member's string name (e.g. "PAGE_BEFORE"), not an int.
    return str(getattr(break_type, "value", break_type)).lower()


def _paragraphs(doc):
    return [
        el
        for el in _iter_enum(doc.getText().createEnumeration())
        if el.supportsService("com.sun.star.text.Paragraph")
    ]


def _paragraph_at(doc, index):
    paras = _paragraphs(doc)
    if not paras:
        raise ValueError("document has no paragraphs")
    if index is None:
        index = len(paras) - 1
    if not (-len(paras) <= index < len(paras)):
        raise ValueError(f"paragraph_index {index} out of range; document has {len(paras)} paragraphs")
    return paras[index], len(paras)


def _runtime_uid(component):
    """Stable per-session identity of an open document model, or None.

    PyUNO may hand out a *new* Python proxy for the same document on every
    desktop.getComponents() enumeration, so Python identity (`is`, id()) is
    useless for "have I seen this document before?". SfxBaseModel exposes
    RuntimeUID (also what ScriptForge keys its window registry on), unique
    for the life of the document within this soffice process.
    """
    try:
        uid = component.RuntimeUID
    except Exception:
        return None
    return str(uid) if uid else None


def _same_component(a, uid_a, b, uid_b):
    if uid_a and uid_b:
        return uid_a == uid_b
    # Fallback: PyUNO's == compares the underlying UNO object identity
    # (normalized XInterface), not the Python proxy objects.
    try:
        return a == b
    except Exception:
        return False


def _is_writer(component):
    try:
        return bool(component.supportsService("com.sun.star.text.TextDocument"))
    except Exception:
        # Not every desktop component is a document model (e.g. the Basic
        # IDE), and some don't implement XServiceInfo at all.
        return False


def _url_to_path(url):
    if url and url.startswith("file:"):
        return uno.fileUrlToSystemPath(url)
    return None


def _same_file(path_a, path_b):
    try:
        # Handles symlinks, case-insensitive filesystems and macOS's
        # NFD-vs-NFC filename normalization in one go.
        return os.path.samefile(path_a, path_b)
    except OSError:
        def norm(p):
            return unicodedata.normalize("NFC", os.path.normpath(os.path.abspath(p)))
        return norm(path_a) == norm(path_b)


def _doc_title(doc):
    # XTitle gives exactly what the window shows: "report.odt" or, for a
    # never-saved document, "Untitled 1".
    try:
        title = doc.getTitle()
        if title:
            return title
    except Exception:
        pass
    try:
        title = doc.getDocumentProperties().Title
        if title:
            return title
    except Exception:
        pass
    path = _url_to_path(doc.getURL())
    return os.path.basename(path) if path else ""


def _bring_to_front(doc):
    try:
        frame = doc.getCurrentController().getFrame()
        frame.activate()
        frame.getContainerWindow().toFront()
    except Exception:
        # Cosmetic only (e.g. a Hidden document has no visible window).
        pass


class AmbiguousTarget(Exception):
    """A search matched several places and the caller didn't say which.

    Not an error: the HTTP layer returns the payload as a normal result
    (applied=false + the numbered matches) so the agent can pick one, and
    nothing in the document has been touched.
    """

    def __init__(self, payload):
        super().__init__(payload["message"])
        self.payload = payload


@contextmanager
def _undo_group(doc, title):
    """Make everything inside one entry in Writer's Edit > Undo list, and
    skip repainting between the individual UNO calls."""
    undo = None
    try:
        undo = doc.getUndoManager()
        undo.enterUndoContext(title)
    except Exception:
        undo = None
    locked = False
    try:
        doc.lockControllers()
        locked = True
    except Exception:
        pass
    try:
        yield
    finally:
        if locked:
            try:
                doc.unlockControllers()
            except Exception:
                pass
        if undo is not None:
            try:
                undo.leaveUndoContext()
            except Exception:
                pass


def _supports(obj, service):
    try:
        return bool(obj.supportsService(service))
    except Exception:
        return False


def _body_index(doc, paras, rng):
    """0-based index (in _paragraphs(doc)) of the body paragraph containing
    the start of rng, or None if rng isn't in the body text (table cell,
    frame, header...). Binary search: O(log n) UNO comparisons."""
    body = doc.getText()
    try:
        if not rng.getText() == body:
            return None
    except Exception:
        return None
    lo, hi, found = 0, len(paras) - 1, None
    while lo <= hi:
        mid = (lo + hi) // 2
        # compareRegionStarts: 1 = first starts before second, 0 = same, -1 = after
        if body.compareRegionStarts(paras[mid], rng) >= 0:
            found, lo = mid, mid + 1
        else:
            hi = mid - 1
    return found


def _table_location(rng):
    try:
        c = rng.getText().createTextCursorByRange(rng.getStart())
        table = c.TextTable
        if table is not None:
            cell = c.Cell
            return {"table": table.getName(), "cell": cell.CellName if cell is not None else None}
    except Exception:
        pass
    return {}


def _context(rng, width=30):
    text = rng.getText()
    before = after = ""
    try:
        b = text.createTextCursorByRange(rng.getStart())
        b.gotoStartOfParagraph(True)
        before = b.getString()
        a = text.createTextCursorByRange(rng.getEnd())
        a.gotoEndOfParagraph(True)
        after = a.getString()
    except Exception:
        pass
    if len(before) > width:
        before = "…" + before[-width:]
    if len(after) > width:
        after = after[:width] + "…"
    return f"{before}[[{rng.getString()}]]{after}"


def _clipped_string(text, portion, rng):
    """The part of a text portion that lies inside rng."""
    try:
        starts_before = text.compareRegionStarts(portion, rng) == 1
        ends_after = text.compareRegionEnds(portion, rng) == -1
    except Exception:
        return portion.getString()
    if not starts_before and not ends_after:
        return portion.getString()
    start = rng.getStart() if starts_before else portion.getStart()
    end = rng.getEnd() if ends_after else portion.getEnd()
    if text.compareRegionStarts(start, end) != 1:
        return ""
    c = text.createTextCursorByRange(start)
    c.gotoRange(end, True)
    return c.getString()


def _char_runs(rng, styles, max_runs=300):
    """Character formatting of rng as runs of identically formatted text."""
    text = rng.getText()
    cur = text.createTextCursorByRange(rng)
    runs = []
    p_i = -1
    for para in _iter_enum(cur.createEnumeration()):
        if not _supports(para, "com.sun.star.text.Paragraph"):
            continue  # a table inside the range
        p_i += 1
        for portion in _iter_enum(para.createEnumeration()):
            if portion.TextPortionType != "Text":
                continue  # fields, bookmarks, frames, ...
            s = _clipped_string(text, portion, rng)
            if not s:
                continue
            f = lof.read_char_format(portion, styles)
            if runs and runs[-1]["paragraph"] == p_i and runs[-1]["format"] == f:
                runs[-1]["text"] += s
            else:
                if len(runs) >= max_runs:
                    return runs, True
                runs.append({"paragraph": p_i, "text": s, "format": f})
    return runs, False


def _check_level(level):
    if level is None:
        return None
    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= lof.MAX_LIST_LEVEL:
        raise ValueError(f"level must be an integer 0-{lof.MAX_LIST_LEVEL} (0 = top level), got {level!r}")
    return level


# Export filter names, keyed by target format. Writer-only for now.
_FILTERS = {
    "odt": "writer8",
    "pdf": "writer_pdf_Export",
    "docx": "MS Word 2007 XML",
    "doc": "MS Word 97",
    "rtf": "Rich Text Format",
    "txt": "Text",
    "html": "HTML (StarWriter)",
}


class WriterOps:
    """Open Writer documents and the operations on them.

    Requests arrive on the HTTP server's thread, but every operation runs
    on LibreOffice's main thread (see _MainThreadCall), one at a time.
    """

    def __init__(self, ctx):
        self.ctx = ctx
        smgr = ctx.ServiceManager
        self.desktop = smgr.createInstanceWithContext(
            "com.sun.star.frame.Desktop", ctx
        )
        # doc_id -> document model. Holds every Writer document open in this
        # LibreOffice instance (whether opened through lo-mcp or by hand in
        # the GUI), plus any non-Writer document opened via open_document.
        # Kept in sync with desktop.getComponents() by _sync().
        self.docs = {}
        # doc_id -> RuntimeUID captured at registration (None if unavailable).
        self._uids = {}

    def _resolve_id(self, doc_id):
        """doc_id as given, or the registered id of the document focused in
        the LibreOffice UI when doc_id is "active"."""
        if doc_id != "active":
            return doc_id
        self._sync()
        try:
            current = self.desktop.getCurrentComponent()
        except Exception:
            current = None
        found = self._find_id(current, _runtime_uid(current)) if current is not None else None
        if found is None:
            raise KeyError("no active Writer document; open one in LibreOffice or pass a doc_id from list_documents")
        return found

    def _doc(self, doc_id):
        doc_id = self._resolve_id(doc_id)
        try:
            doc = self.docs[doc_id]
        except KeyError:
            raise KeyError(f"unknown doc_id: {doc_id}; call list_documents for current ids") from None
        try:
            doc.getURL()
        except Exception:
            # Closed in the GUI since the last list_documents: the proxy is
            # disposed. Say so plainly instead of a raw DisposedException.
            self._forget(doc_id)
            raise KeyError(f"document {doc_id} has been closed") from None
        return doc

    def _find_id(self, component, uid):
        for doc_id, doc in self.docs.items():
            if _same_component(doc, self._uids.get(doc_id), component, uid):
                return doc_id
        return None

    def _register(self, component, uid=None):
        """Return component's doc_id, assigning a new one only if it has none."""
        uid = uid or _runtime_uid(component)
        doc_id = self._find_id(component, uid)
        if doc_id is None:
            doc_id = str(uuid.uuid4())
            self.docs[doc_id] = component
            self._uids[doc_id] = uid
        return doc_id

    def _forget(self, doc_id):
        self.docs.pop(doc_id, None)
        self._uids.pop(doc_id, None)

    def _live_components(self):
        return [
            (comp, _runtime_uid(comp))
            for comp in _iter_enum(self.desktop.getComponents().createEnumeration())
        ]

    def _sync(self):
        """Reconcile the registry with what's actually open in LibreOffice.

        - drops doc_ids whose document is no longer open (e.g. the user
          closed its window in the GUI);
        - registers Writer documents lo-mcp hasn't seen yet (opened by hand,
          saved or not), keeping existing doc_ids unchanged.

        Returns the live (component, uid) pairs so callers needn't enumerate
        twice.
        """
        live = self._live_components()
        for doc_id in list(self.docs):
            doc, uid = self.docs[doc_id], self._uids.get(doc_id)
            if not any(_same_component(doc, uid, comp, cuid) for comp, cuid in live):
                self._forget(doc_id)
        for comp, cuid in live:
            if _is_writer(comp):
                self._register(comp, cuid)
        return live

    def create_document(self, args):
        doc = self.desktop.loadComponentFromURL(
            "private:factory/swriter", "_blank", 0, (_prop("Hidden", False),)
        )
        if doc is None:
            raise RuntimeError("LibreOffice failed to create a Writer document")
        return {"doc_id": self._register(doc)}

    def open_document(self, args):
        path = args["path"]
        # Reuse the document if it's already open (via lo-mcp or the GUI):
        # loading it again would either register a duplicate doc_id or make
        # LibreOffice open a second, read-only "document in use" copy.
        for comp, uid in self._sync():
            try:
                comp_path = _url_to_path(comp.getURL())
            except Exception:
                continue
            if comp_path and _same_file(comp_path, path):
                doc_id = self._register(comp, uid)
                _bring_to_front(comp)
                return {"doc_id": doc_id, "path": path, "reused": True}
        url = uno.systemPathToFileUrl(path)
        doc = self.desktop.loadComponentFromURL(url, "_blank", 0, (_prop("Hidden", False),))
        if doc is None:
            raise RuntimeError(f"LibreOffice could not open {path!r}")
        return {"doc_id": self._register(doc), "path": path, "reused": False}

    def list_documents(self, args):
        self._sync()
        try:
            current = self.desktop.getCurrentComponent()
        except Exception:
            current = None
        current_uid = _runtime_uid(current) if current is not None else None
        active_id = self._find_id(current, current_uid) if current is not None else None

        out = []
        for doc_id, doc in list(self.docs.items()):
            try:
                url = doc.getURL()
                entry = {
                    "doc_id": doc_id,
                    "url": url,
                    "path": _url_to_path(url),
                    "title": _doc_title(doc),
                    "modified": bool(doc.isModified()),
                    "active": doc_id == active_id,
                }
            except Exception:
                # Closed in the instant between _sync() and here: the UNO
                # proxy is disposed and every call on it throws.
                self._forget(doc_id)
                continue
            out.append(entry)
        return {"documents": out}

    def get_text(self, args):
        doc = self._doc(args["doc_id"])
        return {"text": doc.getText().getString()}

    def insert_text(self, args):
        doc = self._doc(args["doc_id"])
        break_before = args.get("break_before") or "none"
        if break_before not in _BREAK_BEFORE_VALUES:
            raise ValueError(
                f"break_before must be one of {sorted(_BREAK_BEFORE_VALUES)}, got {break_before!r}"
            )
        # Validate (and resolve localized style names) before touching the doc.
        styles = lof.StyleNames(doc)
        char_plan = lof.char_plan(
            {k: True for k in ("bold", "italic", "underline") if args.get(k)}
            | ({"char_style": args["char_style"]} if args.get("char_style") else {}),
            styles,
        )
        para_plan = lof.para_plan({"style": args["style"]} if args.get("style") else {}, styles)
        with _undo_group(doc, "lo-mcp: insert text"):
            self._insert_text(doc, args["text"], break_before, char_plan, para_plan)
        return {"ok": True}

    def _insert_text(self, doc, string, break_before, char_plan, para_plan):
        text = doc.getText()
        cursor = text.createTextCursor()
        cursor.gotoEnd(False)
        if break_before == "line":
            text.insertControlCharacter(cursor, LINE_BREAK, False)
        elif break_before in ("paragraph", "page"):
            text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            if break_before == "page":
                # Standard UNO idiom: after inserting the paragraph break the
                # cursor sits in the new (now-current) paragraph, so setting
                # BreakType here sets that paragraph's own break property —
                # this is what "Insert > Page Break" does under the hood.
                cursor.BreakType = BREAK_PAGE_BEFORE

        # setString on a collapsed cursor leaves it spanning exactly the new
        # text, so formatting applies to what we inserted and nothing else.
        run = text.createTextCursorByRange(cursor.getEnd())
        run.setString(string)
        if char_plan:
            lof.apply_plan(run, char_plan)
        if para_plan:
            lof.apply_plan(run, para_plan)

    def set_paragraph_style(self, args):
        doc = self._doc(args["doc_id"])
        style = lof.StyleNames(doc).resolve("ParagraphStyles", args["style"])
        para, count = _paragraph_at(doc, args.get("paragraph_index"))
        with _undo_group(doc, "lo-mcp: set paragraph style"):
            para.ParaStyleName = style
        return {"ok": True, "paragraph_count": count}

    def get_paragraph_style(self, args):
        doc = self._doc(args["doc_id"])
        para, count = _paragraph_at(doc, args.get("paragraph_index"))
        return {
            "style": para.ParaStyleName,
            "break_type": _break_type_name(para.BreakType),
            "paragraph_count": count,
        }

    def list_styles(self, args):
        doc = self._doc(args["doc_id"])
        family = args.get("family") or "ParagraphStyles"
        families = doc.getStyleFamilies()
        if not families.hasByName(family):
            raise ValueError(f"no style family {family!r}; known: {sorted(families.getElementNames())}")
        names = list(families.getByName(family).getElementNames())
        return {"family": family, "styles": sorted(names)}

    # ------------------------------------------------------------------
    # tables
    # ------------------------------------------------------------------

    @staticmethod
    def _tables(doc):
        """Tables in document order: body tables first (in reading order),
        then any others (in frames, headers, ...) in Writer's own order."""
        out, seen = [], set()
        for el in _iter_enum(doc.getText().createEnumeration()):
            if _supports(el, "com.sun.star.text.TextTable"):
                out.append(el)
                seen.add(el.getName())
        tt = doc.getTextTables()
        for name in tt.getElementNames():
            if name not in seen:
                out.append(tt.getByName(name))
        return out

    def _pick_table(self, doc, ref):
        tables = self._tables(doc)
        if not tables:
            raise ValueError("the document has no tables; create one with insert_table")
        names = [t.getName() for t in tables]
        if ref is None:
            if len(tables) == 1:
                return 1, tables[0]
            raise ValueError(f"the document has {len(tables)} tables ({names}); say which with table=<name or number>")
        if isinstance(ref, int) and not isinstance(ref, bool):
            if not 1 <= ref <= len(tables):
                raise ValueError(f"table number {ref} out of range: the document has {len(tables)} (1-{len(tables)})")
            return ref, tables[ref - 1]
        if isinstance(ref, str):
            for k, t in enumerate(tables, 1):
                if t.getName() == ref:
                    return k, t
            for k, t in enumerate(tables, 1):
                if t.getName().casefold() == ref.strip().casefold():
                    return k, t
        raise ValueError(f"no table {ref!r}; the document has {names}")

    @staticmethod
    def _dims(table):
        return table.getRows().getCount(), table.getColumns().getCount()

    @staticmethod
    def _is_irregular(table):
        rows, cols = WriterOps._dims(table)
        return len(table.getCellNames()) != rows * cols

    @staticmethod
    def _cell(table, row, col):
        try:
            return table.getCellByPosition(col, row)
        except Exception:
            return None

    def _column_names(self, table):
        _, cols = self._dims(table)
        out = []
        for c in range(cols):
            cell = self._cell(table, 0, c)
            out.append(lof.column_letters(cell.CellName) if cell is not None else None)
        return out

    def _grid(self, table, max_rows=None):
        rows, cols = self._dims(table)
        grid, formulas = [], {}
        for r in range(rows if max_rows is None else min(rows, max_rows)):
            line = []
            for c in range(cols):
                cell = self._cell(table, r, c)
                if cell is None:
                    line.append(None)  # merged away
                    continue
                line.append(cell.getString())
                try:
                    f = cell.getFormula()
                    if f:
                        formulas[cell.CellName] = f
                except Exception:
                    pass
            grid.append(line)
        return grid, formulas

    def _table_position(self, doc, table):
        """Index of the body paragraph right before the table, -1 if the
        table opens the document, None if it isn't in the body text."""
        before = -1
        for el in _iter_enum(doc.getText().createEnumeration()):
            if _supports(el, "com.sun.star.text.TextTable"):
                if el.getName() == table.getName():
                    return before
            elif _supports(el, "com.sun.star.text.Paragraph"):
                before += 1
        return None

    def _describe_table(self, doc, number, table, preview_rows=3):
        rows, cols = self._dims(table)
        d = {"number": number, "name": table.getName(), "rows": rows, "columns": cols,
             "column_names": self._column_names(table)}
        if self._is_irregular(table):
            d["irregular"] = True  # merged or split cells
        try:
            d["repeat_header"] = bool(table.RepeatHeadline)
            if table.RepeatHeadline:
                d["header_rows"] = int(table.HeaderRowCount)
        except Exception:
            pass
        pos = self._table_position(doc, table)
        if pos is not None:
            d["after_paragraph"] = pos
        if preview_rows:
            d["preview"], _ = self._grid(table, preview_rows)
        return d

    @staticmethod
    def _write_cell(cell, value):
        if value is None:
            return
        if isinstance(value, dict):
            cell.setFormula(value["formula"])
        elif isinstance(value, float):
            cell.setValue(value)
        else:
            cell.setString(value)

    def _write_block(self, table, data, row0, col0):
        for i, line in enumerate(data):
            for j, value in enumerate(line):
                if value is None:
                    continue
                cell = self._cell(table, row0 + i, col0 + j)
                if cell is None:
                    raise ValueError(f"no cell at row {row0 + i}, column {col0 + j} (merged cells?)")
                self._write_cell(cell, value)

    @staticmethod
    def _set_cell_style(cell, style):
        for p in _iter_enum(cell.createEnumeration()):
            if _supports(p, "com.sun.star.text.Paragraph"):
                p.ParaStyleName = style

    def _style_rows(self, table, styles, first, last, heading):
        """Give rows first..last (inclusive) the Table Heading or Table Contents style."""
        style = lof.TABLE_HEADING_STYLE if heading else lof.TABLE_CONTENTS_STYLE
        if not styles.exists("ParagraphStyles", style):
            return
        _, cols = self._dims(table)
        for r in range(first, last + 1):
            for c in range(cols):
                cell = self._cell(table, r, c)
                if cell is not None:
                    self._set_cell_style(cell, style)

    @staticmethod
    def _check_index(value, size, what, allow_end=False):
        """0-based index (negative from the end); allow_end permits == size (append)."""
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{what} must be a 0-based integer, got {value!r}")
        hi = size if allow_end else size - 1
        if value < 0:
            value += size
        if not 0 <= value <= hi:
            raise ValueError(f"{what} {value} out of range: the table has {size} (0-{size - 1})")
        return value

    def _column_index(self, table, ref, what, allow_end=False):
        """A column given as 0-based number or as its letter(s) in the cell names ('B')."""
        _, cols = self._dims(table)
        if isinstance(ref, str):
            names = self._column_names(table)
            if ref in names:
                return names.index(ref)
            if ref.isdigit():
                ref = int(ref)
            else:
                raise ValueError(f"no column {ref!r}; columns are {names} (or 0-based numbers)")
        return self._check_index(ref, cols, what, allow_end)

    def _cell_position(self, table, name):
        rows, cols = self._dims(table)
        for r in range(rows):
            for c in range(cols):
                cell = self._cell(table, r, c)
                if cell is not None and cell.CellName == name:
                    return r, c
        raise ValueError(f"no cell {name!r} in table {table.getName()!r}")

    # ---- reading

    def list_tables(self, args):
        doc = self._doc(args["doc_id"])
        return {"tables": [self._describe_table(doc, k, t) for k, t in enumerate(self._tables(doc), 1)]}

    def get_table(self, args):
        doc = self._doc(args["doc_id"])
        number, table = self._pick_table(doc, args.get("table"))
        limit = int(args.get("max_rows") or 500)
        d = self._describe_table(doc, number, table, preview_rows=0)
        d["cells"], formulas = self._grid(table, limit)
        if formulas:
            d["formulas"] = formulas
        d["truncated"] = d["rows"] > limit
        return d

    # ---- creating and deleting tables

    def insert_table(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        data = args.get("data")
        width = 0
        if data is not None:
            data, width = lof.check_table_data(data)
        rows = args.get("rows")
        cols = args.get("cols")
        rows = len(data) if rows is None and data else rows
        cols = width if cols is None and data else cols
        for what, v in (("rows", rows), ("cols", cols)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ValueError(f"rows and cols must both be >= 1 (or come from data), got rows={rows} cols={cols}")
        if cols > lof.MAX_TABLE_COLUMNS:
            raise ValueError(f"a table can have at most {lof.MAX_TABLE_COLUMNS} columns, got cols={cols}")
        if data:
            data = [row[:cols] for row in data[:rows]]  # values beyond the table are ignored
        header = args.get("header")
        if header is not None and (isinstance(header, bool) is False):
            raise ValueError("header must be true or false")
        name = args.get("name")
        if name is not None:
            self._check_new_table_name(doc, name)
        after, before = args.get("after_paragraph"), args.get("before_paragraph")
        if after is not None and before is not None:
            raise ValueError("use after_paragraph or before_paragraph, not both")
        paras = _paragraphs(doc)
        n = len(paras)
        for what, v in (("after_paragraph", after), ("before_paragraph", before)):
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not -n <= v < n):
                raise ValueError(f"{what} {v!r} out of range; document has {n} paragraphs")
        if after is not None and after % n + 1 < n:
            after, before = None, after % n + 1
        if before is not None and self._index_name(paras[before % n]):
            raise ValueError(f"paragraph {before % n} is inside an index; pick a position outside it")

        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(rows, cols)
        text = doc.getText()
        with _undo_group(doc, "lo-mcp: insert table"):
            if before is not None:
                # At the very start of a paragraph Writer puts the table
                # before it, without splitting it.
                cursor = text.createTextCursorByRange(paras[before % n].getStart())
            else:
                # At the end: Writer splits there, so the document still ends
                # with a (new, empty) paragraph after the table.
                cursor = text.createTextCursor()
                cursor.gotoEnd(False)
            text.insertTextContent(cursor, table, False)
            if name:
                table.setName(name)
            if data:
                self._write_block(table, data, 0, 0)
            if header:
                self._style_rows(table, styles, 0, 0, heading=True)
                table.RepeatHeadline = True
                table.HeaderRowCount = 1
        number = next(k for k, t in enumerate(self._tables(doc), 1) if t.getName() == table.getName())
        d = self._describe_table(doc, number, table)
        d["cols"] = d["columns"]  # older callers read "cols"
        return d

    @staticmethod
    def _check_new_table_name(doc, name):
        if not isinstance(name, str) or not name.strip() or any(ch in name for ch in " .\t\n"):
            raise ValueError(f"table name must be non-empty, without spaces or dots, got {name!r}")
        if doc.getTextTables().hasByName(name):
            raise ValueError(f"there is already a table named {name!r}")

    def delete_table(self, args):
        doc = self._doc(args["doc_id"])
        _, table = self._pick_table(doc, args.get("table"))
        name = table.getName()
        with _undo_group(doc, "lo-mcp: delete table"):
            table.dispose()  # a table's getAnchor() is None: dispose() is how it's removed
        return {"applied": True, "deleted": name, "table_count": len(self._tables(doc))}

    def modify_table(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        number, table = self._pick_table(doc, args.get("table"))
        name, header, repeat = args.get("name"), args.get("header"), args.get("repeat_header")
        if name is None and header is None and repeat is None:
            raise ValueError("nothing to change: pass name, header and/or repeat_header")
        if name is not None and name != table.getName():
            self._check_new_table_name(doc, name)
        if header is not None and not isinstance(header, bool):
            raise ValueError("header must be true or false")
        rows, _ = self._dims(table)
        if repeat is not None:
            if repeat is True:
                repeat = 1
            if repeat is False:
                repeat = 0
            if isinstance(repeat, bool) or not isinstance(repeat, int) or not 0 <= repeat < rows:
                raise ValueError(f"repeat_header must be true/false or a number of rows (0-{rows - 1})")
        with _undo_group(doc, "lo-mcp: modify table"):
            if name is not None and name != table.getName():
                table.setName(name)
            if header is not None:
                self._style_rows(table, styles, 0, 0, heading=header)
            if repeat is not None:
                table.RepeatHeadline = repeat > 0
                if repeat > 0:
                    table.HeaderRowCount = repeat
        return {"applied": True, "table": self._describe_table(doc, number, table)}

    # ---- cells

    def set_table_cells(self, args):
        doc = self._doc(args["doc_id"])
        number, table = self._pick_table(doc, args.get("table"))
        cells, values = args.get("cells"), args.get("values")
        if cells is None and values is None:
            raise ValueError('pass cells={"B2": value, ...} and/or values=[[...], ...] (with start, default "A1")')
        plan_cells = {}
        if cells is not None:
            if not isinstance(cells, dict) or not cells:
                raise ValueError('cells must map cell names to values, e.g. {"B2": "testo", "C3": 12}')
            known = set(table.getCellNames())
            for cname, v in cells.items():
                if cname not in known:
                    raise ValueError(f"no cell {cname!r} in table {table.getName()!r} "
                                     f"(it has {self._dims(table)[0]} rows x {self._dims(table)[1]} columns)")
                plan_cells[cname] = lof.check_cell_value(v, f"cells[{cname!r}]")
        block = None
        if values is not None:
            data, width = lof.check_table_data(values, "values")
            start = args.get("start") or "A1"
            r0, c0 = self._cell_position(table, start) if isinstance(start, str) else (None, None)
            if r0 is None:
                raise ValueError('start must be a cell name such as "A1"')
            rows, cols = self._dims(table)
            if r0 + len(data) > rows or c0 + width > cols:
                raise ValueError(
                    f"values from {start} need {r0 + len(data)} rows x {c0 + width} columns, but the table has "
                    f"{rows} x {cols}; add rows/columns first (insert_table_rows / insert_table_columns)"
                )
            block = (data, r0, c0)
        with _undo_group(doc, "lo-mcp: set table cells"):
            for cname, v in plan_cells.items():
                self._write_cell(table.getCellByName(cname), v)
            if block:
                self._write_block(table, *block)
        written = len([v for v in plan_cells.values() if v is not None])
        if block:
            written += sum(1 for line in block[0] for v in line if v is not None)
        return {"applied": True, "cells_written": written, "table": self._describe_table(doc, number, table)}

    # ---- rows and columns

    def _new_lines_data(self, args, count_key="count"):
        data = args.get("data")
        if data is not None:
            data, width = lof.check_table_data(data)
            if not data:
                raise ValueError("data must contain at least one row")
        count = args.get(count_key)
        if count is None:
            count = len(data) if data else 1
        return lof.check_count(count), data

    def insert_table_rows(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        number, table = self._pick_table(doc, args.get("table"))
        rows, cols = self._dims(table)
        count, data = self._new_lines_data(args)
        if data:
            if len(data) > count:
                raise ValueError(f"data has {len(data)} rows but count is {count}")
            lof.check_table_data(data, width=cols)
        before, after = args.get("before_row"), args.get("after_row")
        if before is not None and after is not None:
            raise ValueError("use before_row or after_row, not both")
        if after is not None:
            at = self._check_index(after, rows, "after_row") + 1
        elif before is not None:
            at = self._check_index(before, rows, "before_row")
        else:
            at = rows  # append
        try:
            header_rows = int(table.HeaderRowCount) if table.RepeatHeadline else 0
        except Exception:
            header_rows = 0
        with _undo_group(doc, "lo-mcp: insert table rows"):
            table.getRows().insertByIndex(at, count)
            if at >= header_rows:
                # New rows copy the neighbouring row's format; body rows
                # must not inherit the header's Table Heading style.
                self._style_rows(table, styles, at, at + count - 1, heading=False)
            if data:
                self._write_block(table, data, at, 0)
        return {"applied": True, "inserted_rows": list(range(at, at + count)),
                "table": self._describe_table(doc, number, table)}

    def delete_table_rows(self, args):
        doc = self._doc(args["doc_id"])
        number, table = self._pick_table(doc, args.get("table"))
        rows, _ = self._dims(table)
        start = self._check_index(args.get("row"), rows, "row")
        count = lof.check_count(args.get("count"))
        if start + count > rows:
            raise ValueError(f"rows {start}-{start + count - 1} don't exist: the table has {rows} rows (0-{rows - 1})")
        if count == rows:
            raise ValueError("that would delete every row; use delete_table to remove the table")
        with _undo_group(doc, "lo-mcp: delete table rows"):
            table.getRows().removeByIndex(start, count)
        return {"applied": True, "deleted_rows": list(range(start, start + count)),
                "table": self._describe_table(doc, number, table)}

    def insert_table_columns(self, args):
        doc = self._doc(args["doc_id"])
        number, table = self._pick_table(doc, args.get("table"))
        rows, cols = self._dims(table)
        data = args.get("data")
        if data is not None:
            # data is given per column: [[top, ..., bottom], ...]
            data, height = lof.check_table_data(data)
            if not data:
                raise ValueError("data must contain at least one column")
            if height > rows:
                raise ValueError(f"data has a column of {height} values but the table has {rows} rows")
        count = args.get("count")
        count = lof.check_count(len(data) if count is None and data else count)
        if data and len(data) > count:
            raise ValueError(f"data has {len(data)} columns but count is {count}")
        if cols + count > lof.MAX_TABLE_COLUMNS:
            raise ValueError(f"a table can have at most {lof.MAX_TABLE_COLUMNS} columns")
        before, after = args.get("before_column"), args.get("after_column")
        if before is not None and after is not None:
            raise ValueError("use before_column or after_column, not both")
        if after is not None:
            at = self._column_index(table, after, "after_column") + 1
        elif before is not None:
            at = self._column_index(table, before, "before_column")
        else:
            at = cols  # append
        if self._is_irregular(table):
            raise ValueError("this table has merged or split cells; Writer can't add columns to it through the API")
        with _undo_group(doc, "lo-mcp: insert table columns"):
            table.getColumns().insertByIndex(at, count)
            if data:
                for j, column in enumerate(data):
                    for i, value in enumerate(column):
                        if value is not None:
                            self._write_cell(self._cell(table, i, at + j), value)
        return {"applied": True, "inserted_columns": self._column_names(table)[at:at + count],
                "table": self._describe_table(doc, number, table)}

    def delete_table_columns(self, args):
        doc = self._doc(args["doc_id"])
        number, table = self._pick_table(doc, args.get("table"))
        _, cols = self._dims(table)
        start = self._column_index(table, args.get("column"), "column")
        count = lof.check_count(args.get("count"))
        if start + count > cols:
            raise ValueError(f"columns {start}-{start + count - 1} don't exist: the table has {cols} columns (0-{cols - 1})")
        if count == cols:
            raise ValueError("that would delete every column; use delete_table to remove the table")
        if self._is_irregular(table):
            raise ValueError("this table has merged or split cells; Writer can't remove its columns through the API")
        names = self._column_names(table)[start:start + count]
        with _undo_group(doc, "lo-mcp: delete table columns"):
            table.getColumns().removeByIndex(start, count)
        return {"applied": True, "deleted_columns": names, "table": self._describe_table(doc, number, table)}

    def get_table_cell(self, args):
        doc = self._doc(args["doc_id"])
        tables = doc.getTextTables()
        name = args.get("table_name")
        if name:
            if not tables.hasByName(name):
                raise ValueError(f"no table named {name!r}; known: {list(tables.getElementNames())}")
            table = tables.getByName(name)
        else:
            if tables.getCount() == 0:
                raise ValueError("document has no tables")
            table = tables.getByIndex(0)
        cell = args["cell"]
        if cell not in table.getCellNames():
            raise ValueError(f"no cell {cell!r} in table {table.getName()!r}; known: {list(table.getCellNames())}")
        return {"text": table.getCellByName(cell).getString()}

    def find_and_replace(self, args):
        doc = self._doc(args["doc_id"])
        rd = doc.createReplaceDescriptor()
        rd.setSearchString(args["search"])
        rd.setReplaceString(args["replace"])
        rd.SearchRegularExpression = bool(args.get("regex", False))
        count = doc.replaceAll(rd)
        return {"count": int(count)}

    def save_document(self, args):
        doc = self._doc(args["doc_id"])
        path = args.get("path")
        fmt = args.get("format")
        if path is None:
            if fmt is not None:
                # doc.store() always re-saves in the document's current
                # format; silently accepting `format` here would look like
                # an in-place conversion but do nothing.
                raise ValueError("format requires path; in-place save (path omitted) keeps the current format")
            if not doc.getURL():
                raise ValueError("document has no location; provide path")
            doc.store()
            return {"path": uno.fileUrlToSystemPath(doc.getURL())}
        # Save As semantics: the document now lives at `path` and is clean.
        # storeAsURL (not storeToURL) is what sets the doc's own URL and
        # clears isModified() — using storeToURL here left close_document
        # refusing to close a document that had just been successfully saved.
        filt, url = self._resolve(path, fmt)
        doc.storeAsURL(url, (_prop("FilterName", filt),))
        return {"path": path, "filter": filt}

    def export_document(self, args):
        doc = self._doc(args["doc_id"])
        path = args["path"]
        # Export semantics: write a copy to `path` without changing the
        # document's own save location or modified state (e.g. exporting an
        # in-progress .odt to .pdf shouldn't make the .odt look "saved").
        filt, url = self._resolve(path, args.get("format"))
        doc.storeToURL(url, (_prop("FilterName", filt),))
        return {"path": path, "filter": filt}

    def _resolve(self, path, fmt):
        fmt = fmt or path.rsplit(".", 1)[-1].lower()
        filt = _FILTERS.get(fmt)
        if not filt:
            raise ValueError(f"no filter for format={fmt!r}; known: {sorted(_FILTERS)}")
        return filt, uno.systemPathToFileUrl(path)

    def close_document(self, args):
        doc_id = self._resolve_id(args["doc_id"])
        doc = self._doc(doc_id)
        if doc.isModified() and not args.get("force"):
            return {
                "closed": None,
                "warning": "document has unsaved changes; save_document first or pass force=true",
            }
        doc.close(False)
        self._forget(doc_id)
        return {"closed": doc_id}


    # ------------------------------------------------------------------
    # targets: which text / paragraphs an operation applies to
    # ------------------------------------------------------------------

    @staticmethod
    def _target_modes(args):
        modes = []
        if args.get("search") not in (None, ""):
            modes.append("search")
        if args.get("selection") is True:
            modes.append("selection")
        if args.get("paragraph_index") is not None:
            modes.append("paragraph_index")
        return modes

    def _find(self, doc, args):
        search = args.get("search")
        if not isinstance(search, str) or not search:
            raise ValueError("search must be a non-empty string")
        sd = doc.createSearchDescriptor()
        sd.SearchString = search
        sd.SearchRegularExpression = bool(args.get("regex", False))
        sd.SearchCaseSensitive = bool(args.get("match_case", True))
        sd.SearchWords = bool(args.get("whole_words", False))
        found = doc.findAll(sd)
        matches = []
        for i in range(found.getCount()):
            r = found.getByIndex(i)
            if r.getString():  # a regex like ^$ can match empty ranges
                matches.append(r)
        return matches

    def _describe_match(self, doc, paras, occurrence, rng):
        d = {"occurrence": occurrence, "text": rng.getString(), "context": _context(rng)}
        d["paragraph_index"] = _body_index(doc, paras, rng)
        if d["paragraph_index"] is None:
            d.update(_table_location(rng))
        return d

    def _selection_ranges(self, doc):
        try:
            ctrl = doc.getCurrentController()
        except Exception:
            ctrl = None
        if ctrl is None:
            raise ValueError("this document has no window, so it has no selection; use search= or paragraph_index=")
        sel = ctrl.getSelection()
        if sel is None or not _supports(sel, "com.sun.star.text.TextRanges"):
            raise ValueError(
                "the current selection in LibreOffice is not text (it may be an image, a shape or a block "
                "of table cells); select text in the document, or use search= / paragraph_index="
            )
        return [sel.getByIndex(i) for i in range(sel.getCount())]

    @staticmethod
    def _para_span(paras, args):
        n = len(paras)
        if n == 0:
            raise ValueError("document has no paragraphs")
        start = args["paragraph_index"]
        end = args.get("paragraph_end")
        end = start if end is None else end
        for name, v in (("paragraph_index", start), ("paragraph_end", end)):
            if isinstance(v, bool) or not isinstance(v, int) or not -n <= v < n:
                raise ValueError(f"{name} {v!r} out of range; document has {n} paragraphs (0-{n - 1})")
        start, end = start % n, end % n
        if end < start:
            raise ValueError("paragraph_end must not come before paragraph_index")
        return start, end

    def _target_ranges(self, doc, args, mode):
        """Text ranges an operation applies to.

        mode "write": an ambiguous search raises AmbiguousTarget and an empty
        GUI selection is an error. "read": an ambiguous search means all
        matches. "para": like write, but a bare caret is fine (it targets
        the paragraph it's in).
        """
        modes = self._target_modes(args)
        if not modes:
            raise ValueError("say what to target: search='text' (optionally with occurrence), selection=true, or paragraph_index=N")
        if len(modes) > 1:
            raise ValueError(f"use only one way of targeting at a time, got {modes}")
        if args.get("occurrence") is not None and modes != ["search"]:
            raise ValueError("occurrence only applies together with search")
        if args.get("paragraph_end") is not None and modes != ["paragraph_index"]:
            raise ValueError("paragraph_end only applies together with paragraph_index")

        if modes == ["paragraph_index"]:
            paras = _paragraphs(doc)
            start, end = self._para_span(paras, args)
            c = doc.getText().createTextCursorByRange(paras[start].getStart())
            c.gotoRange(paras[end].getEnd(), True)
            return [c]

        if modes == ["selection"]:
            ranges = self._selection_ranges(doc)
            if mode != "para":
                ranges = [r for r in ranges if r.getString()]
                if not ranges:
                    raise ValueError("nothing is selected in the document window (just a caret); select some text first, or use search=")
            return ranges

        matches = self._find(doc, args)
        search = args["search"]
        if not matches:
            hint = "" if args.get("match_case") is False else " (search is case-sensitive; pass match_case=false to ignore case)"
            raise ValueError(f"no match for {search!r}{hint}")
        occ = args.get("occurrence")
        if isinstance(occ, str):
            o = occ.strip().lower()
            occ = int(o) if o.lstrip("-").isdigit() else o
        if occ is None:
            if len(matches) == 1 or mode == "read":
                return matches
            paras = _paragraphs(doc)
            limit = 50
            raise AmbiguousTarget({
                "applied": False,
                "ambiguous": True,
                "match_count": len(matches),
                "matches": [self._describe_match(doc, paras, i + 1, m) for i, m in enumerate(matches[:limit])],
                "truncated": len(matches) > limit,
                "message": (
                    f"{len(matches)} matches for {search!r}; nothing was changed. Call again with "
                    "occurrence=<number from 'matches'> to pick one, or occurrence='all' for every match."
                ),
            })
        if occ == "all":
            return matches
        if isinstance(occ, bool) or not isinstance(occ, int) or occ == 0:
            raise ValueError("occurrence must be a 1-based number (negative counts from the end) or 'all'")
        idx = occ - 1 if occ > 0 else len(matches) + occ
        if not 0 <= idx < len(matches):
            raise ValueError(f"occurrence {occ} out of range: {search!r} has {len(matches)} matches")
        return [matches[idx]]

    def _target_paragraphs(self, doc, args, mode):
        """[(paragraph, body index or None)] touched by the target, each once."""
        paras = _paragraphs(doc)
        if self._target_modes(args) == ["paragraph_index"] and args.get("occurrence") is None:
            start, end = self._para_span(paras, args)
            return [(paras[i], i) for i in range(start, end + 1)]
        out, seen = [], set()
        for r in self._target_ranges(doc, args, mode):
            first = _body_index(doc, paras, r)
            if first is not None:
                last = _body_index(doc, paras, r.getEnd())
                for i in range(first, (last if last is not None else first) + 1):
                    if i not in seen:
                        seen.add(i)
                        out.append((paras[i], i))
                continue
            # Outside the body (table cell, frame): enumerate and de-duplicate.
            text = r.getText()
            c = text.createTextCursorByRange(r.getStart())
            c.gotoStartOfParagraph(False)
            c.gotoRange(r.getEnd(), True)
            c.gotoEndOfParagraph(True)
            for p in _iter_enum(c.createEnumeration()):
                if not _supports(p, "com.sun.star.text.Paragraph"):
                    continue
                dup = False
                for q, qi in out:
                    try:
                        if qi is None and q.getText() == text and text.compareRegionStarts(q.getStart(), p.getStart()) == 0:
                            dup = True
                            break
                    except Exception:
                        pass
                if not dup:
                    out.append((p, None))
        if mode == "read":
            out.sort(key=lambda t: (t[1] is None, t[1] if t[1] is not None else 0))
        return out

    # ------------------------------------------------------------------
    # search & selection
    # ------------------------------------------------------------------

    def find_text(self, args):
        doc = self._doc(args["doc_id"])
        matches = self._find(doc, args)
        limit = int(args.get("limit") or 50)
        paras = _paragraphs(doc)
        return {
            "match_count": len(matches),
            "matches": [self._describe_match(doc, paras, i + 1, m) for i, m in enumerate(matches[:limit])],
            "truncated": len(matches) > limit,
        }

    def select_text(self, args):
        doc = self._doc(args["doc_id"])
        if args.get("selection"):
            raise ValueError("select_text needs search= (with occurrence if ambiguous) or paragraph_index=")
        ranges = self._target_ranges(doc, args, "write")
        if len(ranges) != 1:
            raise ValueError("select_text selects a single range; pick one occurrence")
        ctrl = doc.getCurrentController()
        if ctrl is None:
            raise ValueError("this document has no window to select in")
        ctrl.select(ranges[0])
        return {"selected": ranges[0].getString()}

    # ------------------------------------------------------------------
    # character formatting
    # ------------------------------------------------------------------

    def format_text(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        fmt = {k: args[k] for k in lof.CHAR_FORMAT_KEYS if args.get(k) is not None}
        clear = bool(args.get("clear_direct_formatting"))
        if not fmt and not clear:
            raise ValueError("nothing to change: pass at least one formatting argument, or clear_direct_formatting=true")
        plan = lof.char_plan(fmt, styles, clear=clear)  # validates before anything is touched
        ranges = self._target_ranges(doc, args, "write")
        with _undo_group(doc, "lo-mcp: format text"):
            for r in ranges:
                lof.apply_plan(r.getText().createTextCursorByRange(r), plan)
        return {
            "applied": True,
            "range_count": len(ranges),
            "texts": [r.getString()[:80] for r in ranges[:20]],
        }

    def get_text_format(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        ranges = self._target_ranges(doc, args, "read")
        limit = int(args.get("limit") or 20)
        out = []
        for r in ranges[:limit]:
            runs, truncated = _char_runs(r, styles)
            entry = {"text": r.getString()[:300], "runs": runs}
            if truncated:
                entry["runs_truncated"] = True
            formats = {repr(sorted(run["format"].items())) for run in runs}
            if len(formats) == 1:
                entry["format"] = runs[0]["format"]  # uniform: one answer for the whole range
            out.append(entry)
        return {"range_count": len(ranges), "ranges": out, "truncated": len(ranges) > limit}

    # ------------------------------------------------------------------
    # paragraph formatting
    # ------------------------------------------------------------------

    def format_paragraph(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        fmt = {k: args[k] for k in lof.PARA_FORMAT_KEYS if args.get(k) is not None}
        clear = bool(args.get("clear_direct_formatting"))
        if not fmt and not clear:
            raise ValueError("nothing to change: pass at least one paragraph setting, or clear_direct_formatting=true")
        plan = lof.para_plan(fmt, styles, clear=clear)
        paras = self._target_paragraphs(doc, args, "para")
        with _undo_group(doc, "lo-mcp: format paragraph"):
            for p, _ in paras:
                lof.apply_plan(p, plan)
        return {"applied": True, "paragraph_count": len(paras), "paragraph_indexes": [i for _, i in paras]}

    def get_paragraph_format(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        if self._target_modes(args):
            paras = self._target_paragraphs(doc, args, "read")
        else:
            paras = [(p, i) for i, p in enumerate(_paragraphs(doc))]
        limit = int(args.get("limit") or 200)
        out = []
        for p, i in paras[:limit]:
            entry = {"paragraph_index": i, "text": p.getString()[:120]}
            entry.update(lof.read_para_format(p, styles))
            out.append(entry)
        return {"paragraph_count": len(paras), "paragraphs": out, "truncated": len(paras) > limit}

    # ------------------------------------------------------------------
    # lists
    # ------------------------------------------------------------------

    def _previous_list_paragraph(self, doc, first_index):
        if first_index is None:
            raise ValueError("continue_previous works on body paragraphs only (not inside tables or frames)")
        for p in reversed(_paragraphs(doc)[:first_index]):
            if lof.list_style_of(p)[1]:
                return p
        raise ValueError("there is no earlier list in the document to continue")

    def _apply_list(self, doc, styles, paras, *, kind=None, number_format="1", style_name=None,
                    prev=None, levels=None, start_value=None, level_kinds=None, bullet_char=None):
        """Make paragraphs one native Writer list.

        One of: style_name (an existing list style -> NumberingStyleName),
        prev (join that paragraph's list), or kind (fresh direct
        NumberingRules, as Writer's own toolbar buttons create).
        """
        rules = None
        prev_style = None
        list_id = None
        fresh_list = False
        if prev is not None:
            name, _ = lof.list_style_of(prev)
            if styles.exists("NumberingStyles", name):
                prev_style = name
            else:
                rules = prev.NumberingRules
            list_id = lof._get(prev, "ListId")
        elif style_name is None:
            rules = lof.make_numbering_rules(doc, kind, number_format, level_kinds, bullet_char)
        else:
            # Paragraphs given a list style would join that style's single
            # default list: continuing the numbering of an earlier list with
            # the same style and renumbering any later one. A list id of
            # their own makes them an independent list, as in the ODF model.
            list_id = "lomcp" + uuid.uuid4().hex[:12]
            fresh_list = True

        for i, p in enumerate(paras):
            if style_name or prev_style:
                p.NumberingStyleName = style_name or prev_style
            else:
                # The same rules object for every paragraph: Writer keys
                # direct numbering by the rule's name, so they all end up in
                # one list instead of one list per paragraph.
                p.NumberingRules = rules
            if list_id:
                try:
                    p.ListId = list_id
                except Exception:
                    fresh_list = False
            level = levels[i] if levels is not None else None
            if level is not None:
                p.NumberingLevel = level

        first = paras[0]
        if prev is not None:
            first.ParaIsNumberingRestart = False
        elif start_value is not None:
            first.ParaIsNumberingRestart = True
            first.NumberingStartValue = int(start_value)
        elif style_name and not (fresh_list and lof._get(first, "ListId") == list_id) \
                and self._style_used_before(doc, style_name, paras[0]):
            # Fallback if the list id couldn't be set: at least restart the
            # numbering instead of continuing an earlier list.
            first.ParaIsNumberingRestart = True
            first.NumberingStartValue = lof.start_with(first, int(lof._get(first, "NumberingLevel") or 0))

    def _style_used_before(self, doc, style_name, para):
        paras = _paragraphs(doc)
        idx = _body_index(doc, paras, para)
        for p in paras[:idx] if idx is not None else ():
            if lof._get(p, "NumberingStyleName") == style_name:
                return True
        return False

    def _list_summary(self, paras, styles, limit=50):
        out = []
        for p, i in paras[:limit]:
            info = lof.read_list_info(p, styles)
            out.append({
                "paragraph_index": i,
                "text": p.getString()[:60],
                "level": info["level"] if info else None,
                "label": info["label"] if info else None,
                "indent": info.get("indent") if info else None,
            })
        return out

    def set_list(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        kind = args.get("kind")
        list_style = args.get("list_style")
        cont = bool(args.get("continue_previous"))
        if sum(map(bool, (kind, list_style, cont))) != 1:
            raise ValueError("pass exactly one of: kind ('bullet' or 'number'), list_style (an existing list style), continue_previous=true")
        number_format = args.get("number_format") or "1"
        if kind is not None:
            if kind not in lof.LIST_KINDS:
                raise ValueError(f"kind must be one of {list(lof.LIST_KINDS)}")
            if kind == "number":
                lof.check_number_format(number_format)
        style_name = styles.resolve("NumberingStyles", list_style) if list_style else None
        level = _check_level(args.get("level"))
        start_value = args.get("start_value")
        if start_value is not None and cont:
            raise ValueError("start_value restarts the numbering, which contradicts continue_previous")
        paras = self._target_paragraphs(doc, args, "para")
        prev = self._previous_list_paragraph(doc, paras[0][1]) if cont else None
        with _undo_group(doc, "lo-mcp: set list"):
            self._apply_list(
                doc, styles, [p for p, _ in paras], kind=kind, number_format=number_format,
                style_name=style_name, prev=prev, start_value=start_value,
                levels=[level] * len(paras) if level is not None else None,
                bullet_char=args.get("bullet_char"),
            )
        return {"applied": True, "paragraph_count": len(paras), "paragraphs": self._list_summary(paras, styles)}

    def modify_list(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        level = _check_level(args.get("level"))
        delta = args.get("level_delta")
        restart = args.get("restart")
        start_value = args.get("start_value")
        cont = bool(args.get("continue_previous"))
        if level is not None and delta is not None:
            raise ValueError("use either level or level_delta, not both")
        if cont and (restart or start_value is not None):
            raise ValueError("continue_previous contradicts restart/start_value")

        kind = args.get("kind")
        number_format = args.get("number_format")
        bullet_char = args.get("bullet_char")
        indent = args.get("indent")
        hanging = args.get("hanging")
        rule_change = any(v is not None for v in (kind, number_format, bullet_char, indent, hanging))
        if not rule_change and level is None and delta is None and not restart and start_value is None and not cont:
            raise ValueError("nothing to change")

        paras = self._target_paragraphs(doc, args, "para")
        not_lists = [i for p, i in paras if not lof.list_style_of(p)[1]]
        if not_lists:
            raise ValueError(f"paragraphs {not_lists} are not list items; use set_list to make them a list first")
        first = paras[0][0]

        rule_updates, rule_level, style_owner = {}, None, None
        if rule_change:
            rule_level = _check_level(args.get("rule_level"))
            if rule_level is None:
                # Default: the level the first targeted item has after this call.
                current_level = int(lof._get(first, "NumberingLevel") or 0)
                if level is not None:
                    rule_level = level
                elif delta is not None:
                    rule_level = max(0, min(lof.MAX_LIST_LEVEL, current_level + int(delta)))
                else:
                    rule_level = current_level
            current = lof.level_props(first.NumberingRules, rule_level)
            if kind is not None or number_format is not None or bullet_char is not None:
                k = kind or ("bullet" if bullet_char is not None else "number")
                if k == "number":
                    lof.check_number_format(number_format or "1")
                rule_updates.update(lof.level_props_for(k, number_format or "1", rule_level, bullet_char))
            # com.sun.star.text.PositionAndSpaceMode: 0 = LABEL_WIDTH_AND_POSITION
            # (pre-OOo-3 documents), 1 = LABEL_ALIGNMENT (everything since).
            label_alignment = current.get("PositionAndSpaceMode", lof.LABEL_ALIGNMENT) == lof.LABEL_ALIGNMENT
            if indent is not None:
                hmm = lof.parse_length(indent)
                if label_alignment:
                    rule_updates.update({"IndentAt": hmm, "ListtabStopPosition": hmm})
                else:
                    rule_updates["LeftMargin"] = hmm
            if hanging is not None:
                hmm = lof.parse_length(hanging)
                if hmm < 0:
                    raise ValueError("hanging must not be negative (it is the room left for the bullet/number)")
                rule_updates["FirstLineIndent" if label_alignment else "FirstLineOffset"] = -hmm
            name, _ = lof.list_style_of(first)
            if styles.exists("NumberingStyles", name):
                if not args.get("modify_style"):
                    raise ValueError(
                        f"these paragraphs use the list style {styles.display('NumberingStyles', name)!r}; changing its "
                        "numbering or indents changes that style for every list in the document that uses it. "
                        "Pass modify_style=true to do that, or give these paragraphs their own direct list "
                        "formatting first with set_list(kind=...)."
                    )
                style_owner = doc.getStyleFamilies().getByName("NumberingStyles").getByName(name)

        prev = self._previous_list_paragraph(doc, paras[0][1]) if cont else None
        with _undo_group(doc, "lo-mcp: modify list"):
            for p, _ in paras:
                if level is not None:
                    p.NumberingLevel = level
                elif delta is not None:
                    cur = int(lof._get(p, "NumberingLevel") or 0)
                    p.NumberingLevel = max(0, min(lof.MAX_LIST_LEVEL, cur + int(delta)))
            if prev is not None:
                self._apply_list(doc, styles, [p for p, _ in paras], prev=prev)
            elif restart or start_value is not None:
                first.ParaIsNumberingRestart = True
                first.NumberingStartValue = (
                    int(start_value) if start_value is not None
                    else lof.start_with(first, int(lof._get(first, "NumberingLevel") or 0))
                )
            elif restart is False:
                first.ParaIsNumberingRestart = False
            if rule_updates:
                if style_owner is not None:
                    rules = style_owner.NumberingRules
                    lof.set_level_props(rules, rule_level, rule_updates)
                    style_owner.NumberingRules = rules
                else:
                    # Direct list formatting: the rule is shared by name by
                    # the whole list, so writing it back via one paragraph
                    # updates every item of that list.
                    rules = first.NumberingRules
                    lof.set_level_props(rules, rule_level, rule_updates)
                    first.NumberingRules = rules
        return {"applied": True, "paragraph_count": len(paras), "paragraphs": self._list_summary(paras, styles)}

    def remove_list(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        paras = self._target_paragraphs(doc, args, "para")
        reset = [lof._reset(n) for n in (
            "NumberingStyleName", "NumberingRules", "NumberingLevel", "ParaIsNumberingRestart",
            "NumberingStartValue", "ListId", "NumberingIsNumber",
        )]
        with _undo_group(doc, "lo-mcp: remove list"):
            for p, _ in paras:
                if not lof.list_style_of(p)[1]:
                    continue
                lof.apply_plan(p, reset)
                if lof.list_style_of(p)[1]:
                    # The list comes from the paragraph style itself:
                    # override it for these paragraphs only ("No List").
                    p.NumberingStyleName = ""
        still = [i for p, i in paras if lof.list_style_of(p)[1]]
        return {"applied": True, "paragraph_count": len(paras), "still_in_list": still,
                "paragraphs": self._list_summary(paras, styles)}

    # ------------------------------------------------------------------
    # paragraph breaks: joining and deleting paragraphs
    # ------------------------------------------------------------------

    def _elements(self, text):
        """Paragraphs and tables of a text, in order."""
        return list(_iter_enum(text.createEnumeration()))

    @staticmethod
    def _position_in(text, elements, para):
        for k, el in enumerate(elements):
            if _supports(el, "com.sun.star.text.Paragraph"):
                try:
                    if text.compareRegionStarts(el.getStart(), para.getStart()) == 0:
                        return k
                except Exception:
                    pass
        raise ValueError("internal error: paragraph not found in its own text")

    def _group_by_text(self, doc, targets):
        """[(text, elements, sorted positions of the target paragraphs)],
        one entry per text (the body, each table cell, ...)."""
        body = doc.getText()
        groups = []
        body_targets = [i for _, i in targets if i is not None]
        if body_targets:
            elements = self._elements(body)
            para_pos = [k for k, el in enumerate(elements) if _supports(el, "com.sun.star.text.Paragraph")]
            groups.append((body, elements, sorted({para_pos[i] for i in body_targets})))
        others = []
        for p, i in targets:
            if i is not None:
                continue
            text = p.getText()
            for entry in others:
                if entry[0] == text:
                    entry[2].append(p)
                    break
            else:
                others.append((text, None, [p]))
        for text, _, ps in others:
            elements = self._elements(text)
            groups.append((text, elements, sorted({self._position_in(text, elements, p) for p in ps})))
        return groups

    @staticmethod
    def _section_name(para):
        try:
            sec = para.TextSection
            return sec.getName() if sec is not None else None
        except Exception:
            return None

    @staticmethod
    def _index_name(para):
        """Name of the index (table of contents, ...) a paragraph belongs to, or None."""
        try:
            ix = para.DocumentIndex
            return ix.getName() if ix is not None else None
        except Exception:
            return None

    @staticmethod
    def _runs(positions):
        runs = []
        for k in positions:
            if runs and k == runs[-1][-1] + 1:
                runs[-1].append(k)
            else:
                runs.append([k])
        return runs

    def remove_breaks(self, args):
        doc = self._doc(args["doc_id"])
        breaks = args.get("breaks") or "paragraph"
        if breaks not in ("paragraph", "line", "all"):
            raise ValueError(f"breaks must be 'paragraph', 'line' or 'all', got {breaks!r}")
        sep = lof.parse_separator(args.get("separator"))
        if breaks != "paragraph" and sep == "\n":
            raise ValueError("separator='line_break' only makes sense with breaks='paragraph'")
        targets = self._target_paragraphs(doc, args, "para")
        if not targets:
            raise ValueError("the target contains no paragraphs")
        for p, i in targets:
            name = self._index_name(p)
            if name:
                raise ValueError(
                    f"paragraph {i} is part of the index {name!r}, which Writer regenerates; "
                    "change the index with modify_index instead"
                )
        groups = self._group_by_text(doc, targets)
        joins = []  # (text, paragraph whose break goes, next paragraph)
        if breaks in ("paragraph", "all"):
            for text, elements, positions in groups:
                if len(positions) == 1:
                    positions = positions + [positions[0] + 1]  # one paragraph: join it with the next one
                for a, b in zip(positions, positions[1:]):
                    if b != a + 1 or b >= len(elements) or not _supports(elements[b], "com.sun.star.text.Paragraph"):
                        what = "a table" if b < len(elements) and b == a + 1 else "other content"
                        if b >= len(elements):
                            raise ValueError("the last paragraph (of the document, or of its table cell) has no following paragraph to join with")
                        raise ValueError(
                            f"the paragraphs to join are not consecutive ({what} lies between them); "
                            "target a run of consecutive paragraphs"
                        )
                    pa, pb = elements[a], elements[b]
                    if self._section_name(pa) != self._section_name(pb):
                        raise ValueError(
                            f"can't join across a section boundary ({self._section_name(pa)!r} / "
                            f"{self._section_name(pb)!r})"
                        )
                    joins.append((text, pa, pb))

        joined = line_breaks = 0
        with _undo_group(doc, "lo-mcp: remove breaks"):
            if breaks in ("line", "all"):
                # First, while the paragraphs are still the targeted ones.
                for p, _ in reversed(targets):
                    line_breaks += self._remove_line_breaks(p, sep)
            # Back to front, so the paragraphs still to be joined don't move.
            # Only `pa` is used here: joining an *empty* paragraph with the
            # next one makes Writer drop the empty one, so the `pb` of the
            # previous pair may no longer exist (adjacency was checked above).
            for text, pa, _ in reversed(joins):
                c = text.createTextCursorByRange(pa.getEnd())
                c.goRight(1, True)  # exactly the paragraph break
                probe = text.createTextCursorByRange(c.getEnd())
                probe.gotoEndOfParagraph(True)
                gap = lof.join_gap(pa.getString(), probe.getString(), sep)
                c.setString("")  # like the Delete key: the first paragraph's attributes stay
                if gap == "\n":
                    text.insertControlCharacter(c, LINE_BREAK, False)
                elif gap:
                    text.insertString(c, gap, False)
                joined += 1

        result = {"applied": True, "paragraph_breaks_removed": joined, "line_breaks_removed": line_breaks}
        if joins and joins[0][0] == doc.getText():
            paras = _paragraphs(doc)
            first = _body_index(doc, paras, joins[0][1])
            if first is not None:
                result["paragraph_index"] = first
                result["text"] = paras[first].getString()[:200]
        return result

    def _remove_line_breaks(self, para, sep):
        """Replace the manual line breaks (Shift+Enter) in para; returns how many."""
        text = para.getText()
        found = []  # (portion start, offsets of "\n" in the portion)
        for portion in _iter_enum(para.createEnumeration()):
            try:
                kind = portion.TextPortionType
            except Exception:
                continue
            if kind not in ("Text", "ControlCharacter"):
                continue
            s = portion.getString()
            offsets = [k for k, ch in enumerate(s) if ch in "\n "]
            if offsets:
                found.append((portion.getStart(), s, offsets))
        count = 0
        for start, s, offsets in reversed(found):
            for off in reversed(offsets):
                c = text.createTextCursorByRange(start)
                c.goRight(off, False)
                c.goRight(1, True)
                c.setString(lof.join_gap(s[:off] or "x", s[off + 1:] or "x", sep))
                count += 1
        return count

    def delete_paragraphs(self, args):
        doc = self._doc(args["doc_id"])
        empty_only = bool(args.get("empty_only"))
        if self._target_modes(args):
            targets = self._target_paragraphs(doc, args, "para")
        elif empty_only:
            targets = [(p, i) for i, p in enumerate(_paragraphs(doc))]
        else:
            raise ValueError(
                "say which paragraphs to delete (search=, selection=true or paragraph_index=), "
                "or pass empty_only=true alone to delete every empty paragraph in the document"
            )
        skipped = []
        keep = []
        for p, i in targets:
            name = self._index_name(p)
            if name:
                skipped.append({"paragraph_index": i, "reason": f"part of the index {name!r} (use delete_index)"})
                continue
            if empty_only:
                if p.getString().strip():
                    continue
                reason = self._keep_empty_reason(p)
                if reason:
                    skipped.append({"paragraph_index": i, "reason": reason})
                    continue
            keep.append((p, i))
        if not keep:
            return {"applied": False, "deleted": 0, "skipped": skipped,
                    "message": "no paragraph to delete" + (" (none is empty)" if empty_only and not skipped else "")}

        plan = []  # (text, range start, range end) to clear, in document order per text
        for text, elements, positions in self._group_by_text(doc, keep):
            for run in self._runs(positions):
                first, last = elements[run[0]], elements[run[-1]]
                nxt = elements[run[-1] + 1] if run[-1] + 1 < len(elements) else None
                prv = elements[run[0] - 1] if run[0] > 0 else None
                sec = self._section_name(first)
                if nxt is not None and _supports(nxt, "com.sun.star.text.Paragraph") and self._section_name(nxt) == sec:
                    # whole paragraphs up to the next one: Writer keeps the next paragraph's attributes
                    plan.append((text, first.getStart(), nxt.getStart(), run))
                elif prv is not None and _supports(prv, "com.sun.star.text.Paragraph") and self._section_name(prv) == sec:
                    plan.append((text, prv.getEnd(), last.getEnd(), run))
                else:
                    skipped.append({
                        "paragraph_index": None if text != doc.getText() else self._run_indexes(doc, run, elements),
                        "reason": "a document, table cell or section always keeps at least one paragraph "
                                  "(or the paragraph sits between two tables)",
                    })
        deleted = 0
        with _undo_group(doc, "lo-mcp: delete paragraphs"):
            for text, start, end, run in reversed(plan):
                c = text.createTextCursorByRange(start)
                c.gotoRange(end, True)
                c.setString("")
                deleted += len(run)
        return {"applied": deleted > 0, "deleted": deleted, "skipped": skipped,
                "paragraph_count": len(_paragraphs(doc))}

    @staticmethod
    def _run_indexes(doc, run, elements):
        para_pos = [k for k, el in enumerate(elements) if _supports(el, "com.sun.star.text.Paragraph")]
        return [para_pos.index(k) for k in run if k in para_pos]

    @staticmethod
    def _keep_empty_reason(para):
        """Why an empty-looking paragraph should survive empty_only, or None."""
        for portion in _iter_enum(para.createEnumeration()):
            kind = getattr(portion, "TextPortionType", "Text")
            if kind not in ("Text", "SoftPageBreak", "Bookmark"):
                return f"contains a {kind} (image, field, note, ...)"
        try:
            if any(True for _ in _iter_enum(para.createContentEnumeration("com.sun.star.text.TextContent"))):
                return "has an image or frame anchored to it"
        except Exception:
            pass
        if _break_type_name(para.BreakType) != "none" or (getattr(para, "PageDescName", "") or ""):
            return "carries a page break"
        return None

    # ------------------------------------------------------------------
    # footnotes and endnotes
    # ------------------------------------------------------------------

    _NOTE_SERVICES = {"footnote": "com.sun.star.text.Footnote", "endnote": "com.sun.star.text.Endnote"}

    @staticmethod
    def _note_kind(kind, allow_all=False):
        kind = kind or "footnote"
        allowed = ("footnote", "endnote", "all") if allow_all else ("footnote", "endnote")
        if kind not in allowed:
            raise ValueError(f"kind must be one of {list(allowed)}, got {kind!r}")
        return kind

    @staticmethod
    def _notes(doc, kind):
        coll = doc.getFootnotes() if kind == "footnote" else doc.getEndnotes()
        return [coll.getByIndex(i) for i in range(coll.getCount())]

    def _describe_note(self, doc, paras, kind, number, note):
        anchor = note.getAnchor()
        d = {
            "kind": kind,
            "number": number,
            "label": anchor.getString(),
            "custom_label": bool(note.getLabel()),
            "text": note.getString(),
            "context": _context(anchor),
        }
        d["paragraph_index"] = _body_index(doc, paras, anchor)
        if d["paragraph_index"] is None:
            d.update(_table_location(anchor))
        return d

    @staticmethod
    def _write_note_text(note, string):
        """Replace a note's text; "\\n" starts a new paragraph inside the note."""
        c = note.createTextCursor()
        c.gotoStart(False)
        c.gotoEnd(True)
        c.setString("")
        for k, line in enumerate(string.split("\n")):
            if k:
                note.insertControlCharacter(c, PARAGRAPH_BREAK, False)
            if line:
                run = note.createTextCursorByRange(c.getEnd())
                run.setString(line)
                c = note.createTextCursorByRange(run.getEnd())

    def _pick_notes(self, doc, kind, numbers):
        notes = self._notes(doc, kind)
        if not notes:
            raise ValueError(f"the document has no {kind}s")
        if numbers == "all":
            return list(enumerate(notes, 1))
        if isinstance(numbers, int) and not isinstance(numbers, bool):
            numbers = [numbers]
        if not isinstance(numbers, list) or not numbers:
            raise ValueError("number must be a 1-based note number, a list of them, or 'all'")
        out = []
        for n in numbers:
            if isinstance(n, bool) or not isinstance(n, int) or n == 0 or not -len(notes) <= n <= len(notes):
                raise ValueError(f"{kind} number {n!r} out of range: the document has {len(notes)} (1-{len(notes)})")
            k = n - 1 if n > 0 else len(notes) + n
            if all(k + 1 != m for m, _ in out):
                out.append((k + 1, notes[k]))
        return sorted(out, key=lambda t: t[0])

    def list_notes(self, args):
        doc = self._doc(args["doc_id"])
        kind = self._note_kind(args.get("kind") or "all", allow_all=True)
        paras = _paragraphs(doc)
        out = {}
        for k in ("footnote", "endnote"):
            if kind in (k, "all"):
                out[k + "s"] = [self._describe_note(doc, paras, k, n, note)
                                for n, note in enumerate(self._notes(doc, k), 1)]
        return out

    def insert_note(self, args):
        doc = self._doc(args["doc_id"])
        kind = self._note_kind(args.get("kind"))
        string = args.get("text")
        if not isinstance(string, str) or not string.strip():
            raise ValueError("text must be the note's (non-empty) text")
        label = args.get("label")
        if label is not None and not isinstance(label, str):
            raise ValueError("label must be a string (a custom mark such as '*'); omit it for automatic numbering")
        position = args.get("position") or "after"
        if position not in ("after", "before"):
            raise ValueError("position must be 'after' or 'before' the target text")
        ranges = self._target_ranges(doc, args, "para")
        created = []
        with _undo_group(doc, f"lo-mcp: insert {kind}"):
            for r in ranges:
                text = r.getText()
                point = text.createTextCursorByRange(r.getEnd() if position == "after" else r.getStart())
                note = doc.createInstance(self._NOTE_SERVICES[kind])
                if label:
                    note.setLabel(label)
                text.insertTextContent(point, note, False)
                self._write_note_text(note, string)
                created.append(note.ReferenceId)
        paras = _paragraphs(doc)
        notes = self._notes(doc, kind)
        return {
            "applied": True,
            "inserted": [self._describe_note(doc, paras, kind, n, note)
                         for n, note in enumerate(notes, 1) if note.ReferenceId in created],
            f"{kind}_count": len(notes),
        }

    def edit_note(self, args):
        doc = self._doc(args["doc_id"])
        kind = self._note_kind(args.get("kind"))
        string, label = args.get("text"), args.get("label")
        if string is None and label is None:
            raise ValueError("nothing to change: pass text and/or label")
        if string is not None and (not isinstance(string, str) or not string.strip()):
            raise ValueError("text must be non-empty (use delete_notes to remove a note)")
        if label is not None and not isinstance(label, str):
            raise ValueError("label must be a string; '' returns to automatic numbering")
        n = args.get("number")
        if isinstance(n, bool) or not isinstance(n, int):
            raise ValueError("number must be the 1-based note number shown by list_notes")
        ((number, note),) = self._pick_notes(doc, kind, [n])
        with _undo_group(doc, f"lo-mcp: edit {kind}"):
            if label is not None:
                note.setLabel(label)
            if string is not None:
                self._write_note_text(note, string)
        return {"applied": True, "note": self._describe_note(doc, _paragraphs(doc), kind, number, note)}

    def delete_notes(self, args):
        doc = self._doc(args["doc_id"])
        kind = self._note_kind(args.get("kind"))
        picked = self._pick_notes(doc, kind, args.get("numbers"))
        with _undo_group(doc, f"lo-mcp: delete {kind}s"):
            for _, note in reversed(picked):
                note.getAnchor().getText().removeTextContent(note)
        return {"applied": True, "deleted": [n for n, _ in picked], f"{kind}_count": len(self._notes(doc, kind))}

    # ------------------------------------------------------------------
    # indexes: tables of contents, alphabetical and other indexes
    # ------------------------------------------------------------------

    @staticmethod
    def _indexes(doc):
        coll = doc.getDocumentIndexes()
        return [coll.getByIndex(i) for i in range(coll.getCount())]

    def _pick_index(self, doc, ref):
        indexes = self._indexes(doc)
        if not indexes:
            raise ValueError("the document has no indexes (tables of contents, ...); create one with insert_index")
        names = [ix.getName() for ix in indexes]
        if ref is None:
            if len(indexes) == 1:
                return 1, indexes[0]
            raise ValueError(f"the document has {len(indexes)} indexes ({names}); say which with index=<name or number>")
        if isinstance(ref, int) and not isinstance(ref, bool):
            if not 1 <= ref <= len(indexes):
                raise ValueError(f"index number {ref} out of range: the document has {len(indexes)} (1-{len(indexes)})")
            return ref, indexes[ref - 1]
        if isinstance(ref, str):
            for k, ix in enumerate(indexes, 1):
                if ix.getName() == ref:
                    return k, ix
            for k, ix in enumerate(indexes, 1):
                if ref.casefold() in (ix.getName().casefold(), (ix.Title or "").casefold()):
                    return k, ix
        raise ValueError(f"no index {ref!r}; the document has {names}")

    def _describe_index(self, doc, paras, number, ix, styles, max_entries=30):
        kind = lof.index_kind_of(ix)
        d = {"number": number, "name": ix.getName(), "kind": kind}
        info = ix.getPropertySetInfo()
        for opt, (prop, _, kinds) in lof.INDEX_OPTIONS.items():
            if kind in kinds and info.hasPropertyByName(prop):
                d[opt] = ix.getPropertyValue(prop)
        if kind in lof.INDEX_SPECIAL_OPTIONS["from_styles"] and info.hasPropertyByName("LevelParagraphStyles"):
            if ix.CreateFromLevelParagraphStyles:
                lps = ix.LevelParagraphStyles
                d["from_styles"] = {
                    str(k + 1): [styles.display("ParagraphStyles", n) for n in lps.getByIndex(k)]
                    for k in range(lps.getCount()) if lps.getByIndex(k)
                }
            else:
                d["from_styles"] = None
        if kind in lof.INDEX_SPECIAL_OPTIONS["hyperlinks"]:
            d["hyperlinks"] = self._index_has_hyperlinks(ix)
        try:
            anchor = ix.getAnchor()
            first = _body_index(doc, paras, anchor)
            last = _body_index(doc, paras, anchor.getEnd())
        except Exception:
            first = last = None
        if first is not None and last is not None:
            d["paragraph_range"] = [first, last]
            body = [paras[k].getString() for k in range(first, last + 1)]
            if body and d.get("title") and body[0] == d["title"]:
                body = body[1:]
            d["entry_count"] = len([e for e in body if e])
            d["entries"] = [e for e in body if e][:max_entries]
        return d

    @staticmethod
    def _index_has_hyperlinks(ix):
        try:
            lf = ix.LevelFormat
            if lf.getCount() < 2:
                return False
            return any(pv.Name == "TokenType" and pv.Value == "TokenHyperlinkStart"
                       for token in lf.getByIndex(1) for pv in token)
        except Exception:
            return None

    @staticmethod
    def _set_hyperlinks(ix, enable):
        lf = ix.LevelFormat
        for lvl in range(1, lf.getCount()):
            tokens = [{pv.Name: pv.Value for pv in token} for token in lf.getByIndex(lvl)]
            new = lof.with_hyperlink_tokens(tokens, enable)
            seq = tuple(tuple(_prop(k, v) for k, v in token.items()) for token in new)
            uno.invoke(lf, "replaceByIndex", (lvl, uno.Any("[][]com.sun.star.beans.PropertyValue", seq)))

    @staticmethod
    def _set_level_styles(ix, level_styles):
        lps = ix.LevelParagraphStyles
        for k in range(min(lps.getCount(), lof.MAX_INDEX_LEVEL)):
            names = tuple(level_styles.get(k + 1, ()))
            uno.invoke(lps, "replaceByIndex", (k, uno.Any("[]string", names)))

    def _configure_index(self, ix, plan, level_styles, hyperlinks):
        info = ix.getPropertySetInfo()
        for op in plan:
            if op[0] == "set" and not info.hasPropertyByName(op[1]):
                raise ValueError(f"this LibreOffice version doesn't support {op[1]} on this kind of index")
        lof.apply_plan(ix, plan)
        if level_styles is not None:
            self._set_level_styles(ix, level_styles)
        if hyperlinks is not None:
            self._set_hyperlinks(ix, hyperlinks)

    @staticmethod
    def _index_options(args):
        return {k: args[k] for k in lof.INDEX_OPTION_KEYS if args.get(k) is not None}

    def list_indexes(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        paras = _paragraphs(doc)
        return {"indexes": [self._describe_index(doc, paras, k, ix, styles)
                            for k, ix in enumerate(self._indexes(doc), 1)]}

    def insert_index(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        kind = lof.check_index_kind(args.get("kind") or "toc")
        opts = self._index_options(args)
        if kind == "toc":
            # A TOC created through the API starts from marks only; Writer's
            # own Insert > Table of Contents builds it from the headings.
            opts.setdefault("from_outline", True)
        plan, level_styles, hyperlinks = lof.index_plan(kind, opts, styles)
        after, before = args.get("after_paragraph"), args.get("before_paragraph")
        if after is not None and before is not None:
            raise ValueError("use after_paragraph or before_paragraph, not both")
        paras = _paragraphs(doc)
        n = len(paras)
        for name, v in (("after_paragraph", after), ("before_paragraph", before)):
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not -n <= v < n):
                raise ValueError(f"{name} {v!r} out of range; document has {n} paragraphs")
        if after is not None and after % n + 1 < n:
            after, before = None, after % n + 1
        for v in (before,):
            if v is not None and self._index_name(paras[v % n]):
                raise ValueError(f"paragraph {v % n} is inside an index; pick a position outside it")

        ix = doc.createInstance(lof.INDEX_KINDS[kind])
        text = doc.getText()
        with _undo_group(doc, "lo-mcp: insert index"):
            if before is not None:
                # An empty paragraph to hold the index, so no existing
                # paragraph is split or absorbed.
                target = paras[before % n]
                cur = text.createTextCursorByRange(target.getStart())
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                holder = _paragraphs(doc)[before % n]
            else:
                cur = text.createTextCursor()
                cur.gotoEnd(False)
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                holder = _paragraphs(doc)[-1]
            lof.apply_plan(holder, lof.NEW_PARAGRAPH_RESET + [lof._set("ParaStyleName", lof.DEFAULT_PARAGRAPH_STYLE)])
            if lof.list_style_of(holder)[1]:
                holder.NumberingStyleName = ""
            point = text.createTextCursorByRange(holder.getStart())
            text.insertTextContent(point, ix, False)
            self._configure_index(ix, plan, level_styles, hyperlinks)
            ix.update()
            self._drop_holder(doc, ix)
        paras = _paragraphs(doc)
        number = next(k for k, other in enumerate(self._indexes(doc), 1) if other.getName() == ix.getName())
        return {"applied": True, "index": self._describe_index(doc, paras, number, ix, styles)}

    def _drop_holder(self, doc, ix):
        """Remove the empty helper paragraph left right after a new index,
        unless it's the document's last paragraph (a document can't end
        inside a section)."""
        try:
            text = doc.getText()
            anchor = ix.getAnchor()
            c = text.createTextCursorByRange(anchor.getEnd())
            if not c.goRight(1, False):
                return
            paras = _paragraphs(doc)
            k = _body_index(doc, paras, c)
            if k is None or k + 1 >= len(paras):
                return
            p = paras[k]
            if p.getString() or self._index_name(p) or self._section_name(p):
                return
            if self._keep_empty_reason(p):
                return
            d = text.createTextCursorByRange(p.getStart())
            d.gotoRange(paras[k + 1].getStart(), True)
            if self._section_name(paras[k + 1]) is None:
                d.setString("")
        except Exception:
            logger.warning("could not drop the helper paragraph after a new index: %s", traceback.format_exc())

    def modify_index(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        number, ix = self._pick_index(doc, args.get("index"))
        kind = lof.index_kind_of(ix)
        opts = self._index_options(args)
        if not opts:
            raise ValueError(f"nothing to change: pass at least one of {sorted(lof.INDEX_OPTION_KEYS)}")
        plan, level_styles, hyperlinks = lof.index_plan(kind, opts, styles)
        with _undo_group(doc, "lo-mcp: modify index"):
            self._configure_index(ix, plan, level_styles, hyperlinks)
            ix.update()
        return {"applied": True, "index": self._describe_index(doc, _paragraphs(doc), number, ix, styles)}

    def update_indexes(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        if args.get("index") is not None:
            picked = [self._pick_index(doc, args["index"])]
        else:
            picked = list(enumerate(self._indexes(doc), 1))
        with _undo_group(doc, "lo-mcp: update indexes"):
            for _, ix in picked:
                ix.update()
        paras = _paragraphs(doc)
        return {"updated": [self._describe_index(doc, paras, k, ix, styles, max_entries=10) for k, ix in picked]}

    def delete_index(self, args):
        doc = self._doc(args["doc_id"])
        number, ix = self._pick_index(doc, args.get("index"))
        name = ix.getName()
        with _undo_group(doc, "lo-mcp: delete index"):
            ix.getAnchor().getText().removeTextContent(ix)
        return {"applied": True, "deleted": name, "index_count": len(self._indexes(doc))}

    # ---- index marks (entries of alphabetical / user indexes, extra TOC entries)

    def _walk_paragraphs(self, doc):
        """(paragraph, body index or None, table location) for body text and table cells, in order."""
        i = 0
        for el in _iter_enum(doc.getText().createEnumeration()):
            if _supports(el, "com.sun.star.text.Paragraph"):
                yield el, i, {}
                i += 1
            elif _supports(el, "com.sun.star.text.TextTable"):
                for cell_name in el.getCellNames():
                    cell = el.getCellByName(cell_name)
                    for p in _iter_enum(cell.createEnumeration()):
                        if _supports(p, "com.sun.star.text.Paragraph"):
                            yield p, None, {"table": el.getName(), "cell": cell_name}

    def _marks(self, doc, kind=None):
        out = []
        for para, i, loc in self._walk_paragraphs(doc):
            for portion in _iter_enum(para.createEnumeration()):
                if getattr(portion, "TextPortionType", None) != "DocumentIndexMark":
                    continue
                if not (portion.IsCollapsed or portion.IsStart):
                    continue
                mark = portion.DocumentIndexMark
                mk = lof.mark_kind_of(mark)
                if kind not in (None, "all") and mk != kind:
                    continue
                out.append((mark, mk, i, loc))
        return out

    @staticmethod
    def _describe_mark(number, mark, kind, i, loc):
        d = {"number": number, "kind": kind}
        try:
            d["text"] = mark.getAnchor().getString()
        except Exception:
            d["text"] = ""
        try:
            d["entry"] = mark.getMarkEntry() or d["text"]
        except Exception:
            pass
        info = mark.getPropertySetInfo()
        for key, prop in (("alternative_text", "AlternativeText"), ("key1", "PrimaryKey"),
                          ("key2", "SecondaryKey"), ("main_entry", "IsMainEntry"),
                          ("level", "Level"), ("user_index_name", "UserIndexName")):
            if info.hasPropertyByName(prop):
                v = mark.getPropertyValue(prop)
                if v not in ("", None) or key in ("main_entry", "level"):
                    d[key] = v
        d["paragraph_index"] = i
        d.update(loc)
        try:
            d["context"] = _context(mark.getAnchor())
        except Exception:
            pass
        return d

    def list_index_marks(self, args):
        doc = self._doc(args["doc_id"])
        kind = args.get("kind") or "all"
        if kind != "all" and kind not in lof.MARK_KINDS:
            raise ValueError(f"kind must be one of {list(lof.MARK_KINDS) + ['all']}")
        marks = self._marks(doc, kind)
        return {"mark_count": len(marks),
                "marks": [self._describe_mark(k, *m) for k, m in enumerate(marks, 1)]}

    def insert_index_mark(self, args):
        doc = self._doc(args["doc_id"])
        kind = args.get("kind") or "alphabetical"
        if kind not in lof.MARK_KINDS:
            raise ValueError(f"kind must be one of {list(lof.MARK_KINDS)}, got {kind!r}")
        entry = args.get("entry")
        if entry is not None and (not isinstance(entry, str) or not entry.strip()):
            raise ValueError("entry must be non-empty text (omit it to index the target text itself)")
        props = []
        for key, prop, kinds in (("key1", "PrimaryKey", ("alphabetical",)),
                                 ("key2", "SecondaryKey", ("alphabetical",)),
                                 ("main_entry", "IsMainEntry", ("alphabetical",)),
                                 ("level", "Level", ("toc", "user")),
                                 ("user_index_name", "UserIndexName", ("user",))):
            v = args.get(key)
            if v is None:
                continue
            if kind not in kinds:
                raise ValueError(f"{key} does not apply to a {kind} mark (only to: {', '.join(kinds)})")
            if key == "level":
                v = lof._check_index_level(v, "level")
            elif key == "main_entry":
                if not isinstance(v, bool):
                    raise ValueError("main_entry must be true or false")
            elif not isinstance(v, str) or not v.strip():
                raise ValueError(f"{key} must be non-empty text")
            props.append((prop, v))
        if args.get("key2") and not args.get("key1"):
            raise ValueError("key2 needs key1")
        ranges = self._target_ranges(doc, args, "write")
        with _undo_group(doc, "lo-mcp: insert index mark"):
            for r in ranges:
                mark = doc.createInstance(lof.MARK_KINDS[kind])
                for prop, v in props:
                    mark.setPropertyValue(prop, v)
                text = r.getText()
                if entry is not None:
                    # an entry that differs from the text: a point mark at the start
                    mark.AlternativeText = entry
                    text.insertTextContent(text.createTextCursorByRange(r.getStart()), mark, False)
                else:
                    # the mark spans the text, which becomes the entry
                    text.insertTextContent(text.createTextCursorByRange(r), mark, True)
        return {"applied": True, "inserted": len(ranges), "texts": [r.getString()[:80] for r in ranges[:20]],
                "hint": "run update_indexes so the indexes show the new entries"}

    def delete_index_marks(self, args):
        doc = self._doc(args["doc_id"])
        kind = args.get("kind") or "all"
        marks = self._marks(doc, kind)
        numbers = args.get("numbers")
        if numbers == "all":
            picked = list(enumerate(marks, 1))
        else:
            if isinstance(numbers, int) and not isinstance(numbers, bool):
                numbers = [numbers]
            if not isinstance(numbers, list) or not numbers:
                raise ValueError("numbers must be a mark number from list_index_marks, a list of them, or 'all'")
            picked = []
            for n in numbers:
                if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= len(marks):
                    raise ValueError(f"mark number {n!r} out of range: there are {len(marks)} (list_index_marks"
                                     + ("" if kind == "all" else f" kind={kind!r}") + ")")
                picked.append((n, marks[n - 1]))
        with _undo_group(doc, "lo-mcp: delete index marks"):
            for _, (mark, *_rest) in reversed(picked):
                mark.getAnchor().getText().removeTextContent(mark)
        return {"applied": True, "deleted": sorted({n for n, _ in picked}),
                "hint": "run update_indexes so the indexes drop the removed entries"}

    # ------------------------------------------------------------------
    # styles
    # ------------------------------------------------------------------

    def get_styles(self, args):
        doc = self._doc(args["doc_id"])
        families = args.get("families")
        if isinstance(families, str):
            families = [families]
        return lof.describe_styles(doc, families, bool(args.get("used_only")))

    # ------------------------------------------------------------------
    # undo
    # ------------------------------------------------------------------

    def _undo_redo(self, args, redo):
        doc = self._doc(args["doc_id"])
        um = doc.getUndoManager()
        steps = int(args.get("steps") or 1)
        if steps < 1:
            raise ValueError("steps must be >= 1")
        done = []
        for _ in range(steps):
            if not (um.isRedoPossible() if redo else um.isUndoPossible()):
                break
            done.append(um.getCurrentRedoActionTitle() if redo else um.getCurrentUndoActionTitle())
            um.redo() if redo else um.undo()
        return {
            "redone" if redo else "undone": done,
            "next_undo": um.getCurrentUndoActionTitle() if um.isUndoPossible() else None,
            "next_redo": um.getCurrentRedoActionTitle() if um.isRedoPossible() else None,
        }

    def undo(self, args):
        return self._undo_redo(args, redo=False)

    def redo(self, args):
        return self._undo_redo(args, redo=True)

    # ------------------------------------------------------------------
    # structured content
    # ------------------------------------------------------------------

    def insert_content(self, args):
        doc = self._doc(args["doc_id"])
        styles = lof.StyleNames(doc)
        specs, lists = lof.plan_blocks(args.get("blocks"), styles)  # all validation up front
        after, before = args.get("after_paragraph"), args.get("before_paragraph")
        if after is not None and before is not None:
            raise ValueError("use after_paragraph or before_paragraph, not both")
        paras = _paragraphs(doc)
        n = len(paras)
        for name, v in (("after_paragraph", after), ("before_paragraph", before)):
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not -n <= v < n):
                raise ValueError(f"{name} {v!r} out of range; document has {n} paragraphs")

        with _undo_group(doc, "lo-mcp: insert content"):
            first = self._write_specs(doc, specs, paras, after, before)
            new_paras = _paragraphs(doc)[first:first + len(specs)]
            for para, spec in zip(new_paras, specs):
                lof.apply_plan(para, lof.NEW_PARAGRAPH_RESET + spec["para_plan"])
                if spec["list"] is None and lof.list_style_of(para)[1]:
                    para.NumberingStyleName = ""  # the paragraph style itself carries a list
                if spec["page_break"]:
                    para.BreakType = BREAK_PAGE_BEFORE
            for g, group in enumerate(lists):
                members = [(new_paras[k], first + k) for k, spec in enumerate(specs) if spec["list"] == g]
                prev = self._previous_list_paragraph(doc, members[0][1]) if group["continue_previous"] else None
                self._apply_list(
                    doc, styles, [p for p, _ in members], kind=group["kind"],
                    number_format=group["number_format"], style_name=group["style_name"], prev=prev,
                    start_value=group["start_value"], level_kinds=group["level_kinds"],
                    levels=[specs[k]["level"] for k, spec in enumerate(specs) if spec["list"] == g],
                )
        return {
            "inserted_paragraphs": len(specs),
            "paragraph_range": [first, first + len(specs) - 1],
            "list_count": len(lists),
        }

    def _write_specs(self, doc, specs, paras, after, before):
        """Write the text of each planned paragraph; returns the body index
        of the first new paragraph. Paragraph-level formatting and lists are
        applied afterwards, by index, once all the text is in place."""
        text = doc.getText()
        if after is not None:
            idx = after % len(paras)
            cur = text.createTextCursorByRange(paras[idx].getEnd())
            text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
            first = idx + 1
        elif before is not None:
            idx = before % len(paras)
            cur = text.createTextCursorByRange(paras[idx].getStart())
            text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
            cur = text.createTextCursorByRange(_paragraphs(doc)[idx].getStart())
            first = idx
        else:
            cur = text.createTextCursor()
            cur.gotoEnd(False)
            if paras and paras[-1].getString() == "" and lof.list_style_of(paras[-1])[1] is False:
                first = len(paras) - 1  # reuse the empty last paragraph
            else:
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                first = len(paras)

        for k, spec in enumerate(specs):
            if k > 0:
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
            # Don't let the new paragraph inherit character attributes from
            # the one it was split off.
            lof.apply_plan(cur, lof.RUN_RESET)
            for run_text, plan in spec["runs"]:
                for j, piece in enumerate(run_text.split("\n")):
                    if j > 0:
                        text.insertControlCharacter(cur, LINE_BREAK, False)
                    if not piece:
                        continue
                    run = text.createTextCursorByRange(cur.getEnd())
                    run.setString(piece)  # leaves `run` spanning the new text
                    lof.apply_plan(run, lof.RUN_RESET + plan)
                    cur = text.createTextCursorByRange(run.getEnd())
        return first


_OPS = {
    name: getattr(WriterOps, name)
    for name in (
        "create_document",
        "open_document",
        "list_documents",
        "get_text",
        "insert_text",
        "set_paragraph_style",
        "get_paragraph_style",
        "list_styles",
        "insert_table",
        "get_table_cell",
        "find_and_replace",
        "save_document",
        "export_document",
        "close_document",
        "find_text",
        "select_text",
        "format_text",
        "get_text_format",
        "format_paragraph",
        "get_paragraph_format",
        "set_list",
        "modify_list",
        "remove_list",
        "get_styles",
        "insert_content",
        "undo",
        "redo",
        "remove_breaks",
        "delete_paragraphs",
        "list_notes",
        "insert_note",
        "edit_note",
        "delete_notes",
        "list_indexes",
        "insert_index",
        "modify_index",
        "update_indexes",
        "delete_index",
        "list_index_marks",
        "insert_index_mark",
        "delete_index_marks",
        "list_tables",
        "get_table",
        "delete_table",
        "modify_table",
        "set_table_cells",
        "insert_table_rows",
        "delete_table_rows",
        "insert_table_columns",
        "delete_table_columns",
    )
}

_ops_instance = None
_ops_lock = threading.Lock()

# How long a request waits for LibreOffice's main thread. The MCP client
# (src/lo_mcp/http_client.py) waits a little longer than this.
MAIN_THREAD_TIMEOUT = 55


class _MainThreadCall(unohelper.Base, XCallback):
    """Runs a function on LibreOffice's main (GUI) thread.

    The HTTP server lives on its own thread, but on macOS anything that
    touches windows - loading or closing a document, a view repainting
    because the text changed - must happen on the main thread: AppKit
    aborts the whole process otherwise ("unexpectedly quit", seen as an
    NSException in the display cycle while a request was loading a
    document). com.sun.star.awt.AsyncCallback posts the call to the main
    thread's event loop, the same way LibreOffice's own UI code does.
    """

    def __init__(self, fn):
        self.fn = fn
        self.done = threading.Event()
        self.result = None
        self.error = None

    def notify(self, data):
        try:
            self.result = self.fn()
        except BaseException as e:  # handed back to the waiting request thread
            self.error = e
        finally:
            self.done.set()


def _on_main_thread(ctx, fn, timeout=MAIN_THREAD_TIMEOUT):
    call = _MainThreadCall(fn)
    async_callback = ctx.ServiceManager.createInstanceWithContext("com.sun.star.awt.AsyncCallback", ctx)
    async_callback.addCallback(call, None)
    if not call.done.wait(timeout):
        raise TimeoutError(
            f"LibreOffice didn't run the operation within {timeout}s - it may be busy or showing a "
            "dialog; close any open dialog and check the document before retrying"
        )
    if call.error is not None:
        raise call.error
    return call.result


class RequestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _respond(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/ping":
            self._respond(200, {"ok": True})
        else:
            self._respond(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.headers.get(REQUIRED_HEADER) is None:
            self._respond(403, {"ok": False, "error": f"missing required {REQUIRED_HEADER} header"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length) or b"{}")
            op = req["op"]
            handler = _OPS.get(op)
            if handler is None:
                raise ValueError(f"unknown op: {op!r}; known: {sorted(_OPS)}")
            try:
                ops, args = _ops_instance, req.get("args", {})
                with _ops_lock:
                    result = _on_main_thread(ops.ctx, lambda: handler(ops, args))
            except AmbiguousTarget as amb:
                result = amb.payload  # not an error: the agent picks an occurrence
            self._respond(200, {"ok": True, "result": result})
        except Exception as e:
            logger.error("request failed: %s\n%s", e, traceback.format_exc())
            self._respond(500, {"ok": False, "error": str(e)})


_server = None
_server_thread = None

_MESSAGES = {
    "it": {
        "started": ("Assistente AI collegato",
                    "Il collegamento è attivo: l'assistente AI può ora leggere e modificare "
                    "i documenti di Writer aperti.\n\nIndirizzo locale: {address} (solo da questo computer)."),
        "already_on": ("Assistente AI collegato",
                       "Il collegamento era già attivo.\n\nIndirizzo locale: {address}."),
        "stopped": ("Assistente AI scollegato",
                    "Il collegamento è disattivato: l'assistente AI non può più accedere ai documenti."),
        "already_off": ("Assistente AI scollegato", "Il collegamento era già disattivato."),
        "status_on": ("Stato del collegamento",
                      "● Attivo\n\nL'assistente AI può leggere e modificare i documenti di Writer aperti.\n"
                      "Indirizzo locale: {address} (solo da questo computer)."),
        "status_off": ("Stato del collegamento",
                       "○ Non attivo\n\nScegli Assistente AI › Attiva il collegamento con l'assistente per consentirgli "
                       "di lavorare sui documenti."),
        "failed": ("Impossibile attivare il collegamento",
                   "Il collegamento non è stato attivato: {error}\n\nForse la porta {address} è già usata "
                   "da un'altra istanza di LibreOffice."),
    },
    "en": {
        "started": ("AI Assistant connected",
                    "The connection is on: the AI assistant can now read and edit the open Writer "
                    "documents.\n\nLocal address: {address} (this computer only)."),
        "already_on": ("AI Assistant connected", "The connection was already on.\n\nLocal address: {address}."),
        "stopped": ("AI Assistant disconnected",
                    "The connection is off: the AI assistant can no longer reach your documents."),
        "already_off": ("AI Assistant disconnected", "The connection was already off."),
        "status_on": ("Connection Status",
                      "● Connected\n\nThe AI assistant can read and edit the open Writer documents.\n"
                      "Local address: {address} (this computer only)."),
        "status_off": ("Connection Status",
                       "○ Not connected\n\nChoose AI Assistant › Connect the AI Assistant to let it work "
                       "on your documents."),
        "failed": ("Could not connect",
                   "The connection could not be turned on: {error}\n\nPort {address} may already be in use "
                   "by another LibreOffice instance."),
    },
}


class LoMcpExtension(unohelper.Base, XJobExecutor, XJob, XServiceInfo):
    def __init__(self, ctx):
        self.ctx = ctx

    def trigger(self, args):
        """XJobExecutor: the "AI Assistant" menu (Addons.xcu). Unlike the
        silent auto-start, a menu choice always answers with a short note."""
        try:
            if args == "start":
                was_running = _server is not None
                self._start()
                self._notify("already_on" if was_running else "started")
            elif args == "stop":
                was_running = _server is not None
                self._stop()
                self._notify("stopped" if was_running else "already_off")
            elif args == "status":
                self._notify("status_on" if _server is not None else "status_off")
        except OSError as e:
            logger.error(traceback.format_exc())
            self._notify("failed", error=str(e), kind="error")
        except Exception:
            logger.error(traceback.format_exc())

    def _ui_language(self):
        try:
            cp = self.ctx.ServiceManager.createInstanceWithContext(
                "com.sun.star.configuration.ConfigurationProvider", self.ctx)
            access = cp.createInstanceWithArguments(
                "com.sun.star.configuration.ConfigurationAccess",
                (_prop("nodepath", "/org.openoffice.Setup/L10N"),))
            return (access.getByName("ooLocale") or "en").split("-")[0].lower()
        except Exception:
            return "en"

    def _notify(self, key, error="", kind="info"):
        lang = "it" if self._ui_language() == "it" else "en"
        title, text = _MESSAGES[lang][key]
        text = text.format(address=f"{HOST}:{PORT}", error=error)
        try:
            smgr = self.ctx.ServiceManager
            desktop = smgr.createInstanceWithContext("com.sun.star.frame.Desktop", self.ctx)
            frame = desktop.getCurrentFrame()
            if frame is None:
                return
            toolkit = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", self.ctx)
            box_type = uno.Enum("com.sun.star.awt.MessageBoxType", "ERRORBOX" if kind == "error" else "INFOBOX")
            box = toolkit.createMessageBox(frame.getContainerWindow(), box_type, 1, title, text)  # 1 = BUTTONS_OK
            box.execute()
            box.dispose()
        except Exception:
            logger.warning("could not show the message box: %s", traceback.format_exc())

    def execute(self, args):
        """XJob: auto-start on the OnStartApp/onFirstVisibleTask events
        (Jobs.xcu). _start() is idempotent, so it's harmless if both events
        fire and call this twice.
        """
        try:
            self._start()
        except Exception:
            logger.error(traceback.format_exc())
        return ()

    def _start(self):
        global _ops_instance, _server, _server_thread
        if _server is not None:
            logger.info("lo-mcp server already running")
            return
        _ops_instance = WriterOps(self.ctx)
        _server = http.server.ThreadingHTTPServer((HOST, PORT), RequestHandler)
        _server_thread = threading.Thread(target=_server.serve_forever, daemon=True)
        _server_thread.start()
        logger.info("lo-mcp server started on http://%s:%s", HOST, PORT)

    def _stop(self):
        global _ops_instance, _server
        if _server is None:
            return
        _server.shutdown()
        _server = None
        _ops_instance = None
        logger.info("lo-mcp server stopped")

    def getImplementationName(self):
        return IMPLEMENTATION_NAME

    def supportsService(self, name):
        return name in SERVICE_NAMES

    def getSupportedServiceNames(self):
        return SERVICE_NAMES


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(
    LoMcpExtension, IMPLEMENTATION_NAME, SERVICE_NAMES
)
