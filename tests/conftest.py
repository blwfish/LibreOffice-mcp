"""Shared fixtures.

`ext` / `lof`: the LibreOffice extension modules imported *outside*
LibreOffice, against minimal stand-ins for `uno`, `unohelper` and the
`com.sun.star.*` modules, so pure logic (registry, parsers, planners) can be
unit-tested anywhere. Anything that needs real UNO behaviour is covered by
the integration tests instead.
"""

import importlib
import sys
import types
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

PYTHONPATH = Path(__file__).resolve().parent.parent / "extension" / "pythonpath"


class Enum:
    """Stand-in for uno.Enum: PyUNO exposes the member name as .value."""

    def __init__(self, type_name, value):
        self.typeName, self.value = type_name, value

    def __eq__(self, other):
        return isinstance(other, Enum) and (self.typeName, self.value) == (other.typeName, other.value)

    def __hash__(self):
        return hash((self.typeName, self.value))

    def __repr__(self):
        return f"<Enum {self.typeName}.{self.value}>"


class Any:
    def __init__(self, type_name, value):
        self.type, self.value = type_name, value


def _stub_modules():
    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        return m

    def enum_mod(type_name, *members):
        return mod(type_name, **{m: Enum(type_name, m) for m in members})

    class _Base:
        pass

    class _ImplementationHelper:
        def addImplementation(self, *args):
            pass

    class _PropertyValue:
        Name = None
        Value = None

    def system_path_to_file_url(path):
        return "file://" + urllib.request.pathname2url(path)

    def file_url_to_system_path(url):
        return urllib.request.url2pathname(urllib.parse.urlparse(url).path)

    def create_uno_struct(type_name):
        return types.SimpleNamespace(typeName=type_name)

    def invoke(obj, method, args):
        # Unwrap uno.Any like the real bridge does.
        return getattr(obj, method)(*[a.value if isinstance(a, Any) else a for a in args])

    return {
        "uno": mod(
            "uno",
            systemPathToFileUrl=system_path_to_file_url,
            fileUrlToSystemPath=file_url_to_system_path,
            createUnoStruct=create_uno_struct,
            Any=Any,
            Enum=Enum,
            invoke=invoke,
        ),
        "unohelper": mod("unohelper", Base=_Base, ImplementationHelper=_ImplementationHelper),
        "com": mod("com"),
        "com.sun": mod("com.sun"),
        "com.sun.star": mod("com.sun.star"),
        "com.sun.star.task": mod("com.sun.star.task", XJobExecutor=type("XJobExecutor", (), {}), XJob=type("XJob", (), {})),
        "com.sun.star.lang": mod("com.sun.star.lang", XServiceInfo=type("XServiceInfo", (), {})),
        "com.sun.star.beans": mod("com.sun.star.beans", PropertyValue=_PropertyValue),
        "com.sun.star.awt": mod("com.sun.star.awt", XCallback=type("XCallback", (), {})),
        # FontWeight is a constants group (plain floats), FontSlant an enum.
        "com.sun.star.awt.FontWeight": mod("com.sun.star.awt.FontWeight", BOLD=150.0, NORMAL=100.0),
        "com.sun.star.awt.FontSlant": enum_mod("com.sun.star.awt.FontSlant", "NONE", "ITALIC"),
        "com.sun.star.awt.FontUnderline": mod("com.sun.star.awt.FontUnderline", SINGLE=1),
        "com.sun.star.text": mod("com.sun.star.text"),
        "com.sun.star.text.ControlCharacter": mod("com.sun.star.text.ControlCharacter", LINE_BREAK=1, PARAGRAPH_BREAK=0),
        "com.sun.star.style": mod("com.sun.star.style"),
        "com.sun.star.style.BreakType": enum_mod("com.sun.star.style.BreakType", "NONE", "PAGE_BEFORE", "PAGE_AFTER"),
        "com.sun.star.style.ParagraphAdjust": enum_mod(
            "com.sun.star.style.ParagraphAdjust", "LEFT", "RIGHT", "BLOCK", "CENTER", "STRETCH"
        ),
    }


@pytest.fixture(scope="session")
def _extension_modules():
    with pytest.MonkeyPatch.context() as mp:
        for name, module in _stub_modules().items():
            mp.setitem(sys.modules, name, module)
        # Don't leave a __pycache__ inside extension/pythonpath (it would end up in the .oxt).
        mp.setattr(sys, "dont_write_bytecode", True)
        mp.syspath_prepend(str(PYTHONPATH))
        for name in ("lo_mcp_format", "lo_mcp_extension"):
            mp.delitem(sys.modules, name, raising=False)
        lof = importlib.import_module("lo_mcp_format")
        ext = importlib.import_module("lo_mcp_extension")
        yield ext, lof
        for name in ("lo_mcp_format", "lo_mcp_extension"):
            sys.modules.pop(name, None)


@pytest.fixture(scope="session")
def ext(_extension_modules):
    return _extension_modules[0]


@pytest.fixture(scope="session")
def lof(_extension_modules):
    return _extension_modules[1]
