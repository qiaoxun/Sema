from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Final

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from semantic_layer.compiler.dialect import DialectName, sqlglot_dialect
from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError

_MAX_SQL_BYTES: Final[int] = 1_000_000
_MAX_AST_NODES: Final[int] = 2_000
_MAX_AST_DEPTH: Final[int] = 100

# This is deliberately a structural allowlist.  SQLGlot can add expression
# classes as dialects evolve, so a new class must be reviewed before it can
# reach the compiler.
_ALLOWED_NODE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "Alias", "Anonymous", "And", "Array", "Between", "Boolean", "Case", "Cast", "Column",
        "Coalesce", "Concat", "CTE", "CurrentDate", "CurrentDatetime", "CurrentTime",
        "CurrentTimestamp", "CurrentTimestampLTZ", "CurrentTimezone", "DataType", "DateAdd",
        "DateDiff", "DateFormat", "DateSub", "DateTrunc", "DatetimeAdd", "DatetimeDiff",
        "DatetimeSub", "DatetimeTrunc", "Div", "EQ", "Escape", "Except", "Extract", "False", "Floor",
        "From", "Func", "GTE", "GT", "Group", "If", "In", "Identifier", "Interval", "Is",
        "Join", "LE", "LT", "LTE", "Like", "Literal", "Localtime", "Localtimestamp", "Max", "Min", "Mul",
        "NEQ", "Neg", "Not", "Null", "Nullif", "Or", "Order", "Ordered", "Paren", "Select",
        "Star", "Sub", "Subquery", "Sum", "Systimestamp", "Table", "TableAlias", "TimeTrunc",
        "TimestampAdd", "TimestampDiff", "TimestampSub", "TimestampTrunc", "Tuple", "Union",
        "Upper", "UtcDate", "UtcTime", "UtcTimestamp", "Where", "With", "Year", "Count",
        "Var", "Limit", "Add", "DataTypeParam", "Distinct", "NullSafeEQ", "Placeholder",
        "PseudoType", "TimeToStr", "TsOrDsToTimestamp", "StrToDate", "TsOrDsToDate",
        "Quarter",
        "Abs", "Avg", "Ceil", "Ceiling", "Date", "Time", "Trim", "Round", "Lower",
        "Length", "Greatest", "Least", "Month", "Day", "Substring", "Substr", "TryCast",
    }
)

_BLOCKED_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "benchmark",
        "dblink",
        "dblink_connect",
        "lo_export",
        "load_file",
        "pg_ls_dir",
        "pg_read_file",
        "pg_sleep",
        "query_to_xml",
        "sleep",
        "inet_client_addr",
    }
)

_ALLOWED_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "ABS",
        "AVG",
        "CASE",
        "CAST",
        "CEIL",
        "CEILING",
        "COALESCE",
        "CONCAT",
        "COUNT",
        "COUNT_DISTINCT",
        "DATE_ADD",
        "DATE_DIFF",
        "DATE_FORMAT",
        "DATE_SUB",
        "DATE_TRUNC",
        "DATETIME_ADD",
        "DATETIME_DIFF",
        "DATETIME_SUB",
        "DATETIME_TRUNC",
        "DAY",
        "EXTRACT",
        "FLOOR",
        "GREATEST",
        "IF",
        "LENGTH",
        "LEAST",
        "LOWER",
        "MAX",
        "MIN",
        "MONTH",
        "NULLIF",
        "ROUND",
        "SUBSTR",
        "SUBSTRING",
        "SUM",
        "TIME_TRUNC",
        "TIMESTAMP_ADD",
        "TIMESTAMP_DIFF",
        "TIMESTAMP_SUB",
        "TIMESTAMP_TRUNC",
        "TIME_TO_STR",
        "TS_OR_DS_TO_TIMESTAMP",
        "TS_OR_DS_TO_DATE",
        "STR_TO_DATE",
        "TRIM",
        "TRY_CAST",
        "UPPER",
        "WEEKDAY",
        "MAKEDATE",
        "QUARTER",
        "YEAR",
    }
)
_STANDARD_DATE_EXPRESSIONS: Final[tuple[type[exp.Expression], ...]] = (
    exp.CurrentDate,
    exp.CurrentDatetime,
    exp.CurrentTime,
    exp.CurrentTimestamp,
    exp.CurrentTimestampLTZ,
    exp.CurrentTimezone,
    exp.Localtime,
    exp.Localtimestamp,
    exp.Systimestamp,
    exp.UtcDate,
    exp.UtcTime,
    exp.UtcTimestamp,
)
_SYSTEM_SCHEMAS: Final[frozenset[str]] = frozenset(
    {"pg_catalog", "information_schema", "mysql", "performance_schema", "sys"}
)


def _fail(
    message: str,
    *,
    code: str = "AST_SECURITY_VIOLATION",
    details: dict[str, str] | None = None,
) -> DSLValidationError:
    return DSLValidationError(
        SelfHealingError(
            error_code=code,
            message=message,
            details=details or {},
            suggested_fix="Use a single read-only SELECT query with only approved functions and tables.",
        )
    )


def _function_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).upper()
    if isinstance(node, exp.Func):
        return str(node.sql_name()).upper()
    return ""


def _bounded_walk(ast: exp.Expression) -> tuple[list[exp.Expression], int]:
    nodes: list[exp.Expression] = []
    stack: list[tuple[exp.Expression, int]] = [(ast, 1)]
    max_depth = 0
    while stack:
        node, depth = stack.pop()
        nodes.append(node)
        max_depth = max(max_depth, depth)
        if len(nodes) > _MAX_AST_NODES:
            raise _fail(
                f"SQL AST exceeds the maximum of {_MAX_AST_NODES} nodes.",
                details={"violation": "ast_node_limit"},
            )
        if depth > _MAX_AST_DEPTH:
            raise _fail(
                f"SQL AST nesting exceeds the maximum depth of {_MAX_AST_DEPTH}.",
                details={"violation": "ast_depth_limit"},
            )
        stack.extend((child, depth + 1) for child in node.iter_expressions())
    return nodes, max_depth


class ASTGuard:
    """Fail-closed read-only SQLGlot AST guard shared by runtime and model validation."""

    def validate(
        self,
        ast: exp.Expression | Sequence[exp.Expression],
        *,
        dialect: DialectName = "postgresql",
    ) -> exp.Expression:
        del dialect  # Validation is dialect-independent after parsing into an AST.
        if isinstance(ast, Sequence) and not isinstance(ast, exp.Expression):
            if len(ast) != 1:
                raise _fail("SQL input must contain exactly one statement.")
            ast = ast[0]
        if not isinstance(ast, exp.Expression):
            raise _fail("SQL input must be a SQLGlot expression AST.")
        if not isinstance(ast, (exp.Select, exp.Union, exp.Subquery)):
            raise _fail(f"Root SQL node '{type(ast).__name__}' is not a read-only SELECT.")

        nodes, _ = _bounded_walk(ast)
        for node in nodes:
            node_name = type(node).__name__
            if node_name not in _ALLOWED_NODE_NAMES:
                raise _fail(f"Unsupported SQL node '{node_name}'.")
            if isinstance(node, exp.Hint):
                raise _fail("Optimizer hint comments are not permitted.")
            if isinstance(node, exp.Table) and any(
                str(qualifier).lower() in _SYSTEM_SCHEMAS
                for qualifier in (node.db, node.catalog)
                if qualifier
            ):
                raise _fail(
                    "System catalog schema is not permitted.",
                    details={"violation": "system_catalog_schema"},
                )
            if isinstance(node, _STANDARD_DATE_EXPRESSIONS):
                continue
            if isinstance(
                node,
                (
                    exp.And,
                    exp.Or,
                    exp.Not,
                    exp.EQ,
                    exp.NEQ,
                    exp.GT,
                    exp.GTE,
                    exp.LT,
                    exp.LTE,
                    exp.NullSafeEQ,
                ),
            ):
                continue
            if isinstance(node, exp.Func):
                name = _function_name(node)
                if name.lower() in _BLOCKED_FUNCTIONS:
                    raise _fail(f"Blocked function '{name.lower()}'.")
                if name not in _ALLOWED_FUNCTIONS:
                    raise _fail(f"Function '{name.lower()}' is not allowlisted.")
        return ast


def _outer_selects(ast: exp.Expression) -> tuple[exp.Select, ...]:
    if isinstance(ast, exp.Subquery):
        return _outer_selects(ast.this)
    if isinstance(ast, exp.Select):
        return (ast,)
    if isinstance(ast, exp.Union):
        return _outer_selects(ast.left) + _outer_selects(ast.right)
    return ()


def _projected_output_names(select: exp.Select) -> set[str]:
    projected: set[str] = set()
    for expression in select.expressions:
        if isinstance(expression, exp.Star):
            projected.add("*")
        elif isinstance(expression, exp.Alias):
            projected.add(expression.alias_or_name.lower())
        elif isinstance(expression, exp.Column):
            if isinstance(expression.this, exp.Star):
                projected.add("*")
            else:
                projected.add(expression.name.lower())
    return projected


def validate_virtual_view_sql(
    sql: str,
    *,
    dialect: DialectName = "postgresql",
    required_rls_columns: Collection[str] = (),
) -> exp.Expression:
    """Parse and validate virtual-view SQL without executing or rewriting its AST."""
    if len(sql.encode("utf-8")) > _MAX_SQL_BYTES:
        raise _fail(
            f"SQL input exceeds the maximum of {_MAX_SQL_BYTES} bytes.",
            details={"violation": "sql_size_limit"},
        )
    if "/*+" in sql.replace(" ", "").lower():
        raise _fail("Optimizer hint comments are not permitted.")
    try:
        statements = [statement for statement in sqlglot.parse(sql, read=sqlglot_dialect(dialect)) if statement]
    except ParseError as exc:
        if "maximum recursion depth exceeded" in str(exc).lower():
            raise _fail(
                "SQL nesting exceeds the parser safety limit.",
                details={"violation": "ast_depth_limit"},
            ) from exc
        raise _fail("SQL parsing failed.", code="AST_GUARD_PARSE_ERROR") from exc
    except RecursionError as exc:
        raise _fail(
            "SQL nesting exceeds the parser safety limit.",
            details={"violation": "ast_depth_limit"},
        ) from exc
    except ValueError as exc:
        raise _fail("SQL parsing failed.", code="AST_GUARD_PARSE_ERROR") from exc
    if len(statements) != 1:
        raise _fail("Virtual view must contain exactly one SQL statement.")
    ast = ASTGuard().validate(statements[0], dialect=dialect)
    selects = _outer_selects(ast)
    if not selects:
        raise _fail("Virtual view must contain an outermost SELECT.")
    required = {column.strip().lower() for column in required_rls_columns if column.strip()}
    for select in selects:
        projected = _projected_output_names(select)
        if "*" not in projected and not required.issubset(projected):
            missing = sorted(required - projected)
            raise _fail(
                f"Virtual view must project required RLS columns: {', '.join(missing)}.",
                details={"violation": "rls_projection"},
            )
    return ast
