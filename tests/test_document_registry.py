"""Unit tests for WriterOps' document registry, against a fake UNO desktop.

The extension module normally only imports inside soffice (it needs `uno`,
`unohelper` and the `com.sun.star.*` modules), so those are stubbed (see
conftest.py).
This lets the registry logic — GUI-opened document discovery, stable
doc_ids, pruning of closed documents, open_document reuse — run anywhere,
without LibreOffice.
"""

import os
import types
import urllib.request

import pytest

# The `ext` fixture (the extension module, imported against stubbed UNO
# modules) lives in conftest.py.


class DisposedException(Exception):
    pass


class FakeDoc:
    """A document model. `uid=None` simulates a model without RuntimeUID."""

    _counter = 0

    def __init__(self, desktop, url="", title=None, writer=True, uid=True):
        FakeDoc._counter += 1
        self.desktop = desktop
        self.url = url
        self.title = title or (os.path.basename(url) if url else f"Untitled {FakeDoc._counter}")
        self.writer = writer
        self.uid = str(FakeDoc._counter) if uid else None
        self.modified = False
        self.closed = False

    def _check(self):
        if self.closed:
            raise DisposedException("disposed")

    @property
    def RuntimeUID(self):
        self._check()
        if self.uid is None:
            raise AttributeError("RuntimeUID")
        return self.uid

    def supportsService(self, name):
        return self.writer and name == "com.sun.star.text.TextDocument"

    def getURL(self):
        self._check()
        return self.url

    def getTitle(self):
        self._check()
        return self.title

    def isModified(self):
        self._check()
        return self.modified

    def getCurrentController(self):
        raise RuntimeError("no window in tests")

    def close(self, deliver_ownership):
        self.desktop.close_by_user(self)


class Proxy:
    """Mimics PyUNO handing out a fresh Python wrapper per enumeration:
    a different Python object each time, equal (==) to other wrappers of the
    same UNO object."""

    def __init__(self, doc):
        object.__setattr__(self, "_doc", doc)

    def __getattr__(self, name):
        return getattr(self._doc, name)

    def __eq__(self, other):
        return isinstance(other, Proxy) and other._doc is self._doc

    __hash__ = None


class FakeEnum:
    def __init__(self, items):
        self._items = list(items)

    def hasMoreElements(self):
        return bool(self._items)

    def nextElement(self):
        return self._items.pop(0)


class FakeDesktop:
    def __init__(self):
        self.components = []
        self.current = None
        self.loads = []

    # -- what the user does in the GUI --
    def open_by_user(self, url="", **kw):
        doc = FakeDoc(self, url=url, **kw)
        self.components.append(doc)
        self.current = doc
        return doc

    def close_by_user(self, doc):
        doc.closed = True
        self.components.remove(doc)
        if self.current is doc:
            self.current = self.components[-1] if self.components else None

    # -- UNO API --
    def getComponents(self):
        components = self.components

        class _Access:
            def createEnumeration(self):
                return FakeEnum(Proxy(d) for d in components)

        return _Access()

    def getCurrentComponent(self):
        return Proxy(self.current) if self.current else None

    def loadComponentFromURL(self, url, target, flags, props):
        self.loads.append(url)
        return Proxy(self.open_by_user("" if url.startswith("private:") else url))


@pytest.fixture
def desktop():
    return FakeDesktop()


@pytest.fixture
def ops(ext, desktop):
    class _Smgr:
        def createInstanceWithContext(self, name, ctx):
            assert name == "com.sun.star.frame.Desktop"
            return desktop

    ctx = types.SimpleNamespace(ServiceManager=_Smgr())
    return ext.WriterOps(ctx)


def _file_url(path):
    return "file://" + urllib.request.pathname2url(str(path))


def _docs(ops):
    return ops.list_documents({})["documents"]


def test_lists_documents_opened_in_gui_including_unsaved(ops, desktop, tmp_path):
    f = tmp_path / "report.odt"
    f.write_bytes(b"")
    desktop.open_by_user(_file_url(f))
    desktop.open_by_user()  # never saved

    docs = _docs(ops)
    assert len(docs) == 2
    saved, unsaved = docs
    assert saved["title"] == "report.odt"
    assert saved["path"] == str(f)
    assert saved["url"] == _file_url(f)
    assert unsaved["title"].startswith("Untitled")
    assert unsaved["path"] is None
    assert unsaved["url"] == ""
    assert all(d["doc_id"] for d in docs)
    assert len({d["doc_id"] for d in docs}) == 2


def test_auto_assigned_doc_ids_are_usable(ops, desktop):
    desktop.open_by_user(title="mine")
    doc_id = _docs(ops)[0]["doc_id"]
    assert ops._doc(doc_id).getTitle() == "mine"


def test_doc_ids_are_stable_and_not_duplicated(ops, desktop):
    desktop.open_by_user()
    created = ops.create_document({})["doc_id"]
    first = _docs(ops)
    second = _docs(ops)
    assert [d["doc_id"] for d in first] == [d["doc_id"] for d in second]
    assert len(first) == 2
    assert [d["doc_id"] for d in first].count(created) == 1


def test_identity_falls_back_to_uno_equality_without_runtime_uid(ops, desktop):
    desktop.open_by_user(uid=False)
    ids = {d["doc_id"] for d in _docs(ops)}
    assert ids == {d["doc_id"] for d in _docs(ops)}
    assert len(ids) == 1


def test_documents_closed_in_gui_are_pruned(ops, desktop):
    keep = desktop.open_by_user(title="keep")
    gone = desktop.open_by_user(title="gone")
    ids = {d["title"]: d["doc_id"] for d in _docs(ops)}

    desktop.close_by_user(gone)
    docs = _docs(ops)
    assert [d["title"] for d in docs] == ["keep"]
    assert docs[0]["doc_id"] == ids["keep"]
    with pytest.raises(KeyError):
        ops._doc(ids["gone"])
    assert keep in desktop.components


def test_non_writer_documents_are_not_auto_registered(ops, desktop):
    desktop.open_by_user(title="sheet.ods", writer=False)
    desktop.open_by_user(title="letter.odt")
    assert [d["title"] for d in _docs(ops)] == ["letter.odt"]


def test_active_flag_follows_current_component(ops, desktop):
    a = desktop.open_by_user(title="a")
    desktop.open_by_user(title="b")
    assert {d["title"]: d["active"] for d in _docs(ops)} == {"a": False, "b": True}
    desktop.current = a
    assert {d["title"]: d["active"] for d in _docs(ops)} == {"a": True, "b": False}
    desktop.current = None
    assert not any(d["active"] for d in _docs(ops))


def test_open_document_reuses_document_already_open_in_gui(ops, desktop, tmp_path):
    f = tmp_path / "shared.odt"
    f.write_bytes(b"")
    desktop.open_by_user(_file_url(f))
    listed = _docs(ops)[0]["doc_id"]

    result = ops.open_document({"path": str(f)})
    assert result == {"doc_id": listed, "path": str(f), "reused": True}
    assert desktop.loads == []
    assert len(_docs(ops)) == 1


def test_open_document_reuses_even_before_first_listing(ops, desktop, tmp_path):
    f = tmp_path / "shared.odt"
    f.write_bytes(b"")
    desktop.open_by_user(_file_url(f))
    result = ops.open_document({"path": str(f)})
    assert result["reused"] is True
    assert [d["doc_id"] for d in _docs(ops)] == [result["doc_id"]]


def test_open_document_twice_returns_same_id(ops, desktop, tmp_path):
    f = tmp_path / "twice.odt"
    f.write_bytes(b"")
    first = ops.open_document({"path": str(f)})
    second = ops.open_document({"path": str(f)})
    assert first["reused"] is False
    assert second["reused"] is True
    assert first["doc_id"] == second["doc_id"]
    assert len(desktop.loads) == 1


def test_open_document_matches_same_file_through_symlink(ops, desktop, tmp_path):
    f = tmp_path / "real.odt"
    f.write_bytes(b"")
    link = tmp_path / "link.odt"
    link.symlink_to(f)
    desktop.open_by_user(_file_url(f))
    assert ops.open_document({"path": str(link)})["reused"] is True
    assert desktop.loads == []


def test_open_document_loads_when_not_open(ops, desktop, tmp_path):
    f = tmp_path / "new.odt"
    f.write_bytes(b"")
    result = ops.open_document({"path": str(f)})
    assert result["reused"] is False
    assert desktop.loads == [_file_url(f)]
    assert [d["doc_id"] for d in _docs(ops)] == [result["doc_id"]]


def test_close_document_forgets_doc_id(ops, desktop):
    doc_id = ops.create_document({})["doc_id"]
    assert ops.close_document({"doc_id": doc_id}) == {"closed": doc_id}
    assert _docs(ops) == []
    with pytest.raises(KeyError):
        ops._doc(doc_id)
