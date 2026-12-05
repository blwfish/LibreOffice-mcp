"""Writer formatting helpers for lo-mcp: characters, paragraphs, lists, styles.

Everything here works through the UNO API on live document objects — no
ODF/XML manipulation. The public shape is "plans": user-facing arguments are
validated and translated into a list of property operations *before* the
document is touched, so a bad argument (unknown style, malformed colour,
...) never leaves a half-applied change behind.

A plan is a list of tuples:
    ("set", PropertyName, value, optional)   -> setPropertyValue
    ("reset", PropertyName)                  -> setPropertyToDefault, i.e.
                                                remove the *direct* attribute
                                                so the style's value shows
"""

import difflib
import re

import uno
from com.sun.star.awt.FontSlant import ITALIC as SLANT_ITALIC
from com.sun.star.awt.FontSlant import NONE as SLANT_NONE
from com.sun.star.awt.FontWeight import BOLD as WEIGHT_BOLD
from com.sun.star.awt.FontWeight import NORMAL as WEIGHT_NORMAL
from com.sun.star.style.BreakType import NONE as BREAK_NONE
from com.sun.star.style.BreakType import PAGE_AFTER as BREAK_PAGE_AFTER
from com.sun.star.style.BreakType import PAGE_BEFORE as BREAK_PAGE_BEFORE
from com.sun.star.style.ParagraphAdjust import BLOCK as ADJUST_BLOCK
from com.sun.star.style.ParagraphAdjust import CENTER as ADJUST_CENTER
from com.sun.star.style.ParagraphAdjust import LEFT as ADJUST_LEFT
from com.sun.star.style.ParagraphAdjust import RIGHT as ADJUST_RIGHT


# --------------------------------------------------------------------------
# small value parsers (pure Python, unit-tested offline)
# --------------------------------------------------------------------------

# UNO lengths are in 1/100 mm ("hmm").
_UNIT_HMM = {"cm": 1000.0, "mm": 100.0, "in": 2540.0, "pt": 2540.0 / 72.0}
_LENGTH_RE = re.compile(r"^\s*(-?\d+(?:[.,]\d+)?|-?[.,]\d+)\s*(cm|mm|in|pt)?\s*$", re.IGNORECASE)


def parse_length(value, default_unit="cm"):
    """Number (default_unit) or string like '1.5cm', '12pt', '10mm', '0.5in' -> 1/100 mm."""
    if isinstance(value, bool):
        raise ValueError(f"invalid length {value!r}")
    if isinstance(value, (int, float)):
        return int(round(value * _UNIT_HMM[default_unit]))
    m = _LENGTH_RE.match(str(value))
    if not m:
        raise ValueError(
            f"invalid length {value!r}; use a number (in {default_unit}) or a string such as "
            "'1.5cm', '12pt', '10mm', '0.5in'"
        )
    number = float(m.group(1).replace(",", "."))
    return int(round(number * _UNIT_HMM[(m.group(2) or default_unit).lower()]))


def hmm_to_cm(value):
    return None if value is None else round(value / 1000.0, 3)


_NAMED_COLORS = {
    "black": 0x000000, "white": 0xFFFFFF, "red": 0xFF0000, "darkred": 0x8B0000,
    "green": 0x008000, "darkgreen": 0x006400, "lime": 0x00FF00, "blue": 0x0000FF,
    "darkblue": 0x00008B, "navy": 0x000080, "yellow": 0xFFFF00, "orange": 0xFFA500,
    "purple": 0x800080, "magenta": 0xFF00FF, "pink": 0xFFC0CB, "cyan": 0x00FFFF,
    "teal": 0x008080, "brown": 0xA52A2A, "gray": 0x808080, "grey": 0x808080,
    "lightgray": 0xD3D3D3, "lightgrey": 0xD3D3D3, "darkgray": 0x404040, "darkgrey": 0x404040,
}
_RESET_WORDS = {"", "auto", "automatic", "none", "default", "no", "off"}


def parse_color(value):
    """'#RRGGBB', 'RRGGBB', '#RGB' or a basic CSS name -> 0xRRGGBB int.

    Returns None for 'auto'/'none'/'default' (meaning: remove the direct
    colour so the style's colour shows again).
    """
    s = str(value).strip().lower()
    if s in _RESET_WORDS:
        return None
    if s in _NAMED_COLORS:
        return _NAMED_COLORS[s]
    h = s[1:] if s.startswith("#") else s
    if re.fullmatch(r"[0-9a-f]{3}", h):
        h = "".join(c * 2 for c in h)
    if re.fullmatch(r"[0-9a-f]{6}", h):
        return int(h, 16)
    raise ValueError(f"invalid colour {value!r}; use '#RRGGBB', '#RGB', a basic colour name, or 'auto'")


def color_to_hex(value):
    if value is None:
        return None
    value = int(value)
    if value < 0 or value > 0xFFFFFF:  # COL_AUTO (-1 / 0xFFFFFFFF) and transparent colours
        return None
    return f"#{value:06X}"


def _enum_name(value):
    # PyUNO wraps IDL enums as uno.Enum (".value" is the member name); some
    # Writer properties (ParaAdjust) come back as plain ints instead.
    return getattr(value, "value", value)


# com.sun.star.style.LineSpacingMode
LS_PROP, LS_MINIMUM, LS_LEADING, LS_FIX = 0, 1, 2, 3
_LS_MODE_WORDS = {
    "proportional": LS_PROP, "prop": LS_PROP,
    "at_least": LS_MINIMUM, "atleast": LS_MINIMUM, "minimum": LS_MINIMUM, "min": LS_MINIMUM,
    "leading": LS_LEADING,
    "exact": LS_FIX, "exactly": LS_FIX, "fixed": LS_FIX, "fix": LS_FIX,
}
_LS_NAMED = {"single": 100, "one_and_half": 150, "1.5": 150, "double": 200}


def parse_line_spacing(value):
    """-> (mode, height). height is a percentage for proportional spacing,
    1/100 mm otherwise.

    Accepted: a multiplier number (1, 1.15, 1.5, 2), 'single', 'double',
    'one_and_half', '115%', or '<mode> <length>' with mode one of exact,
    at_least, leading (e.g. 'exact 14pt', 'at_least 0.5cm').
    """
    if isinstance(value, bool):
        raise ValueError(f"invalid line_spacing {value!r}")
    if isinstance(value, (int, float)):
        if not 0 < value <= 10:
            raise ValueError("numeric line_spacing is a multiplier between 0 and 10 (e.g. 1.15); use '150%' for percent")
        return LS_PROP, int(round(value * 100))
    s = str(value).strip().lower()
    if s in _LS_NAMED:
        return LS_PROP, _LS_NAMED[s]
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*%", s)
    if m:
        return LS_PROP, int(round(float(m.group(1).replace(",", "."))))
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)", s)
    if m:
        return parse_line_spacing(float(m.group(1).replace(",", ".")))
    m = re.fullmatch(r"([a-z_]+)\s*[: ]\s*(.+)", s)
    if m and m.group(1) in _LS_MODE_WORDS:
        mode = _LS_MODE_WORDS[m.group(1)]
        if mode == LS_PROP:
            return parse_line_spacing(m.group(2))
        return mode, parse_length(m.group(2), default_unit="pt")
    raise ValueError(
        f"invalid line_spacing {value!r}; use e.g. 1.15, 'double', '150%', 'exact 14pt', 'at_least 12pt'"
    )


def format_line_spacing(ls):
    if ls is None:
        return None
    mode, height = int(ls.Mode), int(ls.Height)
    if mode == LS_PROP:
        return f"{height}%"
    name = {LS_MINIMUM: "at_least", LS_LEADING: "leading", LS_FIX: "exact"}.get(mode, str(mode))
    return f"{name} {round(height * 72.0 / 2540.0, 1)}pt"


# --------------------------------------------------------------------------
# styles: programmatic vs. localized display names
# --------------------------------------------------------------------------

# Friendly family aliases -> UNO style family names.
STYLE_FAMILIES = {
    "paragraph": "ParagraphStyles",
    "character": "CharacterStyles",
    "page": "PageStyles",
    "list": "NumberingStyles",
}
_FAMILY_LABEL = {v: k for k, v in STYLE_FAMILIES.items()}
_PARA_CATEGORY = {0: "text", 1: "chapter", 2: "list", 3: "index", 4: "extra", 5: "html"}


class StyleNames:
    """Resolves style names independent of the UI language.

    The UNO API identifies styles by *programmatic* names, which are the
    English built-in names regardless of the installation language
    ("Heading 1"), while users and documents see *display* names ("Titolo
    1" in an Italian UI). Accept either, always hand UNO the programmatic one.
    """

    def __init__(self, doc):
        self._families = doc.getStyleFamilies()
        self._display = {}  # family -> {programmatic: display}

    def _table(self, family):
        if family not in self._display:
            fam = self._families.getByName(family)
            table = {}
            for name in fam.getElementNames():
                try:
                    table[name] = fam.getByName(name).DisplayName or name
                except Exception:
                    table[name] = name
            self._display[family] = table
        return self._display[family]

    def exists(self, family, name):
        return name in self._table(family)

    def resolve(self, family, name):
        table = self._table(family)
        if name in table:
            return name
        for prog, disp in table.items():
            if disp == name:
                return prog
        folded = name.casefold()
        for prog, disp in table.items():
            if prog.casefold() == folded or disp.casefold() == folded:
                return prog
        candidates = sorted(set(table) | set(table.values()))
        close = difflib.get_close_matches(name, candidates, n=5, cutoff=0.5)
        hint = f" Did you mean: {', '.join(repr(c) for c in close)}?" if close else ""
        label = _FAMILY_LABEL.get(family, family)
        raise ValueError(f"no {label} style named {name!r} in this document.{hint} Use get_styles to list them.")

    def display(self, family, name):
        if not name:
            return None
        return self._table(family).get(name, name)


def describe_styles(doc, families=None, used_only=False):
    out = {}
    all_families = doc.getStyleFamilies()
    for label in families or STYLE_FAMILIES:
        if label not in STYLE_FAMILIES:
            raise ValueError(f"unknown style family {label!r}; use one of {sorted(STYLE_FAMILIES)}")
        fam = all_families.getByName(STYLE_FAMILIES[label])
        entries = []
        for name in fam.getElementNames():
            style = fam.getByName(name)
            try:
                in_use = bool(style.isInUse())
            except Exception:
                in_use = None
            if used_only and not in_use:
                continue
            if _get(style, "Hidden"):
                continue
            entry = {
                "name": name,
                "display_name": _get(style, "DisplayName") or name,
                "in_use": in_use,
                "user_defined": bool(_call(style, "isUserDefined")),
            }
            parent = _get(style, "ParentStyle")
            if parent:
                entry["parent"] = parent
            if label == "paragraph":
                cat = _get(style, "Category")
                if cat is not None:
                    entry["category"] = _PARA_CATEGORY.get(int(cat), str(cat))
                outline = _get(style, "OutlineLevel")
                if outline:
                    entry["outline_level"] = int(outline)
            entries.append(entry)
        entries.sort(key=lambda e: e["display_name"].casefold())
        out[label] = entries
    return out


def _get(obj, name, default=None):
    try:
        return obj.getPropertyValue(name)
    except Exception:
        return default


def _call(obj, method, default=None):
    try:
        return getattr(obj, method)()
    except Exception:
        return default


# --------------------------------------------------------------------------
# plans
# --------------------------------------------------------------------------

def apply_plan(obj, plan):
    info = obj.getPropertySetInfo()
    pending = []

    def flush():
        # Consecutive resets go in one setPropertiesToDefault call; if the
        # object rejects one name, fall back to one by one (a reset is
        # best-effort by nature: "no direct attribute" may already hold).
        if not pending:
            return
        names = tuple(pending)
        pending.clear()
        try:
            obj.setPropertiesToDefault(names)
            return
        except Exception:
            pass
        for n in names:
            try:
                obj.setPropertyToDefault(n)
            except Exception:
                pass

    for op in plan:
        if op[0] == "reset":
            if info.hasPropertyByName(op[1]):
                pending.append(op[1])
            continue
        flush()
        _, name, value, optional = op
        if optional and not info.hasPropertyByName(name):
            continue
        obj.setPropertyValue(name, value)
    flush()


def _set(name, value, optional=False):
    return ("set", name, value, optional)


def _reset(name):
    return ("reset", name)


# ---- characters ----------------------------------------------------------

UNDERLINE_STYLES = {"none": 0, "single": 1, "double": 2, "dotted": 3, "dash": 5, "wave": 10, "bold": 12}
_UNDERLINE_NAMES = {v: k for k, v in UNDERLINE_STYLES.items()}
STRIKE_STYLES = {"none": 0, "single": 1, "double": 2, "bold": 4, "slash": 5, "x": 6}
_STRIKE_NAMES = {v: k for k, v in STRIKE_STYLES.items()}
POSITIONS = ("normal", "superscript", "subscript")

CHAR_FORMAT_KEYS = (
    "bold", "italic", "underline", "strikethrough", "color", "highlight",
    "font_name", "font_size", "position", "hyperlink", "char_style",
)

# What "clear direct formatting" resets. Deliberately excludes hyperlinks,
# character styles, language and paragraph attributes: like Writer's own
# Format > Clear Direct Formatting, it strips manual character formatting
# so the text shows its styles again, without unlinking or restyling.
CHAR_DIRECT_PROPS = (
    "CharAutoEscapement", "CharBackColor", "CharBackTransparent", "CharCaseMap",
    "CharColor", "CharContoured", "CharCrossedOut", "CharEscapement",
    "CharEscapementHeight", "CharFontCharSet", "CharFontFamily", "CharFontName",
    "CharFontPitch", "CharFontStyleName", "CharFontCharSetAsian", "CharFontFamilyAsian",
    "CharFontNameAsian", "CharFontPitchAsian", "CharFontStyleNameAsian",
    "CharFontCharSetComplex", "CharFontFamilyComplex", "CharFontNameComplex",
    "CharFontPitchComplex", "CharFontStyleNameComplex", "CharHeight", "CharHeightAsian",
    "CharHeightComplex", "CharHighlight", "CharKerning", "CharOverline", "CharOverlineColor",
    "CharOverlineHasColor", "CharPosture", "CharPostureAsian", "CharPostureComplex",
    "CharRelief", "CharRotation", "CharScaleWidth", "CharShadowed", "CharStrikeout",
    "CharTransparence", "CharUnderline", "CharUnderlineColor", "CharUnderlineHasColor",
    "CharWeight", "CharWeightAsian", "CharWeightComplex", "CharWordMode",
)


def _bool_or_style(value, styles, what):
    if value is True:
        return styles["single"]
    if value is False or value is None:
        return styles["none"]
    key = str(value).strip().lower()
    if key in ("true", "yes"):
        return styles["single"]
    if key in ("false", "no"):
        return styles["none"]
    if key not in styles:
        raise ValueError(f"invalid {what} {value!r}; use true/false or one of {sorted(styles)}")
    return styles[key]


def char_plan(fmt, styles, clear=False):
    """fmt: subset of CHAR_FORMAT_KEYS; None values mean 'leave unchanged'."""
    plan = []
    if clear:
        plan += [_reset(n) for n in CHAR_DIRECT_PROPS]
    unknown = set(fmt) - set(CHAR_FORMAT_KEYS)
    if unknown:
        raise ValueError(f"unknown character format keys {sorted(unknown)}; known: {list(CHAR_FORMAT_KEYS)}")
    f = {k: v for k, v in fmt.items() if v is not None}

    if "bold" in f:
        w = WEIGHT_BOLD if f["bold"] else WEIGHT_NORMAL
        plan += [_set("CharWeight", w), _set("CharWeightAsian", w, True), _set("CharWeightComplex", w, True)]
    if "italic" in f:
        p = SLANT_ITALIC if f["italic"] else SLANT_NONE
        plan += [_set("CharPosture", p), _set("CharPostureAsian", p, True), _set("CharPostureComplex", p, True)]
    if "underline" in f:
        plan.append(_set("CharUnderline", _bool_or_style(f["underline"], UNDERLINE_STYLES, "underline")))
    if "strikethrough" in f:
        plan.append(_set("CharStrikeout", _bool_or_style(f["strikethrough"], STRIKE_STYLES, "strikethrough")))
    if "color" in f:
        c = parse_color(f["color"])
        plan.append(_reset("CharColor") if c is None else _set("CharColor", c))
    if "highlight" in f:
        c = parse_color(f["highlight"])
        if c is None:
            plan += [_reset("CharHighlight"), _reset("CharBackColor"), _reset("CharBackTransparent")]
        else:
            # Same attribute Writer's "Character Highlighting Color" toolbar
            # button writes; CharHighlight is the separate DOCX-import one,
            # cleared so the new colour isn't hidden under an old one.
            plan += [_reset("CharHighlight"), _set("CharBackTransparent", False, True), _set("CharBackColor", c)]
    if "font_name" in f:
        name = str(f["font_name"]).strip()
        if not name:
            raise ValueError("font_name must not be empty")
        plan.append(_set("CharFontName", name))
    if "font_size" in f:
        size = float(f["font_size"])
        if not 1 <= size <= 999:
            raise ValueError(f"font_size {size} out of range (points, 1-999)")
        plan += [_set("CharHeight", size), _set("CharHeightAsian", size, True), _set("CharHeightComplex", size, True)]
    if "position" in f:
        pos = str(f["position"]).strip().lower()
        if pos not in POSITIONS:
            raise ValueError(f"invalid position {f['position']!r}; use one of {list(POSITIONS)}")
        if pos == "normal":
            plan += [_reset("CharEscapement"), _reset("CharEscapementHeight"), _reset("CharAutoEscapement")]
        else:
            # Writer's own defaults: 58 % size, automatic raise/lower.
            plan += [
                _set("CharEscapement", 33 if pos == "superscript" else -33),
                _set("CharEscapementHeight", 58),
                _set("CharAutoEscapement", True, True),
            ]
    if "hyperlink" in f:
        url = str(f["hyperlink"]).strip()
        if url:
            plan.append(_set("HyperLinkURL", url))
        else:
            plan += [_reset("HyperLinkURL"), _reset("HyperLinkTarget"), _reset("HyperLinkName")]
    if "char_style" in f:
        name = str(f["char_style"]).strip()
        if name.lower() in _RESET_WORDS:
            plan.append(_reset("CharStyleName"))
        else:
            plan.append(_set("CharStyleName", styles.resolve("CharacterStyles", name)))
    return plan


_CHAR_READ_PROPS = (
    "CharWeight", "CharPosture", "CharUnderline", "CharStrikeout", "CharColor",
    "CharBackColor", "CharBackTransparent", "CharHighlight", "CharFontName", "CharHeight",
    "CharEscapement", "HyperLinkURL", "CharStyleName",
)


def read_char_format(obj, styles):
    info = obj.getPropertySetInfo()
    v = {n: _get(obj, n) for n in _CHAR_READ_PROPS if info.hasPropertyByName(n)}
    posture = _enum_name(v.get("CharPosture"))
    highlight = color_to_hex(v.get("CharHighlight"))
    if highlight is None and not v.get("CharBackTransparent", True):
        highlight = color_to_hex(v.get("CharBackColor"))
    esc = v.get("CharEscapement") or 0
    return {
        "bold": (v.get("CharWeight") or 100) > 100,
        "italic": posture in ("ITALIC", "OBLIQUE", "REVERSE_ITALIC", "REVERSE_OBLIQUE", 1, 2),
        "underline": _UNDERLINE_NAMES.get(v.get("CharUnderline") or 0, str(v.get("CharUnderline"))),
        "strikethrough": _STRIKE_NAMES.get(v.get("CharStrikeout") or 0, str(v.get("CharStrikeout"))),
        "color": color_to_hex(v.get("CharColor")),
        "highlight": highlight,
        "font_name": v.get("CharFontName"),
        "font_size": round(float(v["CharHeight"]), 1) if v.get("CharHeight") is not None else None,
        "position": "superscript" if esc > 0 else "subscript" if esc < 0 else "normal",
        "hyperlink": v.get("HyperLinkURL") or None,
        "char_style": v.get("CharStyleName") or None,
        "char_style_display": styles.display("CharacterStyles", v.get("CharStyleName")),
    }


# ---- paragraphs ----------------------------------------------------------

ALIGNMENTS = {"left": ADJUST_LEFT, "right": ADJUST_RIGHT, "center": ADJUST_CENTER, "justify": ADJUST_BLOCK}
_ALIGN_NAMES = {
    "LEFT": "left", "RIGHT": "right", "CENTER": "center", "BLOCK": "justify", "STRETCH": "justify",
    0: "left", 1: "right", 2: "justify", 3: "center", 4: "justify",
    # Newer LibreOffice reports writing-direction-relative alignment for
    # the default: START is left in left-to-right text, right in RTL.
    "START": "start", "END": "end", 5: "start", 6: "end",
}
PAGE_BREAKS = ("before", "after", "none")

PARA_FORMAT_KEYS = (
    "style", "alignment", "indent_left", "indent_right", "first_line_indent",
    "space_before", "space_after", "line_spacing", "page_break", "page_style",
)

# Direct paragraph formatting reset by clear_direct_formatting. Excludes the
# paragraph style, list membership and page breaks, which are structure
# rather than "formatting" and have their own parameters.
PARA_DIRECT_PROPS = (
    "ParaAdjust", "ParaLastLineAdjust", "ParaExpandSingleWord", "ParaLeftMargin",
    "ParaRightMargin", "ParaFirstLineIndent", "ParaIsAutoFirstLineIndent", "ParaTopMargin",
    "ParaBottomMargin", "ParaContextMargin", "ParaLineSpacing", "ParaBackColor",
    "ParaBackTransparent", "ParaKeepTogether", "ParaSplit", "ParaOrphans", "ParaWidows",
    "ParaTabStops", "ParaRegisterModeActive", "ParaShadowFormat", "LeftBorder", "RightBorder",
    "TopBorder", "BottomBorder", "LeftBorderDistance", "RightBorderDistance",
    "TopBorderDistance", "BottomBorderDistance", "ParaHyphenationIsActive",
)


def para_plan(fmt, styles, clear=False):
    plan = []
    if clear:
        plan += [_reset(n) for n in PARA_DIRECT_PROPS]
    unknown = set(fmt) - set(PARA_FORMAT_KEYS)
    if unknown:
        raise ValueError(f"unknown paragraph format keys {sorted(unknown)}; known: {list(PARA_FORMAT_KEYS)}")
    f = {k: v for k, v in fmt.items() if v is not None}

    if "style" in f:
        plan.append(_set("ParaStyleName", styles.resolve("ParagraphStyles", str(f["style"]).strip())))
    if "alignment" in f:
        key = str(f["alignment"]).strip().lower()
        key = {"justified": "justify", "block": "justify", "centre": "center"}.get(key, key)
        if key not in ALIGNMENTS:
            raise ValueError(f"invalid alignment {f['alignment']!r}; use one of {list(ALIGNMENTS)}")
        plan.append(_set("ParaAdjust", ALIGNMENTS[key]))
    for key, prop in (
        ("indent_left", "ParaLeftMargin"),
        ("indent_right", "ParaRightMargin"),
        ("first_line_indent", "ParaFirstLineIndent"),
        ("space_before", "ParaTopMargin"),
        ("space_after", "ParaBottomMargin"),
    ):
        if key in f:
            hmm = parse_length(f[key])
            if key.startswith("space_") and hmm < 0:
                raise ValueError(f"{key} must not be negative")
            if key == "first_line_indent":
                plan.append(_set("ParaIsAutoFirstLineIndent", False, True))
            plan.append(_set(prop, hmm))
    if "line_spacing" in f:
        mode, height = parse_line_spacing(f["line_spacing"])
        ls = uno.createUnoStruct("com.sun.star.style.LineSpacing")
        ls.Mode = mode
        ls.Height = height
        plan.append(_set("ParaLineSpacing", ls))
    if "page_break" in f:
        key = str(f["page_break"]).strip().lower()
        if key not in PAGE_BREAKS:
            raise ValueError(f"invalid page_break {f['page_break']!r}; use one of {list(PAGE_BREAKS)}")
        if key == "none":
            plan += [_set("BreakType", BREAK_NONE), _reset("PageDescName")]
        else:
            plan.append(_set("BreakType", BREAK_PAGE_BEFORE if key == "before" else BREAK_PAGE_AFTER))
    if "page_style" in f:
        if str(f.get("page_break", "before")).lower() != "before":
            raise ValueError("page_style starts a new page *before* the paragraph; it can't be combined with page_break other than 'before'")
        plan.append(_set("PageDescName", styles.resolve("PageStyles", str(f["page_style"]).strip())))
    return plan


def read_para_format(para, styles):
    style = _get(para, "ParaStyleName")
    page_desc = _get(para, "PageDescName")
    ls = _get(para, "ParaLineSpacing")
    break_type = str(_enum_name(_get(para, "BreakType")) or "NONE").lower()
    out = {
        "style": style,
        "style_display": styles.display("ParagraphStyles", style),
        "alignment": _ALIGN_NAMES.get(_enum_name(_get(para, "ParaAdjust")), str(_get(para, "ParaAdjust"))),
        "indent_left": hmm_to_cm(_get(para, "ParaLeftMargin")),
        "indent_right": hmm_to_cm(_get(para, "ParaRightMargin")),
        "first_line_indent": hmm_to_cm(_get(para, "ParaFirstLineIndent")),
        "space_before": hmm_to_cm(_get(para, "ParaTopMargin")),
        "space_after": hmm_to_cm(_get(para, "ParaBottomMargin")),
        "line_spacing": format_line_spacing(ls),
        "page_break": "before" if (page_desc or break_type == "page_before") else "after" if break_type == "page_after" else "none",
        "page_style": page_desc or None,
        "list": read_list_info(para, styles),
    }
    outline = _get(para, "OutlineLevel")
    if outline:
        out["outline_level"] = int(outline)
    return out


# ---- lists ---------------------------------------------------------------

# com.sun.star.style.NumberingType
NT_UPPER_LETTER, NT_LOWER_LETTER, NT_ROMAN_UPPER, NT_ROMAN_LOWER, NT_ARABIC, NT_NONE, NT_CHAR_SPECIAL = 0, 1, 2, 3, 4, 5, 6
NUMBER_FORMATS = {"1": NT_ARABIC, "a": NT_LOWER_LETTER, "A": NT_UPPER_LETTER, "i": NT_ROMAN_LOWER, "I": NT_ROMAN_UPPER}
_NUMBER_FORMAT_NAMES = {v: k for k, v in NUMBER_FORMATS.items()}
LIST_KINDS = ("bullet", "number")
BULLET_CHARS = ("•", "◦", "▪")
# Writer's outline numbering rule (headings); not a list in the user's sense.
OUTLINE_RULE = "Outline"
MAX_LIST_LEVEL = 9  # NumberingLevel is 0-based; Writer has 10 levels
LABEL_ALIGNMENT = 1  # com.sun.star.text.PositionAndSpaceMode


def check_number_format(fmt):
    if fmt not in NUMBER_FORMATS:
        raise ValueError(f"invalid number_format {fmt!r}; use one of {list(NUMBER_FORMATS)}")
    return fmt


def level_props_for(kind, number_format="1", level=0, bullet_char=None):
    if kind == "bullet":
        return {
            "NumberingType": NT_CHAR_SPECIAL,
            "BulletChar": bullet_char or BULLET_CHARS[level % len(BULLET_CHARS)],
            "BulletFontName": "OpenSymbol",
            "Prefix": "",
            "Suffix": "",
        }
    if kind == "number":
        return {"NumberingType": NUMBER_FORMATS[check_number_format(number_format)], "Prefix": "", "Suffix": "."}
    raise ValueError(f"invalid list kind {kind!r}; use one of {list(LIST_KINDS)}")


def set_level_props(rules, level, updates):
    """Change some properties of one level of an XIndexReplace NumberingRules.

    Writes back the level's complete property sequence with the updates
    merged in (the usual getByIndex/replaceByIndex round trip), rather than
    only the changed names.
    """
    current = list(rules.getByIndex(level))
    names = {p.Name for p in current}
    props = []
    for p in current:
        pv = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
        pv.Name = p.Name
        pv.Value = updates[p.Name] if p.Name in updates else p.Value
        props.append(pv)
    for name, value in updates.items():
        if name not in names:
            pv = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
            pv.Name = name
            pv.Value = value
            props.append(pv)
    uno.invoke(rules, "replaceByIndex", (level, uno.Any("[]com.sun.star.beans.PropertyValue", tuple(props))))


def level_props(rules, level):
    return {p.Name: p.Value for p in rules.getByIndex(level)}


def make_numbering_rules(doc, kind, number_format="1", level_kinds=None, bullet_char=None):
    """Fresh direct (automatic) NumberingRules, like Writer's toolbar list
    buttons produce. level_kinds optionally overrides kind per level:
    {level: ("bullet"|"number", number_format)}."""
    rules = doc.createInstance("com.sun.star.text.NumberingRules")
    for level in range(rules.getCount()):
        k, nf = (level_kinds or {}).get(level, (kind, number_format))
        set_level_props(rules, level, level_props_for(k, nf, level, bullet_char))
    return rules


def start_with(para, level=0):
    """The first number of a list level ("StartWith" of its rule, usually 1)."""
    try:
        return int(level_props(para.NumberingRules, level).get("StartWith", 1))
    except Exception:
        return 1


def list_style_of(para):
    """(numbering rule name, in_list). Headings' outline numbering is not a list."""
    name = _get(para, "NumberingStyleName") or ""
    return name, bool(name) and name != OUTLINE_RULE


def read_list_info(para, styles):
    name, in_list = list_style_of(para)
    if not in_list:
        return None
    is_style = styles.exists("NumberingStyles", name)
    level = _get(para, "NumberingLevel") or 0
    info = {
        "level": int(level),
        "label": _get(para, "ListLabelString") or "",
        "list_style": name if is_style else None,
        "list_style_display": styles.display("NumberingStyles", name) if is_style else None,
        "direct_formatting": not is_style,
        "rule_name": None if is_style else name,
        "list_id": _get(para, "ListId") or None,
        "restart": bool(_get(para, "ParaIsNumberingRestart")),
        "is_counted": _get(para, "NumberingIsNumber"),
    }
    start = _get(para, "NumberingStartValue")
    if info["restart"] and start is not None and start >= 0:
        info["start_value"] = int(start)
    rules = _get(para, "NumberingRules")
    if rules is not None:
        try:
            lp = level_props(rules, int(level))
            nt = lp.get("NumberingType")
            info["kind"] = "bullet" if nt == NT_CHAR_SPECIAL else "number" if nt in _NUMBER_FORMAT_NAMES else "other"
            if nt == NT_CHAR_SPECIAL and not info["label"]:
                info["label"] = lp.get("BulletChar") or ""  # ListLabelString only holds numbers
            if nt in _NUMBER_FORMAT_NAMES:
                info["number_format"] = _NUMBER_FORMAT_NAMES[nt]
            if lp.get("IndentAt") is not None:
                info["indent"] = hmm_to_cm(lp["IndentAt"])
            if lp.get("FirstLineIndent") is not None:
                info["hanging"] = hmm_to_cm(-lp["FirstLineIndent"])
        except Exception:
            pass
    return info


# --------------------------------------------------------------------------
# structured content (insert_content)
# --------------------------------------------------------------------------

# Programmatic names of Writer's built-in styles: identical in every UI
# language (the UI shows them translated).
DEFAULT_PARAGRAPH_STYLE = "Standard"
HEADING_STYLE = "Heading {}"
QUOTE_STYLE = "Quotations"
CODE_STYLE = "Preformatted Text"
RULE_STYLE = "Horizontal Line"
CODE_CHAR_STYLE = "Source Text"

BLOCK_TYPES = ("paragraph", "heading", "quote", "code", "list", "horizontal_rule", "page_break")
BLOCK_PARA_KEYS = (
    "alignment", "indent_left", "indent_right", "first_line_indent",
    "space_before", "space_after", "line_spacing",
)
RUN_KEYS = CHAR_FORMAT_KEYS + ("text", "code")
_BLOCK_KEYS = {
    "paragraph": {"type", "text", "runs", "style", *BLOCK_PARA_KEYS},
    "heading": {"type", "text", "runs", "level", *BLOCK_PARA_KEYS},
    "quote": {"type", "text", "runs", *BLOCK_PARA_KEYS},
    "code": {"type", "text"},
    "list": {"type", "kind", "number_format", "list_style", "start_value", "continue_previous", "items", "style"},
    "horizontal_rule": {"type"},
    "page_break": {"type"},
}
_ITEM_KEYS = {"text", "runs", "level", "kind", "number_format", "items", "style"}

# Applied to every paragraph insert_content creates: a new paragraph is
# split off a neighbour and would otherwise inherit its direct formatting
# and list membership.
NEW_PARAGRAPH_RESET = [_reset(n) for n in PARA_DIRECT_PROPS + (
    "NumberingStyleName", "NumberingRules", "NumberingLevel", "ParaIsNumberingRestart",
    "NumberingStartValue", "ListId",
)]
# Applied to every inserted run before its own formatting, for the same reason.
RUN_RESET = [_reset(n) for n in CHAR_DIRECT_PROPS + (
    "HyperLinkURL", "HyperLinkTarget", "HyperLinkName", "CharStyleName",
)]


def _plan_runs(node, styles, where):
    if "runs" in node and "text" in node:
        raise ValueError(f"{where}: give either text or runs, not both")
    runs = node.get("runs")
    if runs is None:
        text = node.get("text", "")
        if not isinstance(text, str):
            raise ValueError(f"{where}.text must be a string")
        runs = [text] if text else []
    if not isinstance(runs, list):
        raise ValueError(f"{where}.runs must be a list")
    out = []
    for j, run in enumerate(runs):
        if isinstance(run, str):
            run = {"text": run}
        if not isinstance(run, dict) or not isinstance(run.get("text"), str):
            raise ValueError(f"{where}.runs[{j}] needs a 'text' string")
        unknown = set(run) - set(RUN_KEYS)
        if unknown:
            raise ValueError(f"{where}.runs[{j}]: unknown keys {sorted(unknown)}; allowed: {list(RUN_KEYS)}")
        f = {k: run[k] for k in CHAR_FORMAT_KEYS if run.get(k) is not None}
        if run.get("code"):
            if "char_style" in f:
                raise ValueError(f"{where}.runs[{j}]: code and char_style are mutually exclusive")
            f["char_style"] = CODE_CHAR_STYLE
        try:
            out.append((run["text"], char_plan(f, styles)))
        except ValueError as e:
            raise ValueError(f"{where}.runs[{j}]: {e}") from None
    return out


def plan_blocks(blocks, styles):
    """Validate insert_content blocks and turn them into per-paragraph specs.

    Returns (specs, lists): specs is one dict per paragraph to create, in
    order: {"runs": [(text, char plan)], "para_plan", "list" (index into
    lists or None), "level", "page_break"}; lists holds each list block's
    numbering choice. Nothing here touches the document.
    """
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("blocks must be a non-empty list")
    specs, lists = [], []
    pending_break = False

    def para(style, runs, node, where, list_idx=None, level=None):
        nonlocal pending_break
        fmt = {k: node[k] for k in BLOCK_PARA_KEYS if node.get(k) is not None}
        fmt["style"] = style
        try:
            plan = para_plan(fmt, styles)
        except ValueError as e:
            raise ValueError(f"{where}: {e}") from None
        specs.append({"runs": runs, "para_plan": plan, "list": list_idx, "level": level, "page_break": pending_break})
        pending_break = False

    for n, block in enumerate(blocks):
        where = f"blocks[{n}]"
        if isinstance(block, str):
            block = {"type": "paragraph", "text": block}
        if not isinstance(block, dict):
            raise ValueError(f"{where} must be an object or a string")
        t = block.get("type", "paragraph")
        if t not in BLOCK_TYPES:
            raise ValueError(f"{where}: unknown type {t!r}; use one of {list(BLOCK_TYPES)}")
        unknown = set(block) - _BLOCK_KEYS[t]
        if unknown:
            raise ValueError(f"{where} ({t}): unknown keys {sorted(unknown)}; allowed: {sorted(_BLOCK_KEYS[t])}")

        if t == "paragraph":
            para(block.get("style") or DEFAULT_PARAGRAPH_STYLE, _plan_runs(block, styles, where), block, where)
        elif t == "heading":
            level = block.get("level", 1)
            if isinstance(level, bool) or not isinstance(level, int) or not 1 <= level <= 10:
                raise ValueError(f"{where}: heading level must be 1-10")
            para(HEADING_STYLE.format(level), _plan_runs(block, styles, where), block, where)
        elif t == "quote":
            para(QUOTE_STYLE, _plan_runs(block, styles, where), block, where)
        elif t == "code":
            text = block.get("text", "")
            if not isinstance(text, str):
                raise ValueError(f"{where}.text must be a string")
            lines = text[:-1].split("\n") if text.endswith("\n") else text.split("\n")
            for line in lines:
                para(CODE_STYLE, [(line, [])] if line else [], {}, where)
        elif t == "horizontal_rule":
            para(RULE_STYLE, [], {}, where)
        elif t == "page_break":
            pending_break = True
        else:
            _plan_list(block, styles, where, len(lists), lists, para)

    if pending_break:
        para(DEFAULT_PARAGRAPH_STYLE, [], {}, "trailing page_break")
    return specs, lists


def _plan_list(block, styles, where, g, lists, para):
    kind = block.get("kind")
    list_style = block.get("list_style")
    cont = bool(block.get("continue_previous"))
    if sum(map(bool, (kind, list_style, cont))) > 1:
        raise ValueError(f"{where}: kind, list_style and continue_previous are mutually exclusive")
    if not (kind or list_style or cont):
        kind = "bullet"
    if kind is not None and kind not in LIST_KINDS:
        raise ValueError(f"{where}: kind must be one of {list(LIST_KINDS)}")
    number_format = block.get("number_format") or "1"
    if kind == "number":
        check_number_format(number_format)
    style_name = styles.resolve("NumberingStyles", list_style) if list_style else None
    start_value = block.get("start_value")
    if start_value is not None:
        if isinstance(start_value, bool) or not isinstance(start_value, int) or start_value < 0:
            raise ValueError(f"{where}: start_value must be a non-negative integer")
        if cont:
            raise ValueError(f"{where}: start_value contradicts continue_previous")
    items = block.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError(f"{where}: a list needs a non-empty 'items' list")
    level_kinds = {}
    item_style_default = block.get("style") or DEFAULT_PARAGRAPH_STYLE

    def walk(items, depth, path):
        for i, item in enumerate(items):
            iw = f"{path}[{i}]"
            if isinstance(item, str):
                item = {"text": item}
            if not isinstance(item, dict):
                raise ValueError(f"{iw} must be an object or a string")
            unknown = set(item) - _ITEM_KEYS
            if unknown:
                raise ValueError(f"{iw}: unknown keys {sorted(unknown)}; allowed: {sorted(_ITEM_KEYS)}")
            level = item.get("level", depth)
            if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= MAX_LIST_LEVEL:
                raise ValueError(f"{iw}: level must be 0-{MAX_LIST_LEVEL}")
            ik, inf = item.get("kind"), item.get("number_format")
            if ik is not None and ik not in LIST_KINDS:
                raise ValueError(f"{iw}: kind must be one of {list(LIST_KINDS)}")
            if inf is not None:
                check_number_format(inf)
            if (ik or inf) and level not in level_kinds:
                level_kinds[level] = (ik or ("number" if inf else kind or "bullet"), inf or "1")
            para(item.get("style") or item_style_default, _plan_runs(item, styles, iw), {}, iw, list_idx=g, level=level)
            sub = item.get("items")
            if sub:
                if not isinstance(sub, list):
                    raise ValueError(f"{iw}.items must be a list")
                walk(sub, level + 1, f"{iw}.items")

    walk(items, 0, f"{where}.items")
    lists.append({
        "kind": kind,
        "number_format": number_format,
        "style_name": style_name,
        "start_value": start_value,
        "continue_previous": cont,
        "level_kinds": level_kinds or None,
    })


# ---- indexes (tables of contents, alphabetical indexes, ...) -------------

# kind -> UNO service of the index. "toc" is Writer's Table of Contents
# (Insert > Table of Contents and Index), "alphabetical" its Alphabetical Index.
INDEX_KINDS = {
    "toc": "com.sun.star.text.ContentIndex",
    "alphabetical": "com.sun.star.text.DocumentIndex",
    "user": "com.sun.star.text.UserIndex",
    "illustrations": "com.sun.star.text.IllustrationsIndex",
    "tables": "com.sun.star.text.TableIndex",
    "objects": "com.sun.star.text.ObjectIndex",
    "bibliography": "com.sun.star.text.Bibliography",
}
# Index marks: the entries that feed toc / alphabetical / user indexes.
MARK_KINDS = {
    "toc": "com.sun.star.text.ContentIndexMark",
    "alphabetical": "com.sun.star.text.DocumentIndexMark",
    "user": "com.sun.star.text.UserIndexMark",
}
MAX_INDEX_LEVEL = 10
_ALL_INDEXES = tuple(INDEX_KINDS)
_LINKABLE = ("toc", "user", "illustrations", "tables", "objects")
_CAPTIONED = ("illustrations", "tables")

# option -> (UNO property, value kind, index kinds it applies to)
INDEX_OPTIONS = {
    "title": ("Title", "str", _ALL_INDEXES),
    "protected": ("IsProtected", "bool", _ALL_INDEXES),
    "levels": ("Level", "level", ("toc", "user")),
    "from_outline": ("CreateFromOutline", "bool", ("toc",)),
    "from_marks": ("CreateFromMarks", "bool", ("toc", "user")),
    "chapter_only": ("CreateFromChapter", "bool", tuple(k for k in INDEX_KINDS if k != "bibliography")),
    "user_index_name": ("UserIndexName", "str", ("user",)),
    "caption_category": ("LabelCategory", "str", _CAPTIONED),
    "combine_entries": ("UseCombinedEntries", "bool", ("alphabetical",)),
    "case_sensitive": ("IsCaseSensitive", "bool", ("alphabetical",)),
    "alphabetical_separators": ("UseAlphabeticalSeparators", "bool", ("alphabetical",)),
    "keys_as_entries": ("UseKeyAsEntry", "bool", ("alphabetical",)),
    "capitalize": ("UseUpperCase", "bool", ("alphabetical",)),
}
# Options handled by dedicated code rather than a single property.
INDEX_SPECIAL_OPTIONS = {
    "from_styles": ("toc", "user"),
    "hyperlinks": _LINKABLE,
}
INDEX_OPTION_KEYS = tuple(INDEX_OPTIONS) + tuple(INDEX_SPECIAL_OPTIONS)


def check_index_kind(kind):
    if kind not in INDEX_KINDS:
        raise ValueError(f"kind must be one of {list(INDEX_KINDS)}, got {kind!r}")
    return kind


def index_kind_of(index):
    for kind, service in INDEX_KINDS.items():
        try:
            if index.supportsService(service):
                return kind
        except Exception:
            pass
    return "unknown"


def mark_kind_of(mark):
    for kind, service in MARK_KINDS.items():
        try:
            if mark.supportsService(service):
                return kind
        except Exception:
            pass
    return "unknown"


def _check_index_level(value, what):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_INDEX_LEVEL:
        raise ValueError(f"{what} must be an integer 1-{MAX_INDEX_LEVEL}, got {value!r}")
    return value


def index_plan(kind, opts, styles):
    """Validate index options for an index of `kind`.

    Returns (plan, level_styles, hyperlinks): `plan` is a list of property
    operations for apply_plan; `level_styles` is None or {level 1-10: [style
    programmatic names]} (also switching CreateFromLevelParagraphStyles on);
    `hyperlinks` is None or a bool (entries become clickable links).
    """
    check_index_kind(kind)
    plan = []
    for key, value in opts.items():
        if value is None:
            continue
        if key in INDEX_SPECIAL_OPTIONS:
            kinds = INDEX_SPECIAL_OPTIONS[key]
        elif key in INDEX_OPTIONS:
            kinds = INDEX_OPTIONS[key][2]
        else:
            raise ValueError(f"unknown index option {key!r}; known: {sorted(INDEX_OPTION_KEYS)}")
        if kind not in kinds:
            raise ValueError(f"{key} does not apply to a {kind} index (only to: {', '.join(kinds)})")
        if key in INDEX_SPECIAL_OPTIONS:
            continue
        prop, vkind, _ = INDEX_OPTIONS[key]
        if vkind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false, got {value!r}")
        elif vkind == "str":
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string, got {value!r}")
            if key in ("user_index_name", "caption_category") and not value.strip():
                raise ValueError(f"{key} must not be empty")
        elif vkind == "level":
            _check_index_level(value, key)
        plan.append(_set(prop, value))
        if key == "caption_category":
            plan.append(_set("CreateFromLabels", True))

    level_styles = None
    fs = opts.get("from_styles")
    if fs is not None:
        if not isinstance(fs, dict):
            raise ValueError('from_styles must map a level to style names, e.g. {"1": ["Title"], "2": ["Subtitle"]}')
        level_styles = {}
        for lvl, names in fs.items():
            try:
                lvl_i = int(lvl)
            except (TypeError, ValueError):
                raise ValueError(f"from_styles: level {lvl!r} is not a number") from None
            _check_index_level(lvl_i, "from_styles level")
            if isinstance(names, str):
                names = [names]
            if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
                raise ValueError(f"from_styles[{lvl!r}] must be a style name or a list of style names")
            level_styles[lvl_i] = [styles.resolve("ParagraphStyles", n) for n in names]
        plan.append(_set("CreateFromLevelParagraphStyles", bool(any(level_styles.values()))))

    hyperlinks = opts.get("hyperlinks")
    if hyperlinks is not None and not isinstance(hyperlinks, bool):
        raise ValueError(f"hyperlinks must be true or false, got {hyperlinks!r}")
    return plan, level_styles, hyperlinks


def with_hyperlink_tokens(tokens, enable):
    """One index level's format (a list of token dicts with 'TokenType')
    with the entry turned into a hyperlink (or not): LS before the first
    token, LE after the entry text/number - like Writer's own default."""
    out = [t for t in tokens if t.get("TokenType") not in ("TokenHyperlinkStart", "TokenHyperlinkEnd")]
    if not enable:
        return out
    end = None
    for i, t in enumerate(out):
        if t.get("TokenType") in ("TokenEntryText", "TokenEntryNumber", "TokenEntry", "TokenChapterInfo"):
            end = i
    if end is None:
        return out  # nothing to link (e.g. a level with an empty format)
    return [{"TokenType": "TokenHyperlinkStart"}] + out[:end + 1] + [{"TokenType": "TokenHyperlinkEnd"}] + out[end + 1:]


# ---- joining paragraphs ----------------------------------------------------

SEPARATORS = {"space": " ", "none": "", "line_break": "\n"}


def parse_separator(value):
    """'space' (default), 'none', 'line_break', or any literal string."""
    if value is None:
        return " "
    if not isinstance(value, str):
        raise ValueError(f"separator must be a string, got {value!r}")
    return SEPARATORS.get(value, value)


def join_gap(before, after, sep):
    """What to put between the end of one paragraph's text and the start
    of the next when joining them: `sep`, except that a space separator is
    dropped when either side already has whitespace there (or is empty), so
    joining never doubles spaces."""
    if not before or not after:
        return ""
    if sep == " " and (before[-1].isspace() or after[0].isspace()):
        return ""
    return sep


# ---- tables ------------------------------------------------------------------

MAX_TABLE_COLUMNS = 64
TABLE_HEADING_STYLE = "Table Heading"
TABLE_CONTENTS_STYLE = "Table Contents"


def check_cell_value(value, where):
    """A cell value: text, a number (stored as a number Writer can
    calculate with), {"formula": "sum <A1:A3>"}, or None (leave the cell
    as it is). Returns it normalized."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        raise ValueError(f"{where}: true/false is not a cell value; use text or a number")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict) and set(value) == {"formula"} and isinstance(value["formula"], str) and value["formula"].strip():
        return {"formula": value["formula"].strip().lstrip("=")}
    raise ValueError(f'{where}: a cell value is text, a number, {{"formula": "..."}} or null, got {value!r}')


def check_table_data(data, where="data", width=None):
    """Validate a 2D list of cell values; returns (rows, widest row)."""
    if not isinstance(data, list) or not all(isinstance(r, list) for r in data):
        raise ValueError(f"{where} must be a list of rows, each a list of cell values")
    out = [[check_cell_value(v, f"{where}[{i}][{j}]") for j, v in enumerate(row)] for i, row in enumerate(data)]
    widest = max((len(r) for r in out), default=0)
    if width is not None and widest > width:
        raise ValueError(f"{where} has a row of {widest} values but the table has {width} columns")
    return out, widest


def check_count(value, what="count"):
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{what} must be a positive integer, got {value!r}")
    return value


def column_letters(cell_name):
    """'AB12' -> 'AB' (Writer cell names are column letters + 1-based row)."""
    return cell_name.rstrip("0123456789")
