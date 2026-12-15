from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import sqlglot
from sqlglot import exp

from semantic_layer.compiler.dialect import (
    BindContext,
    DialectName,
    null_safe_eq,
    render_query,
    sqlglot_dialect,
    typed_null_expr,
)

ALL_DIALECTS: tuple[DialectName, ...] = ("postgresql", "mysql", "doris")


def test_sqlglot_dialect_mapping() -> None:
    assert sqlglot_dialect("postgresql") == "postgres"
    assert sqlglot_dialect("mysql") == "mysql"
    assert sqlglot_dialect("doris") == "doris"
    with pytest.raises(ValueError, match="Unsupported"):
        sqlglot_dialect("sqlite")  # type: ignore[arg-type]


def test_bind_context_accumulates_params_and_emits_placeholders() -> None:
    ctx = BindContext()
    p1 = ctx.add_param("APAC")
    p2 = ctx.add_param(100)
    p3 = ctx.add_param(Decimal("42.50"))

    assert isinstance(p1, exp.Placeholder)
    assert isinstance(p2, exp.Placeholder)
    assert isinstance(p3, exp.Placeholder)
    assert p1 == exp.Placeholder()
    assert ctx.params == ["APAC", 100, Decimal("42.50")]


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_render_query_bind_placeholders_and_lineage_sql_without_mutating_ast(
    dialect: DialectName,
) -> None:
    ctx = BindContext()
    p_region = ctx.add_param("O'Reilly; DROP TABLE users;--")
    p_min = ctx.add_param(250)
    p_flag = ctx.add_param(True)
    p_dt = ctx.add_param(date(2026, 1, 15))

    ast = (
        exp.select(exp.column("order_id", table="t_sales_order"))
        .from_(
            exp.Table(
                this=exp.to_identifier("fact_sales_order"),
                db=exp.to_identifier("dwd"),
            ).as_("t_sales_order")
        )
        .where(
            exp.EQ(this=exp.column("region", table="t_sales_order"), expression=p_region),
            exp.GTE(this=exp.column("amount", table="t_sales_order"), expression=p_min),
            exp.EQ(this=exp.column("is_valid", table="t_sales_order"), expression=p_flag),
            exp.GTE(this=exp.column("dt", table="t_sales_order"), expression=p_dt),
        )
    )
    ast_snapshot = ast.copy()

    sql, bind_params, lineage_sql = render_query(ast, ctx, dialect)

    # Input AST must not be mutated
    assert ast == ast_snapshot
    assert len(list(ast.find_all(exp.Placeholder))) == 4

    # Executable SQL uses %s placeholders and exact ordered bind params
    assert sql.count("%s") == 4
    assert "?" not in sql
    assert bind_params == ["O'Reilly; DROP TABLE users;--", 250, True, date(2026, 1, 15)]

    # Lineage SQL renders readable, properly escaped literals with no raw placeholders
    assert "%s" not in lineage_sql
    assert "O''Reilly; DROP TABLE users;--" in lineage_sql
    assert "250" in lineage_sql
    assert "TRUE" in lineage_sql
    assert "2026-01-15" in lineage_sql

    # Lineage SQL parses cleanly back in target dialect
    parsed_lineage = sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect))
    assert isinstance(parsed_lineage, exp.Select)

    if dialect == "postgresql":
        parsed_sql = sqlglot.parse_one(sql, read=sqlglot_dialect(dialect))
        assert isinstance(parsed_sql, exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_render_query_preserves_sql_emission_order_when_with_added_last(
    dialect: DialectName,
) -> None:
    ctx = BindContext()
    p_outer = ctx.add_param("outer_val")
    p_cte = ctx.add_param("cte_val")

    cte_query = (
        exp.select(exp.column("id", table="t"))
        .from_(exp.Table(this=exp.to_identifier("tbl")).as_("t"))
        .where(exp.EQ(this=exp.column("k", table="t"), expression=p_cte))
    )
    main_query = (
        exp.select(exp.column("id", table="c"))
        .from_(exp.Table(this=exp.to_identifier("cte_a")).as_("c"))
        .where(exp.EQ(this=exp.column("v", table="c"), expression=p_outer))
        .with_("cte_a", as_=cte_query)
    )

    sql, bind_params, lineage_sql = render_query(main_query, ctx, dialect)

    # CTE appears before outer WHERE in emitted SQL, so bind_params must match SQL order
    assert sql.count("%s") == 2
    assert bind_params == ["cte_val", "outer_val"]
    assert lineage_sql.index("'cte_val'") < lineage_sql.index("'outer_val'")
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_render_query_escapes_question_marks_in_literals_and_diverse_types(
    dialect: DialectName,
) -> None:
    ctx = BindContext()
    p_qmark = ctx.add_param("why?")
    p_none = ctx.add_param(None)
    p_float = ctx.add_param(3.5)
    p_dt = ctx.add_param(datetime(2026, 3, 1, 12, 30, 0, tzinfo=UTC))

    ast = (
        exp.select(exp.Literal.string("literal?").as_("lbl"))
        .from_(exp.Table(this=exp.to_identifier("events"), db=exp.to_identifier("analytics")))
        .where(
            exp.EQ(this=exp.column("note"), expression=p_qmark),
            exp.EQ(this=exp.column("opt"), expression=p_none),
            exp.EQ(this=exp.column("score"), expression=p_float),
            exp.EQ(this=exp.column("ts"), expression=p_dt),
        )
    )

    sql, bind_params, lineage_sql = render_query(ast, ctx, dialect)

    assert sql.count("%s") == 4
    assert "'literal?'" in sql
    assert bind_params == ["why?", None, 3.5, datetime(2026, 3, 1, 12, 30, 0, tzinfo=UTC)]
    assert "'why?'" in lineage_sql
    assert "NULL" in lineage_sql
    assert "3.5" in lineage_sql
    assert "2026-03-01 12:30:00" in lineage_sql
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize(
    ("dialect", "expected_table"),
    [
        ("postgresql", '"schema"."table"'),
        ("mysql", "`schema`.`table`"),
        ("doris", "`schema`.`table`"),
    ],
)
def test_dialect_identifier_quoting(dialect: DialectName, expected_table: str) -> None:
    ast = exp.select(exp.column("col", table="table")).from_(
        exp.Table(this=exp.to_identifier("table"), db=exp.to_identifier("schema"))
    )
    sql, bind_params, lineage_sql = render_query(ast, BindContext(), dialect)

    assert expected_table in sql
    assert bind_params == []
    assert lineage_sql == sql
    parsed = sqlglot.parse_one(sql, read=sqlglot_dialect(dialect))
    assert isinstance(parsed, exp.Select)


@pytest.mark.parametrize(
    ("dialect", "data_type", "expected_sql"),
    [
        # PostgreSQL
        ("postgresql", "double", "CAST(NULL AS DOUBLE PRECISION)"),
        ("postgresql", "integer", "CAST(NULL AS BIGINT)"),
        ("postgresql", "decimal", "CAST(NULL AS NUMERIC)"),
        ("postgresql", "string", "CAST(NULL AS TEXT)"),
        ("postgresql", "date", "CAST(NULL AS DATE)"),
        ("postgresql", "datetime", "CAST(NULL AS TIMESTAMP)"),
        ("postgresql", "boolean", "CAST(NULL AS BOOLEAN)"),
        # MySQL
        ("mysql", "decimal", "CAST(NULL AS DECIMAL(18, 4))"),
        ("mysql", "double", "CAST(NULL AS DOUBLE)"),
        ("mysql", "integer", "CAST(NULL AS SIGNED)"),
        ("mysql", "string", "CAST(NULL AS CHAR)"),
        ("mysql", "date", "CAST(NULL AS DATE)"),
        ("mysql", "datetime", "CAST(NULL AS DATETIME)"),
        ("mysql", "boolean", "CAST(NULL AS UNSIGNED)"),
        # Doris
        ("doris", "double", "CAST(NULL AS DOUBLE)"),
        ("doris", "decimal", "CAST(NULL AS DECIMAL(18, 4))"),
        ("doris", "integer", "CAST(NULL AS BIGINT)"),
        ("doris", "string", "CAST(NULL AS VARCHAR)"),
        ("doris", "date", "CAST(NULL AS DATE)"),
        ("doris", "datetime", "CAST(NULL AS DATETIME)"),
        ("doris", "boolean", "CAST(NULL AS BOOLEAN)"),
    ],
)
def test_typed_null_expr_across_dialects(
    dialect: DialectName,
    data_type: str,
    expected_sql: str,
) -> None:
    expr = typed_null_expr(data_type, dialect)
    assert isinstance(expr, exp.Cast)
    rendered = expr.sql(dialect=sqlglot_dialect(dialect))
    assert rendered == expected_sql

    query = exp.select(expr.as_("val"))
    sql, _, lineage_sql = render_query(query, BindContext(), dialect)
    assert expected_sql in sql
    assert isinstance(sqlglot.parse_one(sql, read=sqlglot_dialect(dialect)), exp.Select)
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


def test_typed_null_expr_aliases_and_errors() -> None:
    assert typed_null_expr("timestamptz", "postgresql").sql(dialect="postgres") == (
        "CAST(NULL AS TIMESTAMP)"
    )
    assert typed_null_expr("float", "mysql").sql(dialect="mysql") == "CAST(NULL AS DOUBLE)"
    assert typed_null_expr("bigint", "doris").sql(dialect="doris") == "CAST(NULL AS BIGINT)"

    with pytest.raises(ValueError, match="Unsupported"):
        typed_null_expr("geography", "postgresql")


@pytest.mark.parametrize(
    ("dialect", "expected_fragment"),
    [
        ("postgresql", '"a"."k" IS NOT DISTINCT FROM "b"."k"'),
        ("mysql", "`a`.`k` <=> `b`.`k`"),
        ("doris", "`a`.`k` <=> `b`.`k`"),
    ],
)
def test_null_safe_eq_across_dialects(dialect: DialectName, expected_fragment: str) -> None:
    left = exp.column("k", table="a")
    right = exp.column("k", table="b")
    cond = null_safe_eq(left, right, dialect)

    assert isinstance(cond, exp.NullSafeEQ)
    query = exp.select(exp.Star()).from_("a").join("b", on=cond, join_type="LEFT")
    sql, _, lineage_sql = render_query(query, BindContext(), dialect)

    assert expected_fragment in sql
    assert isinstance(sqlglot.parse_one(sql, read=sqlglot_dialect(dialect)), exp.Select)
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


def test_render_query_rejects_mismatched_bind_context() -> None:
    ast = exp.select(exp.column("x")).where(
        exp.EQ(this=exp.column("a"), expression=exp.Placeholder())
    )
    with pytest.raises(ValueError, match="Placeholder"):
        render_query(ast, BindContext(), "postgresql")
