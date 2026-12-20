"""Safe Markdown + LaTeX math rendering for Qt RichText, plain previews, and TTS speech.

This module intentionally has zero PySide6 imports so audio/memory code can use it
in headless environments.
"""

from __future__ import annotations

from dataclasses import dataclass
import html
import re
from typing import Any, Callable
from urllib.parse import urlparse

from markdown_it import MarkdownIt
from markdown_it.token import Token

_MD = MarkdownIt(
    "commonmark",
    {"html": False, "breaks": True, "typographer": False},
).enable(["table", "strikethrough"])
# Parse all link syntaxes so our custom renderer strictly rejects unsafe schemes
# and emits escaped label text only (never raw "[label](javascript:...)").
_MD.validateLink = lambda _url: True  # type: ignore[method-assign]

_GREEK_AND_SYMBOLS: dict[str, str] = {
    # Greek
    "Omega": "Ω",
    "omega": "ω",
    "ohm": "Ω",
    "mu": "µ",
    "micro": "µ",
    "pi": "π",
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "Gamma": "Γ",
    "delta": "δ",
    "Delta": "Δ",
    "epsilon": "ε",
    "varepsilon": "ε",
    "theta": "θ",
    "Theta": "Θ",
    "lambda": "λ",
    "Lambda": "Λ",
    "sigma": "σ",
    "Sigma": "Σ",
    "tau": "τ",
    "phi": "φ",
    "varphi": "φ",
    "Phi": "Φ",
    "psi": "ψ",
    "rho": "ρ",
    "eta": "η",
    "zeta": "ζ",
    # Operators, relations, symbols
    "pm": "±",
    "mp": "∓",
    "times": "×",
    "cdot": "·",
    "div": "÷",
    "approx": "≈",
    "simeq": "≈",
    "equiv": "≡",
    "neq": "≠",
    "ne": "≠",
    "leq": "≤",
    "le": "≤",
    "geq": "≥",
    "ge": "≥",
    "ll": "≪",
    "gg": "≫",
    "infty": "∞",
    "propto": "∝",
    "partial": "∂",
    "int": "∫",
    "sum": "∑",
    "degree": "°",
    "circ": "°",
    "celsius": "°C",
    "to": "→",
    "rightarrow": "→",
    "leftarrow": "←",
    "leftrightarrow": "↔",
    "Rightarrow": "⇒",
    "therefore": "∴",
    "perp": "⊥",
    "parallel": "∥",
}

_SPACING_CMDS: dict[str, str] = {
    ",": " ",
    ";": " ",
    ":": " ",
    "!": "",
    " ": " ",
    "quad": "  ",
    "qquad": "    ",
}

_DROP_CMDS = frozenset({"left", "right", "big", "Big", "bigg", "Bigg", "displaystyle", "textstyle", "scriptstyle"})
_UNWRAP_CMDS = frozenset(
    {"text", "mathrm", "mathbf", "mathit", "mathsf", "mathtt", "operatorname", "unit", "boxed", "overline", "bar", "hat", "vec", "dot", "tilde"}
)
_TEXT_MODE_CMDS = frozenset({"text", "mathrm", "operatorname", "unit", "textrm", "textsf", "texttt", "textbf", "textit"})
_FRAC_CMDS = frozenset({"frac", "dfrac", "tfrac"})
_ESCAPED_LITERAL_CMDS = frozenset({"%", "$", "_", "{", "}", "#", "&"})

_SUP_UNICODE = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")

_MATH_SIGNAL_CHARS = frozenset("\\^_{}=+×±<>≤≥≈≠÷·")
_CURRENCY_PROSE_RE = re.compile(r"^\d+(?:[.,]\d+)?(?:\s+[A-Za-z]|[.,]\d{2}\b)")
_PLAIN_NUMBER_RE = re.compile(r"^\d+(?:[.,]\d+)*$")
_SIMPLE_ATOM_RE = re.compile(r"^[A-Za-z0-9ΩωµμπαβγΓδΔεθΘλΛσΣτφΦψρηζ.]+$")
_SIMPLE_VAR_RE = re.compile(r"^[A-Za-zΩωµμπαβγΓδΔεθΘλΛσΣτφΦψρηζ]$")
_MATH_OP_BREAK_RE = re.compile(r"[+\-±∓=≈≠≤≥<>×·\s]")

_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$", re.MULTILINE)
_FENCE_START_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_TASK_PREFIX_RE = re.compile(r"^\[([ xX])\]\s+")
_SAFE_ALIGN_RE = re.compile(r"text-align\s*:\s*(left|center|right)", re.IGNORECASE)

_SPEECH_GREEK: dict[str, str] = {
    "ω": "omega",
    "α": "alpha",
    "β": "beta",
    "γ": "gamma",
    "Γ": "gamma",
    "δ": "delta",
    "Δ": "delta",
    "ε": "epsilon",
    "θ": "theta",
    "Θ": "theta",
    "λ": "lambda",
    "Λ": "lambda",
    "σ": "sigma",
    "Σ": "sigma",
    "τ": "tau",
    "φ": "phi",
    "Φ": "phi",
    "ψ": "psi",
    "ρ": "rho",
    "η": "eta",
    "ζ": "zeta",
    "π": "pi",
}

_UNIT_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    # Temperature
    (re.compile(r"°\s*C(?![A-Za-z])"), "degree Celsius", "degrees Celsius"),
    (re.compile(r"°\s*F(?![A-Za-z])"), "degree Fahrenheit", "degrees Fahrenheit"),
    (re.compile(r"°"), "degree", "degrees"),
    # Resistance
    (re.compile(r"(?<![A-Za-z])k\s*Ω"), "kilohm", "kilohms"),
    (re.compile(r"(?<![A-Za-z])M\s*Ω"), "megohm", "megohms"),
    (re.compile(r"(?<![A-Za-z])m\s*Ω"), "milliohm", "milliohms"),
    (re.compile(r"Ω"), "ohm", "ohms"),
    # Capacitance
    (re.compile(r"(?<![A-Za-z])µ\s*F(?![A-Za-z])"), "microfarad", "microfarads"),
    (re.compile(r"(?<![A-Za-z])n\s*F(?![A-Za-z])"), "nanofarad", "nanofarads"),
    (re.compile(r"(?<![A-Za-z])p\s*F(?![A-Za-z])"), "picofarad", "picofarads"),
    (re.compile(r"(?<![A-Za-z])m\s*F(?![A-Za-z])"), "millifarad", "millifarads"),
    # Inductance
    (re.compile(r"(?<![A-Za-z])µ\s*H(?![A-Za-z])"), "microhenry", "microhenries"),
    (re.compile(r"(?<![A-Za-z])m\s*H(?![A-Za-z])"), "millihenry", "millihenries"),
    (re.compile(r"(?<![A-Za-z])n\s*H(?![A-Za-z])"), "nanohenry", "nanohenries"),
    # Current
    (re.compile(r"(?<![A-Za-z])m\s*A(?![A-Za-z])"), "milliamp", "milliamps"),
    (re.compile(r"(?<![A-Za-z])µ\s*A(?![A-Za-z])"), "microamp", "microamps"),
    (re.compile(r"(?<![A-Za-z])n\s*A(?![A-Za-z])"), "nanoamp", "nanoamps"),
    # Voltage
    (re.compile(r"(?<![A-Za-z])m\s*V(?![A-Za-z])"), "millivolt", "millivolts"),
    (re.compile(r"(?<![A-Za-z])k\s*V(?![A-Za-z])"), "kilovolt", "kilovolts"),
    (re.compile(r"(?<![A-Za-z])µ\s*V(?![A-Za-z])"), "microvolt", "microvolts"),
)

# Build exact numeric+unit pattern cleanly (allowing optional space between number and unit).
_NUM_UNIT_EXACT_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)[ \t]*"
    r"(°[ \t]*[CF]|°|k[ \t]*Ω|M[ \t]*Ω|m[ \t]*Ω|Ω|"
    r"µ[ \t]*F|n[ \t]*F|p[ \t]*F|m[ \t]*F|"
    r"µ[ \t]*H|m[ \t]*H|n[ \t]*H|"
    r"m[ \t]*A|µ[ \t]*A|n[ \t]*A|"
    r"m[ \t]*V|k[ \t]*V|µ[ \t]*V)(?![A-Za-z])"
)

_UNIT_KEY_MAP: dict[str, tuple[str, str]] = {
    "°C": ("degree Celsius", "degrees Celsius"),
    "°F": ("degree Fahrenheit", "degrees Fahrenheit"),
    "°": ("degree", "degrees"),
    "kΩ": ("kilohm", "kilohms"),
    "MΩ": ("megohm", "megohms"),
    "mΩ": ("milliohm", "milliohms"),
    "Ω": ("ohm", "ohms"),
    "µF": ("microfarad", "microfarads"),
    "nF": ("nanofarad", "nanofarads"),
    "pF": ("picofarad", "picofarads"),
    "mF": ("millifarad", "millifarads"),
    "µH": ("microhenry", "microhenries"),
    "mH": ("millihenry", "millihenries"),
    "nH": ("nanohenry", "nanohenries"),
    "mA": ("milliamp", "milliamps"),
    "µA": ("microamp", "microamps"),
    "nA": ("nanoamp", "nanoamps"),
    "mV": ("millivolt", "millivolts"),
    "kV": ("kilovolt", "kilovolts"),
    "µV": ("microvolt", "microvolts"),
}

_SPEECH_SYMBOLS: tuple[tuple[str, str], ...] = (
    ("±", " plus or minus "),
    ("∓", " minus or plus "),
    ("×", " times "),
    ("·", " times "),
    ("÷", " divided by "),
    ("≈", " approximately "),
    ("≡", " equivalent to "),
    ("≠", " not equal to "),
    ("≤", " less than or equal to "),
    ("≥", " greater than or equal to "),
    ("≪", " much less than "),
    ("≫", " much greater than "),
    ("∞", " infinity "),
    ("∝", " proportional to "),
    ("↔", " to and from "),
    ("⇒", " implies "),
    ("→", " to "),
    ("←", " from "),
    ("∴", " therefore "),
    ("⊥", " perpendicular to "),
    ("∥", " parallel to "),
    ("∂", " partial "),
    ("∫", " integral "),
    ("∑", " sum "),
    ("=", " equals "),
)


@dataclass(frozen=True, slots=True)
class _MathColors:
    ink: str
    ink_2: str
    ink_3: str
    cyan_ink: str
    code_bg: str
    code_border: str
    accent_border: str


def _extract_colors(palette: Any) -> _MathColors:
    ink = getattr(palette, "ink", "#ECEEF2")
    ink_2 = getattr(palette, "ink_2", ink)
    ink_3 = getattr(palette, "ink_3", "rgba(236, 238, 242, 0.56)")
    cyan_ink = getattr(palette, "cyan_ink", "#38BDF8")
    code_bg = getattr(palette, "code_bg", "rgba(17, 18, 21, 0.85)")
    code_border = getattr(palette, "code_border", "rgba(236, 238, 242, 0.14)")
    accent_border = getattr(palette, "accent_border", cyan_ink)
    return _MathColors(
        ink=ink,
        ink_2=ink_2,
        ink_3=ink_3,
        cyan_ink=cyan_ink,
        code_bg=code_bg,
        code_border=code_border,
        accent_border=accent_border,
    )


def has_wide_markdown(text: str) -> bool:
    """Return True if text contains fenced blocks, display math, or GFM tables."""
    if not text:
        return False
    if "```" in text or "~~~" in text or "$$" in text or "\\[" in text:
        return True
    return bool(_TABLE_SEP_RE.search(text))


# ---------------------------------------------------------------------------
# Brace-balanced LaTeX parser & renderers
# ---------------------------------------------------------------------------


def _read_braced(s: str, i: int) -> tuple[str, int]:
    """Read a `{...}` group starting at s[i]=='{', respecting escapes and nesting."""
    depth = 0
    start = i + 1
    j = i
    n = len(s)
    while j < n:
        ch = s[j]
        if ch == "\\" and j + 1 < n:
            j += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[start:j], j + 1
        j += 1
    return s[start:], n


def _read_arg(s: str, i: int) -> tuple[str, int]:
    """Read one LaTeX argument: `{...}`, a `\\cmd`, or a single char."""
    n = len(s)
    while i < n and s[i] in " \t\r\n":
        i += 1
    if i >= n:
        return "", n
    if s[i] == "{":
        return _read_braced(s, i)
    if s[i] == "\\":
        if i + 1 < n and s[i + 1].isalpha():
            j = i + 1
            while j < n and s[j].isalpha():
                j += 1
            return s[i:j], j
        if i + 1 < n:
            return s[i : i + 2], i + 2
        return "", n
    return s[i], i + 1


def _read_optional_bracket(s: str, i: int) -> tuple[str | None, int]:
    """Read optional `[...]` argument if present immediately (or after spaces)."""
    n = len(s)
    j = i
    while j < n and s[j] in " \t":
        j += 1
    if j >= n or s[j] != "[":
        return None, i
    depth = 0
    start = j + 1
    k = j
    while k < n:
        ch = s[k]
        if ch == "\\" and k + 1 < n:
            k += 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return s[start:k], k + 1
        k += 1
    return None, i


def _parse_latex(s: str, *, in_text: bool = False) -> list[tuple]:
    """Parse LaTeX math expression into a simple AST list."""
    nodes: list[tuple] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "{":
            inner, i = _read_braced(s, i)
            nodes.append(("group", _parse_latex(inner, in_text=in_text), in_text))
            continue
        if ch == "^":
            arg, i = _read_arg(s, i + 1)
            nodes.append(("sup", _parse_latex(arg, in_text=in_text)))
            continue
        if ch == "_":
            arg, i = _read_arg(s, i + 1)
            nodes.append(("sub", _parse_latex(arg, in_text=in_text)))
            continue
        if ch == "\\":
            if i + 1 >= n:
                i += 1
                continue
            nxt = s[i + 1]
            if nxt == "\\":
                nodes.append(("newline",))
                i += 2
                continue
            if nxt in _SPACING_CMDS:
                nodes.append(("space", _SPACING_CMDS[nxt]))
                i += 2
                continue
            if nxt in _ESCAPED_LITERAL_CMDS:
                nodes.append(("text", nxt, in_text))
                i += 2
                continue
            if nxt.isalpha():
                j = i + 1
                while j < n and s[j].isalpha():
                    j += 1
                cmd = s[i + 1 : j]
                i = j
                if cmd in _DROP_CMDS:
                    continue
                if cmd in _SPACING_CMDS:
                    nodes.append(("space", _SPACING_CMDS[cmd]))
                    continue
                if cmd in ("begin", "end"):
                    _env, i = _read_arg(s, i)
                    continue
                if cmd in _FRAC_CMDS:
                    num_s, i = _read_arg(s, i)
                    den_s, i = _read_arg(s, i)
                    nodes.append(("frac", _parse_latex(num_s), _parse_latex(den_s)))
                    continue
                if cmd == "sqrt":
                    idx_s, i = _read_optional_bracket(s, i)
                    body_s, i = _read_arg(s, i)
                    idx_nodes = _parse_latex(idx_s) if idx_s is not None else None
                    nodes.append(("sqrt", idx_nodes, _parse_latex(body_s)))
                    continue
                if cmd in _UNWRAP_CMDS:
                    arg_s, i = _read_arg(s, i)
                    nodes.append(("group", _parse_latex(arg_s, in_text=cmd in _TEXT_MODE_CMDS), cmd in _TEXT_MODE_CMDS))
                    continue
                if cmd in _GREEK_AND_SYMBOLS:
                    nodes.append(("sym", _GREEK_AND_SYMBOLS[cmd]))
                    continue
                if cmd in ("pmod", "bmod"):
                    if cmd == "pmod":
                        arg_s, i = _read_arg(s, i)
                        nodes.append(("text", " (mod ", True))
                        nodes.extend(_parse_latex(arg_s))
                        nodes.append(("text", ")", True))
                    else:
                        nodes.append(("text", " mod ", True))
                    continue
                # Unknown command (including \sin, \cos, \log, \ln, \exp, \max, \min, etc.): emit name cleanly.
                nodes.append(("text", cmd, in_text))
                continue
            # Other escaped char: emit literal without backslash.
            nodes.append(("text", nxt, in_text))
            i += 2
            continue
        if ch in " \t\r\n":
            j = i
            while j < n and s[j] in " \t\r\n":
                j += 1
            nodes.append(("space", " "))
            i = j
            continue
        if ch == "}":
            i += 1
            continue
        # Collect contiguous plain characters.
        j = i + 1
        while j < n and s[j] not in "\\{}^_ \t\r\n":
            j += 1
        nodes.append(("text", s[i:j], in_text))
        i = j
    return nodes


def _is_degree_node(nodes: list[tuple]) -> bool:
    return len(nodes) == 1 and nodes[0] == ("sym", "°")


def _collapse_math_spaces(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" +([,.;:!?)\]])", r"\1", text)
    text = re.sub(r"([(\[]) +", r"\1", text)
    text = re.sub(r" *° *", "°", text)
    return text.strip()


def _render_nodes_unicode(nodes: list[tuple]) -> str:
    out: list[str] = []
    for node in nodes:
        kind = node[0]
        if kind == "text":
            out.append(node[1])
        elif kind == "sym":
            out.append(node[1])
        elif kind == "space":
            out.append(node[1])
        elif kind == "newline":
            out.append("; ")
        elif kind == "group":
            out.append(_render_nodes_unicode(node[1]))
        elif kind == "frac":
            num = _collapse_math_spaces(_render_nodes_unicode(node[1]))
            den = _collapse_math_spaces(_render_nodes_unicode(node[2]))
            num_fmt = f"({num})" if _MATH_OP_BREAK_RE.search(num) else num
            den_simple = bool(_SIMPLE_VAR_RE.match(den)) or (
                bool(_SIMPLE_ATOM_RE.match(den)) and len(den) == 1
            )
            den_fmt = den if den_simple else f"({den})"
            out.append(f"{num_fmt}/{den_fmt}")
        elif kind == "sqrt":
            idx_nodes, body_nodes = node[1], node[2]
            body = _collapse_math_spaces(_render_nodes_unicode(body_nodes))
            body_fmt = body if _SIMPLE_ATOM_RE.match(body) else f"({body})"
            if idx_nodes is not None:
                idx = _collapse_math_spaces(_render_nodes_unicode(idx_nodes))
                if idx and all(c in "0123456789+-=()" for c in idx):
                    out.append(f"{idx.translate(_SUP_UNICODE)}√{body_fmt}")
                else:
                    out.append(f"root({idx}, {body})")
            else:
                out.append(f"√{body_fmt}")
        elif kind == "sup":
            if _is_degree_node(node[1]):
                out.append("°")
            else:
                sup_txt = _collapse_math_spaces(_render_nodes_unicode(node[1]))
                if sup_txt and all(c in "0123456789+-=()" for c in sup_txt):
                    out.append(sup_txt.translate(_SUP_UNICODE))
                else:
                    out.append(f"^({sup_txt})" if len(sup_txt) > 1 else f"^{sup_txt}")
        elif kind == "sub":
            sub_txt = _collapse_math_spaces(_render_nodes_unicode(node[1]))
            out.append(sub_txt if _SIMPLE_ATOM_RE.match(sub_txt) else f"({sub_txt})")
    result = _collapse_math_spaces("".join(out))
    # Tighten e.g. "2π RC" -> "2πRC" only when a single digit/symbol immediately precedes plain vars
    return result


def latex_to_unicode(expr: str) -> str:
    """Convert a LaTeX math expression into clean plain Unicode text."""
    if not expr:
        return ""
    nodes = _parse_latex(expr.strip())
    raw = _render_nodes_unicode(nodes)
    # Remove spaces inserted right between '2π' and variable names like 'RC' inside tight terms, while keeping '10 kΩ' and '48 Ω'.
    raw = re.sub(r"(\d)\s*([π])(?=\s*[A-Za-z])", r"\1\2", raw)
    raw = re.sub(r"([π])\s+([A-Z]{1,2}\b)", r"\1\2", raw)
    return raw


def _render_nodes_html(nodes: list[tuple]) -> str:
    out: list[str] = []
    for node in nodes:
        kind = node[0]
        if kind == "text":
            out.append(html.escape(node[1]))
        elif kind == "sym":
            out.append(html.escape(node[1]))
        elif kind == "space":
            out.append(node[1])
        elif kind == "newline":
            out.append("<br/>")
        elif kind == "group":
            out.append(_render_nodes_html(node[1]))
        elif kind == "frac":
            num_plain = _collapse_math_spaces(_render_nodes_unicode(node[1]))
            den_plain = _collapse_math_spaces(_render_nodes_unicode(node[2]))
            num_h = _render_nodes_html(node[1]).strip()
            den_h = _render_nodes_html(node[2]).strip()
            if _MATH_OP_BREAK_RE.search(num_plain):
                num_h = f"({num_h})"
            den_simple = bool(_SIMPLE_VAR_RE.match(den_plain)) or (
                bool(_SIMPLE_ATOM_RE.match(den_plain)) and len(den_plain) == 1
            )
            if not den_simple:
                den_h = f"({den_h})"
            out.append(f"{num_h}/{den_h}")
        elif kind == "sqrt":
            idx_nodes, body_nodes = node[1], node[2]
            body_plain = _collapse_math_spaces(_render_nodes_unicode(body_nodes))
            body_h = _render_nodes_html(body_nodes).strip()
            if not _SIMPLE_ATOM_RE.match(body_plain):
                body_h = f"({body_h})"
            if idx_nodes is not None:
                idx_h = _render_nodes_html(idx_nodes).strip()
                out.append(f"<sup>{idx_h}</sup>√{body_h}")
            else:
                out.append(f"√{body_h}")
        elif kind == "sup":
            if _is_degree_node(node[1]):
                out.append("°")
            else:
                sup_h = _render_nodes_html(node[1]).strip()
                out.append(f"<sup>{sup_h}</sup>")
        elif kind == "sub":
            sub_h = _render_nodes_html(node[1]).strip()
            out.append(f"<sub>{sub_h}</sub>")
    joined = "".join(out)
    joined = re.sub(r"[ \t]+", " ", joined)
    joined = re.sub(r" *° *", "°", joined)
    joined = re.sub(r" +([,.;:!?)\]])", r"\1", joined)
    joined = re.sub(r"([(\[]) +", r"\1", joined)
    return joined.strip()


def latex_to_html(expr: str, *, display: bool = False, palette: Any = None) -> str:
    """Convert a LaTeX math expression into Qt-safe HTML."""
    if not expr:
        return ""
    colors = _extract_colors(palette)
    inner = _render_nodes_html(_parse_latex(expr.strip()))
    # Tighten e.g. "2π RC" -> "2πRC" without disturbing "10 kΩ" or "48 Ω"
    inner = re.sub(r"(\d)\s*([π])\s+([A-Z]{1,2}(?:<sub>|</|\b))", r"\1\2\3", inner)
    font = "'Segoe UI Variable','Segoe UI','Cambria Math',sans-serif"
    if display:
        return (
            f'<table width="100%" cellspacing="0" cellpadding="0" '
            f'style="background-color:{colors.code_bg};border:1px solid {colors.code_border};'
            f'margin-top:4px;margin-bottom:6px;">'
            f'<tr><td align="center" style="padding:7px 12px;color:{colors.ink};'
            f'font-family:{font};font-size:10.5pt;">{inner}</td></tr></table>'
        )
    return f'<span style="color:{colors.ink};font-family:{font};">{inner}</span>'


def _is_singular(num_str: str) -> bool:
    try:
        return float(num_str) == 1.0
    except ValueError:
        return False


def _verbalize_units(text: str) -> str:
    """Expand electronic/measurement units (Ω, kΩ, µF, °C, etc.) into natural speech."""
    # Normalize Greek mu (U+03BC) to micro sign (U+00B5) for uniform matching.
    s = text.replace("μ", "µ")

    def _replace_num_unit(match: re.Match[str]) -> str:
        num = match.group(1)
        unit_key = re.sub(r"\s+", "", match.group(2))
        pair = _UNIT_KEY_MAP.get(unit_key)
        if not pair:
            return match.group(0)
        word = pair[0] if _is_singular(num) else pair[1]
        return f"{num} {word}"

    s = _NUM_UNIT_EXACT_RE.sub(_replace_num_unit, s)
    for pat, _singular, plural in _UNIT_PATTERNS:
        s = pat.sub(f" {plural} ", s)
    return s


def _render_nodes_speech(nodes: list[tuple]) -> str:
    out: list[str] = []
    for idx, node in enumerate(nodes):
        kind = node[0]
        if kind == "text":
            txt = node[1]
            in_text = bool(node[2]) if len(node) > 2 else False
            if not in_text:
                # Handle minus sign inside math (not hyphens inside \text{low-pass}).
                txt = re.sub(r"(?<!\S)-(\d)", r"minus \1", txt)
                txt = re.sub(r"(\s)-(\s)", r"\1minus\2", txt)
                txt = re.sub(r"(?<=[A-Za-z0-9)\]])-(?=[A-Za-z0-9(\[])", " minus ", txt)
                txt = txt.replace("+", " plus ")
                # Separate glued digits/pi/variables inside math? Keep "R1", "48" intact.
            out.append(txt)
        elif kind == "sym":
            out.append(node[1])
        elif kind == "space":
            out.append(node[1])
        elif kind == "newline":
            out.append(", ")
        elif kind == "group":
            out.append(_render_nodes_speech(node[1]))
        elif kind == "frac":
            num = _render_nodes_speech(node[1]).strip()
            den = _render_nodes_speech(node[2]).strip()
            out.append(f" {num} over {den} ")
        elif kind == "sqrt":
            idx_nodes, body_nodes = node[1], node[2]
            body = _render_nodes_speech(body_nodes).strip()
            if idx_nodes is not None:
                root_n = _render_nodes_speech(idx_nodes).strip()
                if root_n == "2":
                    out.append(f" square root of {body} ")
                elif root_n == "3":
                    out.append(f" cube root of {body} ")
                else:
                    out.append(f" root {root_n} of {body} ")
            else:
                out.append(f" square root of {body} ")
        elif kind == "sup":
            if _is_degree_node(node[1]):
                out.append("°")
            else:
                sup_txt = _render_nodes_speech(node[1]).strip()
                if sup_txt == "2":
                    out.append(" squared ")
                elif sup_txt == "3":
                    out.append(" cubed ")
                else:
                    out.append(f" to the power of {sup_txt} ")
        elif kind == "sub":
            sub_txt = _collapse_math_spaces(_render_nodes_unicode(node[1]))
            out.append(sub_txt)
        # Ensure space if a symbol like \pi is directly followed by a letter variable in the AST.
        if kind == "sym" and node[1] in _SPEECH_GREEK and idx + 1 < len(nodes):
            nxt = nodes[idx + 1]
            if nxt[0] in ("text", "sym", "group"):
                out.append(" ")
    return "".join(out)


def latex_to_speech(expr: str) -> str:
    """Convert a LaTeX math expression into natural spoken English."""
    if not expr:
        return ""
    nodes = _parse_latex(expr.strip())
    s = _render_nodes_speech(nodes)
    # Insert boundary between digit and Greek pi (e.g. "2π" -> "2 pi")
    s = re.sub(r"(\d)([παβγΓδΔεθΘλΛσΣτφΦψρηζω])", r"\1 \2", s)
    s = _verbalize_units(s)
    for sym, word in _SPEECH_SYMBOLS:
        s = s.replace(sym, word)
    # Avoid replacing standalone µ already handled by unit expansion; expand any remaining µ.
    s = s.replace("µ", " micro ").replace("μ", " micro ")
    for gr, word in _SPEECH_GREEK.items():
        s = s.replace(gr, f" {word} ")
    # Clean stray syntax characters and collapse spaces.
    s = s.replace("\\", "").replace("{", "").replace("}", "").replace("$", "")
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    return s.strip()


# ---------------------------------------------------------------------------
# Code-safe math span scanner
# ---------------------------------------------------------------------------


def _looks_like_inline_math(inner: str, char_after_close: str) -> bool:
    """Apply strict currency guard so '$5 and $10' stays literal while '$48\\,\\Omega$' matches."""
    if not inner:
        return False
    if inner[0].isspace() or inner[-1].isspace():
        return False
    if char_after_close and char_after_close.isdigit():
        return False
    if any(ch in _MATH_SIGNAL_CHARS for ch in inner):
        return True
    if _PLAIN_NUMBER_RE.match(inner):
        return False
    if _CURRENCY_PROSE_RE.match(inner):
        return False
    # Reject multi-word plain prose inside single $...$ (e.g. "$5 each and $10")
    words = [w for w in inner.split() if re.search(r"[A-Za-z]", w)]
    if len(words) >= 2:
        return False
    return True


def _find_closing_inline_dollar(text: str, start: int) -> int:
    """Find closing unescaped `$` for inline math starting right after opening `$`."""
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "\n" and i + 1 < n and text[i + 1] == "\n":
            return -1
        if ch == "$":
            return i
        i += 1
    return -1


def _find_closing_pair(text: str, start: int, closer: str) -> int:
    """Find closing delimiter (e.g. `$$`, `\\]`, `\\)`), skipping escaped backslashes."""
    i = start
    n = len(text)
    clen = len(closer)
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            if text[i : i + clen] == closer:
                return i
            i += 2
            continue
        if text[i : i + clen] == closer:
            return i
        i += 1
    return -1


def _scan_fenced_block_end(text: str, line_start: int) -> int | None:
    """If line at `line_start` opens a CommonMark fence block, return index past its closing line."""
    line_end = text.find("\n", line_start)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end]
    m = _FENCE_START_RE.match(line)
    if not m:
        return None
    marker = m.group(2)
    info = m.group(3)
    fence_char = marker[0]
    fence_len = len(marker)
    # In CommonMark, backtick fence info strings may not contain backticks (those are inline code spans).
    if fence_char == "`" and "`" in info:
        return None
    pos = line_end + 1 if line_end < len(text) else len(text)
    close_re = re.compile(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
    n = len(text)
    while pos < n:
        nxt_end = text.find("\n", pos)
        if nxt_end == -1:
            nxt_end = n
        if close_re.match(text[pos:nxt_end]):
            return nxt_end + 1 if nxt_end < n else n
        pos = nxt_end + 1 if nxt_end < n else n
    return n


def _replace_math_outside_code(
    text: str,
    on_math: Callable[..., str],
    *,
    streaming: bool = False,
    pass_next_char: bool = False,
) -> str:
    """Scan `text`, leaving code fences and inline code spans untouched, calling `on_math(expr, display)`."""
    def _emit(expr: str, display: bool, open_idx: int, next_idx: int) -> str:
        if pass_next_char:
            prev_nl = text.rfind("\n", 0, open_idx)
            is_line_start = not text[prev_nl + 1 : open_idx].strip(" \t")
            nxt_ch = text[next_idx] if next_idx < len(text) else ""
            return on_math(expr, display, is_line_start, nxt_ch)
        return on_math(expr, display)

    out: list[str] = []
    i = 0
    n = len(text)
    at_line_start = True

    while i < n:
        if at_line_start:
            fence_end = _scan_fenced_block_end(text, i)
            if fence_end is not None:
                out.append(text[i:fence_end])
                i = fence_end
                at_line_start = True
                continue

        ch = text[i]

        # Inline code span (exact backtick run length)
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            run_len = j - i
            close_idx = -1
            k = j
            while k < n:
                if text[k] == "`":
                    k2 = k
                    while k2 < n and text[k2] == "`":
                        k2 += 1
                    if k2 - k == run_len:
                        close_idx = k2
                        break
                    k = k2
                else:
                    k += 1
            if close_idx != -1:
                seg = text[i:close_idx]
                out.append(seg)
                at_line_start = seg.endswith("\n")
                i = close_idx
                continue
            out.append(text[i:j])
            i = j
            at_line_start = False
            continue

        # Escaped sequences and \(...\) / \[...\] math
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "[":
                end = _find_closing_pair(text, i + 2, "\\]")
                if end != -1:
                    out.append(_emit(text[i + 2 : end], True, i, end + 2))
                    i = end + 2
                    at_line_start = False
                    continue
                if streaming:
                    expr = _trim_partial_latex_cmd(text[i + 2 :])
                    out.append(_emit(expr, True, i, n))
                    break
            elif nxt == "(":
                end = _find_closing_pair(text, i + 2, "\\)")
                if end != -1:
                    out.append(_emit(text[i + 2 : end], False, i, end + 2))
                    i = end + 2
                    at_line_start = False
                    continue
                if streaming:
                    expr = _trim_partial_latex_cmd(text[i + 2 :])
                    out.append(_emit(expr, False, i, n))
                    break
            elif nxt in ("\\", "$"):
                out.append(text[i : i + 2])
                i += 2
                at_line_start = False
                continue

        # Display math $$...$$
        if ch == "$" and i + 1 < n and text[i + 1] == "$":
            end = _find_closing_pair(text, i + 2, "$$")
            if end != -1:
                out.append(_emit(text[i + 2 : end], True, i, end + 2))
                i = end + 2
                at_line_start = False
                continue
            if streaming:
                expr = _trim_partial_latex_cmd(text[i + 2 :])
                out.append(_emit(expr, True, i, n))
                break

        # Inline math $...$
        if ch == "$":
            end = _find_closing_inline_dollar(text, i + 1)
            if end != -1:
                inner = text[i + 1 : end]
                after = text[end + 1] if end + 1 < n else ""
                if _looks_like_inline_math(inner, after):
                    out.append(_emit(inner, False, i, end + 1))
                    i = end + 1
                    at_line_start = False
                    continue
            elif streaming:
                tail = text[i + 1 :]
                if tail and not tail[0].isspace() and any(c in _MATH_SIGNAL_CHARS for c in tail):
                    expr = _trim_partial_latex_cmd(tail)
                    out.append(_emit(expr, False, i, n))
                    break

        out.append(ch)
        at_line_start = ch == "\n"
        i += 1

    return "".join(out)


def _trim_partial_latex_cmd(expr: str) -> str:
    """Drop an incomplete trailing backslash command like `\\Om` during streaming."""
    return re.sub(r"\\(?:[A-Za-z]+|[,;:!\s])?$", "", expr)


def _soft_close_streaming_markdown(text: str) -> str:
    """Softly close dangling inline code or bold markers at EOF during streaming."""
    # Walk outside fenced blocks to avoid modifying open code fences.
    out: list[str] = []
    i = 0
    n = len(text)
    at_line_start = True
    open_backtick: int = 0
    bold_parity = 0

    while i < n:
        if at_line_start and open_backtick == 0:
            fence_end = _scan_fenced_block_end(text, i)
            if fence_end is not None:
                out.append(text[i:fence_end])
                i = fence_end
                at_line_start = True
                continue
        ch = text[i]
        if ch == "\\" and i + 1 < n and open_backtick == 0:
            out.append(text[i : i + 2])
            i += 2
            at_line_start = False
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            run_len = j - i
            if open_backtick == 0:
                open_backtick = run_len
            elif run_len == open_backtick:
                open_backtick = 0
            out.append(text[i:j])
            i = j
            at_line_start = False
            continue
        if open_backtick == 0 and ch == "*" and i + 1 < n and text[i + 1] == "*":
            bold_parity ^= 1
            out.append("**")
            i += 2
            at_line_start = False
            continue
        out.append(ch)
        at_line_start = ch == "\n"
        i += 1

    result = "".join(out)
    if open_backtick > 0:
        # Remove empty trailing backticks, or close dangling inline code span.
        if result.endswith("`" * open_backtick):
            result = result[: -open_backtick]
        else:
            result += "`" * open_backtick
    elif bold_parity == 1:
        if result.endswith("**"):
            result = result[:-2]
        elif result.endswith("\n"):
            pass
        else:
            result += "**"
    return result


# ---------------------------------------------------------------------------
# Qt-safe HTML renderer over markdown-it-py token stream
# ---------------------------------------------------------------------------


def _is_safe_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _make_sentinel_prefix(text: str) -> str:
    prefix = "IMAMATH"
    while prefix in text:
        prefix += "X"
    return prefix


def _render_inline_tokens(
    tokens: list[Token],
    colors: _MathColors,
    placeholders: dict[str, tuple[str, bool]],
    *,
    strip_task_checkbox: bool = False,
) -> str:
    out: list[str] = []
    link_stack: list[bool] = []

    def _style_plain(raw: str) -> str:
        escaped = html.escape(raw)
        # Keep ASCII '->' intact (e.g. ptr->next, -> int); highlight Unicode '→'.
        return escaped.replace(
            "→", f'<span style="color:{colors.cyan_ink};font-weight:600">→</span>'
        )

    for idx, tok in enumerate(tokens):
        ttype = tok.type
        if ttype == "text":
            content = tok.content
            if strip_task_checkbox and idx == 0:
                m = _TASK_PREFIX_RE.match(content)
                if m:
                    is_done = m.group(1).lower() == "x"
                    glyph = "☑" if is_done else "☐"
                    glyph_col = colors.cyan_ink if is_done else colors.ink_3
                    out.append(f'<span style="color:{glyph_col};">{glyph}</span>&nbsp;')
                    content = content[m.end() :]
            out.append(_style_plain(content))
        elif ttype == "code_inline":
            code_txt = html.escape(tok.content)
            out.append(
                f'<code style="background-color:{colors.code_bg};color:{colors.cyan_ink};'
                f"font-family:'Cascadia Code','Consolas',monospace;font-size:9.5pt;\">"
                f"&nbsp;{code_txt}&nbsp;</code>"
            )
        elif ttype == "strong_open":
            out.append(f'<b style="color:{colors.ink};font-weight:600">')
        elif ttype == "strong_close":
            out.append("</b>")
        elif ttype == "em_open":
            out.append("<i>")
        elif ttype == "em_close":
            out.append("</i>")
        elif ttype == "s_open":
            out.append("<s>")
        elif ttype == "s_close":
            out.append("</s>")
        elif ttype in ("softbreak", "hardbreak"):
            out.append("<br/>")
        elif ttype == "link_open":
            href = str((tok.attrs or {}).get("href", "") or "").strip()
            if _is_safe_url(href):
                link_stack.append(True)
                out.append(
                    f'<a href="{html.escape(href, quote=True)}" '
                    f'style="color:{colors.cyan_ink};text-decoration:underline;">'
                )
            else:
                link_stack.append(False)
        elif ttype == "link_close":
            if link_stack and link_stack.pop():
                out.append("</a>")
        elif ttype == "image":
            alt = tok.content or ""
            if not alt and tok.children:
                alt = "".join(c.content for c in tok.children if c.type == "text")
            label = alt.strip() or "image"
            out.append(html.escape(f"[{label}]"))
        elif ttype in ("html_inline", "html_block"):
            out.append(html.escape(tok.content))
        elif tok.content:
            out.append(_style_plain(tok.content))

    return "".join(out)


def _render_code_block(raw_code: str, lang: str, colors: _MathColors) -> str:
    lang_clean = lang.strip().split()[0] if lang.strip() else ""
    body_raw = raw_code.rstrip("\r\n").replace("\t", "    ")
    escaped_body = html.escape(body_raw)
    # Preserve leading indentation and consecutive spaces reliably in Qt QTextDocument.
    body_lines: list[str] = []
    for ln in escaped_body.split("\n"):
        lead = len(ln) - len(ln.lstrip(" "))
        if lead > 0:
            ln = ("&nbsp;" * lead) + ln[lead:]
        ln = ln.replace("  ", "&nbsp;&nbsp;")
        body_lines.append(ln)
    body_html = "<br/>".join(body_lines)
    lang_row = (
        f'<tr><td style="color:{colors.ink_3};font-family:\'Segoe UI Variable\',\'Segoe UI\',sans-serif;'
        f'font-size:8.5pt;font-weight:600;padding:6px 10px 0px 10px;">{html.escape(lang_clean)}</td></tr>'
        if lang_clean
        else ""
    )
    body_pad = "3px 10px 7px 10px" if lang_clean else "7px 10px 7px 10px"
    return (
        f'<table width="100%" cellspacing="0" cellpadding="0" '
        f'style="background-color:{colors.code_bg};border:1px solid {colors.code_border};'
        f'margin-top:4px;margin-bottom:6px;">'
        f"{lang_row}"
        f'<tr><td style="padding:{body_pad};">'
        f'<span style="color:{colors.ink};font-family:\'Cascadia Code\',\'Consolas\',monospace;'
        f'font-size:9.2pt;">{body_html}</span>'
        f"</td></tr></table>"
    )


def _render_tokens(
    tokens: list[Token],
    colors: _MathColors,
    placeholders: dict[str, tuple[str, bool]],
) -> str:
    out: list[str] = []
    i = 0
    n = len(tokens)
    context_stack: list[str] = []
    table_in_head = False

    def _render_align(tok: Token) -> str:
        style = str((tok.attrs or {}).get("style", "") or "")
        m = _SAFE_ALIGN_RE.search(style)
        return f"text-align:{m.group(1).lower()};" if m else ""

    # Count top-level blocks to omit trailing bottom margin on single-line replies.
    top_blocks = 0
    depth = 0
    for t in tokens:
        if t.nesting == 1:
            if depth == 0:
                top_blocks += 1
            depth += 1
        elif t.nesting == -1:
            depth = max(0, depth - 1)
        elif depth == 0 and t.type in ("fence", "code_block", "hr"):
            top_blocks += 1

    while i < n:
        tok = tokens[i]
        ttype = tok.type

        if ttype == "heading_open":
            tag = tok.tag or "h3"
            size_map = {"h1": "13pt", "h2": "12pt", "h3": "11pt", "h4": "10.5pt", "h5": "10pt", "h6": "10pt"}
            weight = "700" if tag in ("h1", "h2") else "600"
            size = size_map.get(tag, "11pt")
            out.append(
                f'<{tag} style="color:{colors.ink};font-size:{size};font-weight:{weight};'
                f'margin:4px 0px 3px 0px;">'
            )
            context_stack.append("heading")
            i += 1
            continue

        if ttype == "heading_close":
            tag = tok.tag or "h3"
            out.append(f"</{tag}>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "paragraph_open":
            # Detect sole display-math paragraph so we don't nest <table> inside <p>.
            if i + 2 < n and tokens[i + 1].type == "inline" and tokens[i + 2].type == "paragraph_close":
                inline_raw = tokens[i + 1].content.strip()
                if inline_raw in placeholders and placeholders[inline_raw][1]:
                    expr, _ = placeholders[inline_raw]
                    out.append(latex_to_html(expr, display=True, palette=colors))
                    i += 3
                    continue
            in_nested = any(c in ("li", "blockquote", "th", "td") for c in context_stack)
            if in_nested or top_blocks <= 1:
                margin = "0px"
            else:
                margin = "0px 0px 6px 0px"
            out.append(f'<p style="margin:{margin};">')
            context_stack.append("p")
            i += 1
            continue

        if ttype == "paragraph_close":
            out.append("</p>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "inline":
            strip_task = len(context_stack) >= 2 and context_stack[-2] == "li" and context_stack[-1] == "p"
            out.append(
                _render_inline_tokens(
                    tok.children or [],
                    colors,
                    placeholders,
                    strip_task_checkbox=strip_task,
                )
            )
            i += 1
            continue

        if ttype in ("fence", "code_block"):
            lang = tok.info if ttype == "fence" else ""
            out.append(_render_code_block(tok.content, lang, colors))
            i += 1
            continue

        if ttype == "bullet_list_open":
            out.append('<ul style="margin:2px 0px 4px 16px;">')
            context_stack.append("ul")
            i += 1
            continue

        if ttype == "bullet_list_close":
            out.append("</ul>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "ordered_list_open":
            start_attr = (tok.attrs or {}).get("start")
            start_html = f' start="{int(start_attr)}"' if start_attr is not None else ""
            out.append(f'<ol{start_html} style="margin:2px 0px 4px 16px;">')
            context_stack.append("ol")
            i += 1
            continue

        if ttype == "ordered_list_close":
            out.append("</ol>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "list_item_open":
            out.append('<li style="margin:1px 0px;">')
            context_stack.append("li")
            i += 1
            continue

        if ttype == "list_item_close":
            out.append("</li>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "blockquote_open":
            out.append(
                f'<table width="100%" cellspacing="0" cellpadding="0" '
                f'style="margin:4px 0px 6px 0px;"><tr>'
                f'<td width="3" style="background-color:{colors.accent_border};padding:0px;"></td>'
                f'<td style="padding:3px 10px;color:{colors.ink_2};">'
            )
            context_stack.append("blockquote")
            i += 1
            continue

        if ttype == "blockquote_close":
            out.append("</td></tr></table>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "table_open":
            out.append(
                f'<table cellspacing="0" cellpadding="0" '
                f'style="border-collapse:collapse;margin:4px 0px 6px 0px;'
                f'border:1px solid {colors.code_border};">'
            )
            context_stack.append("table")
            i += 1
            continue

        if ttype == "table_close":
            out.append("</table>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "thead_open":
            table_in_head = True
            out.append("<thead>")
            i += 1
            continue

        if ttype == "thead_close":
            table_in_head = False
            out.append("</thead>")
            i += 1
            continue

        if ttype == "tbody_open":
            out.append("<tbody>")
            i += 1
            continue

        if ttype == "tbody_close":
            out.append("</tbody>")
            i += 1
            continue

        if ttype == "tr_open":
            out.append("<tr>")
            i += 1
            continue

        if ttype == "tr_close":
            out.append("</tr>")
            i += 1
            continue

        if ttype == "th_open":
            align = _render_align(tok)
            out.append(
                f'<th style="background-color:{colors.code_bg};'
                f'border:1px solid {colors.code_border};padding:4px 8px;'
                f'color:{colors.ink};font-weight:600;{align}">'
            )
            context_stack.append("th")
            i += 1
            continue

        if ttype == "th_close":
            out.append("</th>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "td_open":
            align = _render_align(tok)
            bg = f"background-color:{colors.code_bg};font-weight:600;" if table_in_head else ""
            out.append(
                f'<td style="{bg}border:1px solid {colors.code_border};padding:4px 8px;'
                f'color:{colors.ink_2};{align}">'
            )
            context_stack.append("td")
            i += 1
            continue

        if ttype == "td_close":
            out.append("</td>")
            if context_stack:
                context_stack.pop()
            i += 1
            continue

        if ttype == "hr":
            out.append(
                f'<hr style="border:none;background-color:{colors.code_border};height:1px;margin:6px 0px;"/>'
            )
            i += 1
            continue

        if ttype in ("html_block", "html_inline"):
            out.append(html.escape(tok.content))
            i += 1
            continue

        i += 1

    return "".join(out)


def render_markdown_html(
    text: str,
    palette: Any,
    *,
    streaming: bool = False,
) -> str:
    """Render untrusted Markdown + LaTeX math into safe, themed Qt RichText HTML."""
    if not text:
        return ""

    colors = _extract_colors(palette)
    source = text.replace("\r\n", "\n").replace("\r", "\n")
    if streaming:
        source = _soft_close_streaming_markdown(source)

    prefix = _make_sentinel_prefix(source)
    placeholders: dict[str, tuple[str, bool]] = {}

    def _stash_math(expr: str, display: bool) -> str:
        key = f"{prefix}{len(placeholders)}END"
        placeholders[key] = (expr, display)
        if display:
            return f"\n\n{key}\n\n"
        return key

    prepared = _replace_math_outside_code(source, _stash_math, streaming=streaming)
    tokens = _MD.parse(prepared)
    rendered = _render_tokens(tokens, colors, placeholders)

    # Restore math placeholders cleanly with themed HTML.
    for key, (expr, display) in placeholders.items():
        if key in rendered:
            rendered = rendered.replace(key, latex_to_html(expr, display=display, palette=colors))

    return f'<div style="color:{colors.ink_2};line-height:142%;">{rendered}</div>'


# ---------------------------------------------------------------------------
# Plain-text preview (HistoryDrawer) & Speech conversion (TTS)
# ---------------------------------------------------------------------------


def convert_math_for_speech(text: str) -> str:
    """Replace LaTeX math spans outside code blocks/spans with spoken English."""
    if not text:
        return ""

    def _to_spoken(expr: str, display: bool, is_line_start: bool, next_ch: str) -> str:
        spoken = latex_to_speech(expr)
        if not spoken:
            return ""
        if (
            display
            and is_line_start
            and next_ch in ("", "\n", "\r")
            and not spoken.endswith((".", "!", "?", ":", ";", "…"))
        ):
            return f" {spoken}. "
        return f" {spoken} "

    return _replace_math_outside_code(
        text,
        _to_spoken,
        streaming=False,
        pass_next_char=True,
    )


def markdown_to_plain_preview(text: str, max_chars: int = 220) -> str:
    """Flatten Markdown + LaTeX math into clean plain text suitable for QLabel(PlainText)."""
    if not text:
        return ""

    source = text.replace("\r\n", "\n").replace("\r", "\n")
    # Convert LaTeX math outside code spans first so \$ / code stay protected.
    source = _replace_math_outside_code(
        source,
        lambda expr, _display: latex_to_unicode(expr),
        streaming=False,
    )

    lines_out: list[str] = []
    fence: str | None = None
    for raw in source.split("\n"):
        if fence is None:
            m = _FENCE_START_RE.match(raw)
            if m and not (m.group(2)[0] == "`" and "`" in m.group(3)):
                fence = m.group(2)
                continue
        else:
            stripped = raw.strip()
            if stripped.startswith(fence[0] * len(fence)) and set(stripped) == {fence[0]}:
                fence = None
            else:
                if stripped:
                    lines_out.append(stripped)
            continue

        line = raw
        if _TABLE_SEP_RE.match(line) or re.match(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$", line):
            continue
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
        line = re.sub(r"^\s*(?:>\s?)+", "", line)
        line = re.sub(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+", "", line)
        task_m = _TASK_PREFIX_RE.match(line)
        if task_m:
            line = ("☑ " if task_m.group(1).lower() == "x" else "☐ ") + line[task_m.end() :]
        if "|" in line and line.strip().startswith("|"):
            line = " ".join(cell.strip() for cell in line.strip().strip("|").split("|") if cell.strip())
        line = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"(`+)(.+?)\1", r"\2", line)
        for _ in range(2):
            line = re.sub(r"(\*{1,3}|~~)(?=\S)(.+?)(?<=\S)\1", r"\2", line)
            line = re.sub(r"(?<!\w)(_{1,3})(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", line)
        # Unescape common Markdown backslash escapes (e.g. \$48 -> $48).
        line = re.sub(r"\\([\\`*_{}\[\]()#+\-.!$|])", r"\1", line)
        if line.strip():
            lines_out.append(line.strip())

    flat = re.sub(r"\s+", " ", " ".join(lines_out)).strip()
    if max_chars > 0 and len(flat) > max_chars:
        if max_chars == 1:
            return "…"
        return flat[: max_chars - 1].rstrip() + "…"
    return flat
