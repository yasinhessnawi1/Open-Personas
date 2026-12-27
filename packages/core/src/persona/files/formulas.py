"""The form a formula has in a workbook file: checked before it is written, never evaluated.

A file stores every formula in one form, whatever language the spreadsheet application
speaks: English function names, commas between arguments, a point in decimals, and a prefix
before the name of a function newer than the file format. An application that meets another
form reports the workbook as damaged and removes the formula, or shows ``#NAME?``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

__all__ = ["formula_problem", "stored_formula"]

#: The longest formula Excel opens, in characters.
_MAX_FORMULA_CHARS = 8_192
_CLOSES = {"(": ")", "{": "}"}
_CURLY_QUOTES = "\u201c\u201d\u201e"
#: Outside a function's own brackets a comma joins references, so a number after it is a
#: decimal part (``1:1``, a whole row, is a reference).
_DECIMAL_COMMA = re.compile(r",\s*[0-9]+(?![0-9]|\s*:)")
_TOKEN = re.compile(r"<>|<=|>=|[-+*/^&=<>,;]|[^-+*/^&=<>,;\s]+")
_OPERATORS = frozenset(("<>", "<=", ">=", *"-+*/^&=<>"))
#: What stands right before the brackets of a call: a name, or what gave the function.
_CALLED = re.compile(r"([\w.]*)[\w.)\]#]\Z")
_FUNCTION_NAME = re.compile(r"[\w.]+\Z")
#: A name, a space, a bracket. After a cell (``A1 (B1)``) it is an intersection.
_SPACED_NAME = re.compile(r"(?:\A|[^\w.$!])([A-Za-z_][\w.]*)\s+\Z")
_CELL_NAME = re.compile(r"[A-Za-z]{1,3}[0-9]+\Z")
#: The longest function name looked at.
_MAX_NAME_CHARS = 64
#: The most arguments of functions where one more can only be a decimal comma.
_MOST_ARGUMENTS = {
    "IF": 3,
    "IFERROR": 2,
    "ROUND": 2,
    "ROUNDUP": 2,
    "ROUNDDOWN": 2,
    "ABS": 1,
    "INT": 1,
    "SQRT": 1,
}

_BOTH_SIDES = "a formula has a value on both sides of an operator, for example =A1+B1"
_POINT = "write a decimal number in a formula with a point, for example =1.5*A1"
_UNCLOSED = {
    '"': 'text in a formula stands between straight double quotes, for example =A1="yes"',
    "'": "a sheet name with spaces stands between single quotes, for example ='My sheet'!A1",
    "[": "every opening bracket in a formula needs its closing bracket, for example =SUM(A1:A9)",
}


@dataclass
class _Level:
    """What stands between one pair of brackets, with a quoted text, a name in brackets and
    an inner pair each as ``x``. The formula itself is the outermost level."""

    closes: str
    #: The function whose arguments these are, upper case; None when they are no arguments.
    function: str | None = None
    text: list[str] = field(default_factory=list)

    def problem(self) -> str | None:
        text = "".join(self.text).strip()
        if not text:
            if self.function is not None:
                return None
            return "a formula has something between the brackets, for example =(A1+B1)*2"
        if self.function is None and self.closes != "}" and _DECIMAL_COMMA.search(text):
            return _POINT
        if not self.closes and (text[0] in ",%" or text[-1] == ","):
            return _BOTH_SIDES
        value_before = False
        waiting = False  # for the right side of an operator
        for token in _TOKEN.findall(text):
            if token in _OPERATORS:
                if not value_before and token not in ("+", "-"):
                    return _BOTH_SIDES
                value_before, waiting = False, True
            elif token in (",", ";"):
                if waiting:
                    return _BOTH_SIDES
                value_before = False
            elif token[0] == "%" and not value_before:
                return _BOTH_SIDES
            else:
                value_before, waiting = True, False
        if waiting:
            return _BOTH_SIDES
        most = _MOST_ARGUMENTS.get(self.function or "")
        if most is not None and text.count(",") >= most:
            return f"{self.function} takes at most {most} argument{'s' * (most > 1)}; {_POINT}"
        return None


def formula_problem(formula: str) -> str | None:
    """Why ``formula`` is not one a workbook file can hold, as a sentence that says how to
    write it, or None.

    This checks the form alone: nothing is evaluated, an unknown function name is not looked
    up, and an argument may be left empty.
    """
    if not formula.startswith("="):
        return "a formula starts with '='"
    if len(formula) > _MAX_FORMULA_CHARS:
        return f"a formula is at most {_MAX_FORMULA_CHARS} characters; split it over more cells"
    if not formula[1:].strip():
        return "a formula needs something after '=', for example =SUM(A1:A9)"
    levels = [_Level("")]
    position = 1
    while position < len(formula):
        char = formula[position]
        position += 1
        if char in "\"'[":
            end = _quoted_end(formula, position, char)
            if end is None:
                return _UNCLOSED[char]
            position, char = end, "x"  # a value or a name stands here
        elif char in _CURLY_QUOTES:
            return _UNCLOSED['"']
        elif char in _CLOSES:
            if char == "(" and _spaced_name(formula, position - 1):
                return "write a function's name right before its bracket, for example =SUM(A1,A2)"
            levels[-1].text.append("x")
            levels.append(_Level(_CLOSES[char], _called(formula, position - 1, char)))
            continue
        elif char in ")}]":
            if levels[-1].closes != char:
                return _UNCLOSED["["]
            problem = levels.pop().problem()
            if problem is not None:
                return problem
            continue
        elif char == ";" and all(level.closes != "}" for level in levels):
            return "separate a formula's arguments with commas, for example =SUM(A1,A2)"
        levels[-1].text.append(char)
    if len(levels) > 1:
        return _UNCLOSED["["]
    return levels[0].problem()


def _spaced_name(formula: str, opening: int) -> bool:
    """Whether a function's name stands before the bracket at ``opening`` with a space."""
    name = _SPACED_NAME.search(formula[max(1, opening - _MAX_NAME_CHARS) : opening])
    return name is not None and _CELL_NAME.match(name[1]) is None


def _called(formula: str, opening: int, bracket: str) -> str | None:
    """The function called with the bracket at ``opening`` ("" when it has no name)."""
    before = formula[max(1, opening - _MAX_NAME_CHARS) : opening]
    if bracket != "(" or _CALLED.search(before) is None:
        return None
    name = _FUNCTION_NAME.search(before)
    return name.group().upper() if name is not None else ""


def _quoted_end(formula: str, position: int, opener: str) -> int | None:
    """Where the quoted text, quoted name or square brackets opened before ``position`` end.

    A doubled quote is a quote; inside square brackets an apostrophe escapes a character.
    """
    depth = 1
    while position < len(formula):
        char = formula[position]
        position += 1
        if opener == "[":
            if char == "'":
                position += 1
            elif char in "[]":
                depth += 1 if char == "[" else -1
                if not depth:
                    return position
        elif char == opener:
            if formula[position : position + 1] != opener:
                return position
            position += 1
    return None


# ----- names newer than the file format -------------------------------------------------

#: Functions added after the file format was fixed, which it stores as ``_xlfn.NAME`` (the
#: list XlsxWriter documents). ``LET``, ``LAMBDA`` and the functions that take a ``LAMBDA``
#: are left out: their variables need a prefix of their own, so they are stored as written.
_NEWER_NAMES = """
ACOT ACOTH AGGREGATE ARABIC ARRAYTOTEXT BASE BETA.DIST BETA.INV BINOM.DIST BINOM.DIST.RANGE
BINOM.INV BITAND BITLSHIFT BITOR BITRSHIFT BITXOR CEILING.MATH CEILING.PRECISE CHISQ.DIST
CHISQ.DIST.RT CHISQ.INV CHISQ.INV.RT CHISQ.TEST CHOOSECOLS CHOOSEROWS COMBINA CONCAT
CONFIDENCE.NORM CONFIDENCE.T COT COTH COVARIANCE.P COVARIANCE.S CSC CSCH DAYS DECIMAL DROP
ERF.PRECISE ERFC.PRECISE EXPAND EXPON.DIST F.DIST F.DIST.RT F.INV F.INV.RT F.TEST FILTER
FILTERXML FLOOR.MATH FLOOR.PRECISE FORECAST.ETS FORECAST.ETS.CONFINT
FORECAST.ETS.SEASONALITY FORECAST.ETS.STAT FORECAST.LINEAR FORMULATEXT GAMMA GAMMA.DIST
GAMMA.INV GAMMALN.PRECISE GAUSS HSTACK HYPGEOM.DIST IFNA IFS IMAGE IMCOSH IMCOT IMCSC IMCSCH
IMSEC IMSECH IMSINH IMTAN ISFORMULA ISOWEEKNUM LOGNORM.DIST LOGNORM.INV MAXIFS MINIFS
MODE.MULT MODE.SNGL MUNIT NEGBINOM.DIST NORM.DIST NORM.INV NORM.S.DIST NORM.S.INV
NUMBERVALUE PDURATION PERCENTILE.EXC PERCENTILE.INC PERCENTRANK.EXC PERCENTRANK.INC
PERMUTATIONA PHI POISSON.DIST QUARTILE.EXC QUARTILE.INC QUERYSTRING RANDARRAY RANK.AVG
RANK.EQ RRI SEC SECH SEQUENCE SHEET SHEETS SKEW.P SORT SORTBY STDEV.P STDEV.S SWITCH T.DIST
T.DIST.2T T.DIST.RT T.INV T.INV.2T T.TEST TAKE TEXTAFTER TEXTBEFORE TEXTJOIN TEXTSPLIT TOCOL
TOROW UNICHAR UNICODE UNIQUE VALUETOTEXT VAR.P VAR.S VSTACK WEBSERVICE WEIBULL.DIST WRAPCOLS
WRAPROWS XLOOKUP XMATCH XOR Z.TEST
"""
_NEWER = frozenset(_NEWER_NAMES.split())
#: These two take a second prefix.
_WORKSHEET_ONLY = frozenset(("FILTER", "SORT"))
#: Quoted text and names, left alone, or a function's name before its bracket.
_NAME_OR_QUOTED = re.compile(
    r'"(?:[^"]|"")*"'
    r"|'(?:[^']|'')*'"
    r"|\[(?:'.|[^\[\]']|\[(?:'.|[^\[\]'])*\])*\]"
    r"|(?<![\w.!\\])([A-Za-z][A-Za-z0-9.]*)(?=\()",
    re.DOTALL,
)


def stored_formula(formula: str) -> str:
    """``formula`` with the prefix the file format wants before each newer function's name.

    A formula that already has them is returned as it is, so what a read shows can be
    written back.
    """

    def _prefixed(match: re.Match[str]) -> str:
        name = (match.group(1) or "").upper()
        if name not in _NEWER:
            return match.group()
        return f"_xlfn.{'_xlws.' if name in _WORKSHEET_ONLY else ''}{name}"

    return _NAME_OR_QUOTED.sub(_prefixed, formula)
