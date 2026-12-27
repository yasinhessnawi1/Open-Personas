"""A formula is held to the form a workbook file stores, before any file is opened.

A spreadsheet application repairs a workbook with a malformed formula by removing the
formula, so one is refused here with a sentence that says how to write it.
"""

from __future__ import annotations

import pytest
from persona.files.formulas import formula_problem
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


# Inside brackets: what no application accepts is refused, what is legal is not.


@pytest.mark.parametrize(
    ("formula", "says"),
    [
        ("=SUM(A1+)", "operator"),
        ("=SUM(*A1)", "operator"),
        ("=SUM(A1,*B1)", "operator"),
        ("=A1**B1", "operator"),
        ("=A1+*B1", "operator"),
        ("=IF(A1>,1,2)", "operator"),
        ("=IF(A1=>1,1,2)", "operator"),
        ("=SUM((A1&),1)", "operator"),
        ("=()", "between the brackets"),
        ("=1+( )", "between the brackets"),
        ("=(1,5+A1)*2", "with a point"),
        ("=ROUND((A1+2,5)*3,1)", "with a point"),
        ('=IF(A1>1,5,"Ja","Nei")', "with a point"),
        ("=ROUND(A1*1,25,2)", "with a point"),
    ],
)
def test_a_formula_malformed_inside_brackets_is_refused_too(formula: str, says: str) -> None:
    with pytest.raises(ValidationError) as caught:
        CellWrite(ref="A1", formula=formula)
    (error,) = caught.value.errors()
    assert says in error["msg"]


@pytest.mark.parametrize(
    "formula",
    [
        "=NOW()",
        "=SUM(-A1,+B1,@C1)",
        "=SUM(A1,,B1,)",
        "=IF(A1<>1,-1,2)",
        "=IF(A1<=-1,A1>=2,A1<3)",
        "=A1^-2*--B1",
        "=1E+5+SUM(1.5E-3)",
        "=SUM((A1:A3,B5),(1:1,5:5))",
        "=LARGE((A1,Table1[x]),2)",
        "=LAMBDA(x,x+1)(5)",
        "=LAMBDA(5)()",
        "=IFERROR(#DIV/0!,#N/A)",
        "=SUM({1,-2;3,4})",
        "=(A1+B1)%*2",
        "=SUM(10%,A1#)",
        '=IF(OR(A1="a,b",B1="*"),"+",)',
        "=SUM( A1 , B1 )",
        "=A1:A9 B1:B2",
        "=Jan:Mar!A1",
        "='a*(b'!A1/2",
        "=_xlfn.IFNA(A1,1)",
        "=SUM(Sheet1!#REF!)",
    ],
)
def test_a_legal_formula_with_brackets_is_taken_as_written(formula: str) -> None:
    assert CellWrite(ref="A1", formula=formula).formula == formula


@pytest.mark.parametrize("formula", ["=IF (A1>1,2,3)", "=SUM (A1,2)", "=NOW ()", "=1+sum  (A1)"])
def test_a_space_before_the_bracket_is_named(formula: str) -> None:
    assert "right before its bracket" in (formula_problem(formula) or "")


@pytest.mark.parametrize("formula", ["=A1 (B1)", "=2* (A1+B1)", '="SUM (" & A1', "=SUM( A1 )"])
def test_a_space_that_belongs_there_is_no_problem(formula: str) -> None:
    assert formula_problem(formula) is None
