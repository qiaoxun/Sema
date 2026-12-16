import pytest
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from semantic_layer.compiler import ast_guard as ast_guard_module
from semantic_layer.compiler.ast_guard import ASTGuard, validate_virtual_view_sql
from semantic_layer.compiler.time_compiler import build_time_bucket_expr
from semantic_layer.domain.dsl_schema import DSLValidationError


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT unknown_fn(id) FROM orders",
        "DELETE FROM orders",
        "SELECT id FROM pg_catalog.pg_tables",
        "SELECT id FROM pg_catalog.public.foo",
        "SELECT id FROM public.pg_catalog.foo",
    ],
)
def test_validate_security_rejections_use_shared_error_code(sql: str) -> None:
    ast = sqlglot.parse_one(sql)
    with pytest.raises(DSLValidationError) as exc_info:
        ASTGuard().validate(ast)

    assert exc_info.value.error.error_code == "AST_SECURITY_VIOLATION"


def test_virtual_view_requires_rls_columns_in_every_union_branch() -> None:
    with pytest.raises(DSLValidationError) as exc_info:
        validate_virtual_view_sql(
            "SELECT tenant_id, id FROM orders UNION ALL SELECT id FROM archived_orders",
            required_rls_columns={"tenant_id"},
        )

    assert exc_info.value.error.error_code == "AST_SECURITY_VIOLATION"
    assert exc_info.value.error.details == {"violation": "rls_projection"}


def test_virtual_view_checks_outer_alias_names_not_hidden_source_columns() -> None:
    with pytest.raises(DSLValidationError):
        validate_virtual_view_sql(
            "SELECT tenant_id AS unrelated_name FROM orders",
            required_rls_columns={"tenant_id"},
        )
    assert validate_virtual_view_sql(
        "SELECT tenant_id AS tenant_id FROM orders",
        required_rls_columns={"tenant_id"},
    )


def test_validate_accepts_time_compiler_mysql_and_int_bucket_nodes() -> None:
    for dialect, granularity, physical_format in (
        ("mysql", "week", "date"),
        ("mysql", "quarter", "date"),
        ("mysql", "quarter", "int_yyyymmdd"),
        ("doris", "week", "int_yyyymmdd"),
    ):
        bucket = build_time_bucket_expr(
            exp.column("dt", table="orders"), granularity, physical_format, dialect
        )
        ast = exp.select(bucket).from_("orders")
        assert ASTGuard().validate(ast, dialect=dialect) is ast


def test_validate_rejects_unknown_generated_function() -> None:
    ast = sqlglot.parse_one("SELECT unknown_generated_fn(order_date) FROM orders")
    with pytest.raises(DSLValidationError):
        ASTGuard().validate(ast)


def test_validate_accepts_select_cte_and_union() -> None:
    for sql in (
        "SELECT COUNT(*) FROM orders",
        "WITH base AS (SELECT id FROM orders) SELECT id FROM base",
        "SELECT id FROM orders UNION ALL SELECT id FROM archived_orders",
    ):
        ast = sqlglot.parse_one(sql)
        assert ASTGuard().validate(ast, dialect="postgresql") is ast


@pytest.mark.parametrize("sql", [
    "SELECT * FROM orders TABLESAMPLE (10 PERCENT)",
    "SELECT * FROM orders PIVOT (SUM(amount) FOR kind IN ('a'))",
    "SELECT * FROM orders MATCH_RECOGNIZE (PARTITION BY id)",
])
def test_validate_rejects_unsupported_structural_nodes(sql: str) -> None:
    with pytest.raises(DSLValidationError) as exc_info:
        ASTGuard().validate(sqlglot.parse_one(sql), dialect="postgresql")
    assert exc_info.value.error.error_code == "AST_SECURITY_VIOLATION"


def test_validate_rejects_sql_size_limit() -> None:
    with pytest.raises(DSLValidationError) as exc_info:
        validate_virtual_view_sql("SELECT '" + ("x" * 1_000_000) + "'")
    assert exc_info.value.error.details["violation"] == "sql_size_limit"


def test_validate_rejects_ast_node_limit() -> None:
    sql = "SELECT " + ", ".join(f"{i} AS c{i}" for i in range(2_001))
    with pytest.raises(DSLValidationError) as exc_info:
        validate_virtual_view_sql(sql)
    assert exc_info.value.error.details["violation"] == "ast_node_limit"


def test_validate_rejects_ast_depth_limit_from_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    parser_error = ParseError("Maximum recursion depth exceeded while parsing SELECT secret FROM accounts")

    def raise_parser_error(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise parser_error

    monkeypatch.setattr(ast_guard_module.sqlglot, "parse", raise_parser_error)

    with pytest.raises(DSLValidationError) as exc_info:
        validate_virtual_view_sql("SELECT secret FROM accounts")

    assert exc_info.value.error.error_code == "AST_SECURITY_VIOLATION"
    assert exc_info.value.error.details["violation"] == "ast_depth_limit"
    assert "secret" not in exc_info.value.error.message
    assert "accounts" not in exc_info.value.error.message


def test_validate_does_not_leak_sql_for_genuine_parse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser_error = ParseError("Invalid expression near SELECT secret FROM accounts")

    def raise_parser_error(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise parser_error

    monkeypatch.setattr(ast_guard_module.sqlglot, "parse", raise_parser_error)

    with pytest.raises(DSLValidationError) as exc_info:
        validate_virtual_view_sql("SELECT secret FROM accounts")

    assert exc_info.value.error.error_code == "AST_GUARD_PARSE_ERROR"
    assert exc_info.value.error.message == "SQL parsing failed."
    assert "secret" not in exc_info.value.error.message
    assert "accounts" not in exc_info.value.error.message


def test_validate_accepts_standard_date_expressions_and_functions() -> None:
    for sql in (
        "SELECT CURRENT_DATE FROM orders",
        "SELECT CURRENT_TIMESTAMP FROM orders",
        "SELECT DATE_ADD(order_date, INTERVAL 1 DAY) FROM orders",
    ):
        ast = sqlglot.parse_one(sql)
        assert ASTGuard().validate(ast, dialect="postgresql") is ast


def test_validate_accepts_structural_predicates_placeholders_and_mysql_date_bucket() -> None:
    postgres_ast = sqlglot.parse_one(
        "SELECT id FROM orders WHERE tenant_id = ? AND amount >= ?",
        read="postgres",
    )
    assert ASTGuard().validate(postgres_ast, dialect="postgresql") is postgres_ast

    mysql_ast = sqlglot.parse_one(
        "SELECT DATE_FORMAT(order_date, '%Y-%m') FROM orders WHERE status = ?",
        read="mysql",
    )
    assert isinstance(mysql_ast.find(exp.TimeToStr), exp.TimeToStr)
    assert ASTGuard().validate(mysql_ast, dialect="mysql") is mysql_ast


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM orders WHERE id = ?",
        "SELECT id FROM orders WHERE id <> ?",
        "SELECT id FROM orders WHERE id > ?",
        "SELECT id FROM orders WHERE id >= ?",
        "SELECT id FROM orders WHERE id < ?",
        "SELECT id FROM orders WHERE id <= ?",
        "SELECT id FROM orders WHERE name LIKE ?",
        "SELECT id FROM orders WHERE id BETWEEN ? AND ?",
        "SELECT id FROM orders WHERE id IN (?, ?)",
        "SELECT id FROM orders WHERE id IS NULL",
    ],
)
def test_validate_accepts_all_dsl_filter_operator_ast_nodes(sql: str) -> None:
    ast = sqlglot.parse_one(sql, read="postgres")

    assert ASTGuard().validate(ast, dialect="postgresql") is ast


def test_validate_rejects_unknown_fn_with_placeholder() -> None:
    ast = sqlglot.parse_one("SELECT unknown_fn(id) FROM orders WHERE id = ?")
    with pytest.raises(DSLValidationError) as exc_info:
        ASTGuard().validate(ast)
    assert exc_info.value.error.error_code == "AST_SECURITY_VIOLATION"


@pytest.mark.parametrize("sql", ["SELECT 1; SELECT 2", "DELETE FROM orders", "SELECT pg_sleep(1)", "SELECT unknown_fn(id) FROM orders"])
def test_validate_rejects_unsafe_sql(sql: str) -> None:
    asts = sqlglot.parse(sql)
    ast = asts if len(asts) > 1 else asts[0]
    with pytest.raises(DSLValidationError):
        ASTGuard().validate(ast, dialect="postgresql")


@pytest.mark.parametrize("sql", [
    "INSERT INTO orders VALUES (1)",
    "UPDATE orders SET id = 1",
    "DROP TABLE orders",
    "SELECT id INTO new_orders FROM orders",
    "SET x = 1",
    "SELECT dblink_connect('x')",
])
def test_validate_rejects_forbidden_nodes_and_functions(sql: str) -> None:
    ast = sqlglot.parse_one(sql)
    with pytest.raises(DSLValidationError):
        ASTGuard().validate(ast, dialect="mysql")


def test_virtual_view_requires_rls_columns_and_rejects_catalogs_and_hints() -> None:
    assert validate_virtual_view_sql(
        "SELECT tenant_id, id FROM orders", dialect="doris", required_rls_columns={"tenant_id"}
    )
    with pytest.raises(DSLValidationError):
        validate_virtual_view_sql("SELECT id FROM orders", dialect="doris", required_rls_columns={"tenant_id"})
    with pytest.raises(DSLValidationError):
        validate_virtual_view_sql("SELECT * FROM pg_catalog.pg_tables", dialect="postgresql")
    with pytest.raises(DSLValidationError):
        validate_virtual_view_sql("SELECT /*+ MAX_EXECUTION_TIME(1) */ id FROM orders", dialect="mysql")


def test_virtual_view_select_star_satisfies_rls_projection() -> None:
    assert validate_virtual_view_sql(
        "SELECT * FROM orders", dialect="postgresql", required_rls_columns={"tenant_id"}
    )
    assert validate_virtual_view_sql(
        "SELECT o.* FROM orders AS o", dialect="postgresql", required_rls_columns={"tenant_id"}
    )


@pytest.mark.parametrize(
    ("dialect", "sql"),
    [
        (
            "postgresql",
            "SELECT DISTINCT region_code FROM orders WHERE LOWER(CAST(region_code AS TEXT)) LIKE ? ESCAPE '\\' LIMIT ?",
        ),
        (
            "mysql",
            "SELECT DISTINCT region_code FROM orders WHERE LOWER(CAST(region_code AS CHAR)) LIKE ? ESCAPE '\\\\' LIMIT ?",
        ),
        (
            "doris",
            "SELECT DISTINCT region_code FROM orders WHERE LOWER(CAST(region_code AS VARCHAR)) LIKE ? ESCAPE '\\\\' LIMIT ?",
        ),
    ],
)
def test_validate_accepts_distinct_lower_cast_like_escape_across_dialects(
    dialect: str, sql: str
) -> None:
    read_dialect = "postgres" if dialect == "postgresql" else dialect
    ast = sqlglot.parse_one(sql, read=read_dialect)
    assert ASTGuard().validate(ast, dialect=dialect) is ast  # type: ignore[arg-type]
