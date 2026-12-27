"""A formula is held to the form a workbook file stores, before any file is opened.

A spreadsheet application repairs a workbook with a malformed formula by removing the
formula, so one is refused here with a sentence that says how to write it.
"""

from __future__ import annotations

import pytest
from persona.files.operations import CellWrite
from pydantic import ValidationError


@pytest.mark.parametrize(
    ("formula", "says"),
    [
        ("=", "needs something after"),
        ("=  ", "needs something after"),
        ("=SUM(A1;A2)", "with commas"),
        ('=IF(A1="a;b";1;2)', "with commas"),
        ("=1,5*A1", "with a point"),
        ("=SUM(", "closing bracket"),
        ("=SUM(A1))", "closing bracket"),
        ("=SUM({1,2)", "closing bracket"),
        ("=Table1[Amount", "closing bracket"),
        ("=A1]", "closing bracket"),
        ('="open', "straight double quotes"),
        ("='My sheet!A1", "single quotes"),
        ("=IF(A1=\u201cyes\u201d,1,2)", "straight double quotes"),
        ("=A1+", "operator"),
        ("==A1", "operator"),
        ("=*A1", "operator"),
        pytest.param("=" + "1+" * 4096 + "1", "8192 characters", id="too long"),
    ],
)
def test_a_malformed_formula_is_refused_with_how_to_write_it(formula: str, says: str) -> None:
    with pytest.raises(ValidationError) as caught:
        CellWrite(ref="A1", formula=formula)
    (error,) = caught.value.errors()
    assert says in error["msg"]


@pytest.mark.parametrize(
    "formula",
    [
        "=1",
        "=-A1",
        "=+A1%",
        "=@A1",
        "=A1#",
        "=SUM(A1:A9,B2)",
        '=IF(A1>=1.5,"a;b (""c"") [")',
        "='O''Brien; (2)'!A1",
        "='[Book 1.xlsx]Jan'!$A$1",
        "=[1]Jan!A1",
        "=SUM({1,2;3,4})",
        "=SUM(Table1[[#This Row],[a'];'[b]])",
        "=SUM(A:A,1:1)",
        "=A:A,12:12",
        "=IFERROR(A1,#N/A)",
        "=IF(,1,)",
        "=LET(x,1,\n x+1) ",
        pytest.param("=" + "1+" * 4095 + "1", id="as long as it may be"),
    ],
)
def test_a_well_formed_formula_is_taken_as_written(formula: str) -> None:
    assert CellWrite(ref="A1", formula=formula).formula == formula
