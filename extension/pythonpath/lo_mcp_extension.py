"""lo-mcp LibreOffice extension.

Runs INSIDE the soffice process (loaded via LibreOffice's own Python UNO
component mechanism), so it uses LibreOffice's own already-initialized
interpreter and `ctx` — no subprocess, no cross-interpreter `import uno`.
Exposes a small local HTTP server so an external, unconstrained MCP client
process can drive Writer without ever spawning or dlopen-ing anything
belonging to the signed LibreOffice app bundle.

Started manually via Tools > lo-mcp > Start Server (see Addons.xcu) rather
than auto-starting on launch, so the HTTP port is only open when you
actually want it.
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
from com.sun.star.task import XJobExecutor
from com.sun.star.task import XJob
from com.sun.star.lang import XServiceInfo
from com.sun.star.beans import PropertyValue
from com.sun.star.awt.FontWeight import BOLD as FONT_WEIGHT_BOLD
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
# JobExecutor: the Tools > lo-mcp menu (Addons.xcu) dispatches
# service:net.blw.lomcp.Extension?start / ?stop to trigger().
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


def _cell_name(row, col):
    # UNO TextTable cell names are column-letter + 1-based row, e.g. "A1".
    # Callers already reject cols > 26 before this runs.
    return f"{chr(ord('A') + col)}{row + 1}"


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

    All calls arrive on the HTTP server's request thread, not the UNO
    "main" thread. LibreOffice's UNO proxies serialize access via their own
    bridge locking, so this is the same threading model LibreOffice's own
    Basic IDE and other in-process automation use — fine for the simple
    sequential text ops here, but not a guarantee for arbitrarily heavy
    concurrent access.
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

    def insert_table(self, args):
        doc = self._doc(args["doc_id"])
        rows = int(args["rows"])
        cols = int(args["cols"])
        if rows < 1 or cols < 1:
            raise ValueError(f"rows and cols must both be >= 1, got rows={rows} cols={cols}")
        if cols > 26:
            raise ValueError(f"insert_table supports at most 26 columns, got cols={cols}")
        data = args.get("data")
        header = bool(args.get("header", False))

        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(rows, cols)
        text = doc.getText()
        cursor = text.createTextCursor()
        cursor.gotoEnd(False)
        text.insertTextContent(cursor, table, False)

        if data:
            for r, row_values in enumerate(data[:rows]):
                for c, value in enumerate(row_values[:cols]):
                    table.getCellByName(_cell_name(r, c)).setString(str(value))

        if header:
            for c in range(cols):
                cell = table.getCellByName(_cell_name(0, c))
                cell_cursor = cell.getText().createTextCursor()
                cell_cursor.gotoStart(False)
                cell_cursor.gotoEnd(True)
                cell_cursor.CharWeight = FONT_WEIGHT_BOLD

        return {"ok": True, "name": table.getName(), "rows": rows, "cols": cols}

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
    )
}

_ops_instance = None
_ops_lock = threading.Lock()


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
                with _ops_lock:
                    result = handler(_ops_instance, req.get("args", {}))
            except AmbiguousTarget as amb:
                result = amb.payload  # not an error: the agent picks an occurrence
            self._respond(200, {"ok": True, "result": result})
        except Exception as e:
            logger.error("request failed: %s\n%s", e, traceback.format_exc())
            self._respond(500, {"ok": False, "error": str(e)})


_server = None
_server_thread = None


class LoMcpExtension(unohelper.Base, XJobExecutor, XJob, XServiceInfo):
    def __init__(self, ctx):
        self.ctx = ctx

    def trigger(self, args):
        """XJobExecutor: manual start/stop from the Tools > lo-mcp menu."""
        try:
            if args == "start":
                self._start()
            elif args == "stop":
                self._stop()
        except Exception:
            logger.error(traceback.format_exc())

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
