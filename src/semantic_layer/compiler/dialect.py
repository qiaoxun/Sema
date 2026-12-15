from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlglot import exp
from sqlglot.dialects.doris import Doris
from sqlglot.dialects.mysql import MySQL
from sqlglot.dialects.postgres import Postgres
from sqlglot.generator import Generator

DialectName = Literal["postgresql", "mysql", "doris"]

_SQLGLOT_DIALECT_MAP: dict[DialectName, str] = {
    "postgresql": "postgres",
    "mysql": "mysql",
    "doris": "doris",
}

_DATA_TYPE_ALIASES: dict[str, str] = {
    "double": "double",
    "float": "double",
    "double precision": "double",
    "integer": "integer",
    "int": "integer",
    "bigint": "integer",
    "signed": "integer",
    "decimal": "decimal",
    "numeric": "decimal",
    "decimal(18, 4)": "decimal",
    "string": "string",
    "text": "string",
    "varchar": "string",
    "char": "string",
    "date": "date",
    "datetime": "datetime",
    "timestamp": "datetime",
    "timestamptz": "datetime",
    "boolean": "boolean",
    "bool": "boolean",
    "unsigned": "boolean",
}


def sqlglot_dialect(dialect: DialectName) -> str:
    """Map semantic-layer dialect name to SQLGlot's dialect identifier."""
    mapped = _SQLGLOT_DIALECT_MAP.get(dialect)
    if mapped is None:
        raise ValueError(f"Unsupported SQL dialect: {dialect!r}")
    return mapped


def _build_typed_null_map() -> dict[DialectName, dict[str, exp.DataType | exp.PseudoType]]:
    return {
        "postgresql": {
            "double": exp.DataType.build("DOUBLE PRECISION", dialect="postgres"),
            "integer": exp.DataType.build("BIGINT", dialect="postgres"),
            # SQLGlot normalizes NUMERIC to DECIMAL; PseudoType preserves Postgres NUMERIC.
            "decimal": exp.PseudoType(this="NUMERIC"),
            "string": exp.DataType.build("TEXT", dialect="postgres"),
            "date": exp.DataType.build("DATE", dialect="postgres"),
            "datetime": exp.DataType.build("TIMESTAMP", dialect="postgres"),
            "boolean": exp.DataType.build("BOOLEAN", dialect="postgres"),
        },
        "mysql": {
            "double": exp.DataType.build("DOUBLE", dialect="mysql"),
            "integer": exp.DataType.build("SIGNED", dialect="mysql"),
            "decimal": exp.DataType.build("DECIMAL(18, 4)", dialect="mysql"),
            "string": exp.DataType.build("CHAR", dialect="mysql"),
            "date": exp.DataType.build("DATE", dialect="mysql"),
            "datetime": exp.DataType.build("DATETIME", dialect="mysql"),
            "boolean": exp.DataType.build("UNSIGNED", dialect="mysql"),
        },
        "doris": {
            "double": exp.DataType.build("DOUBLE", dialect="doris"),
            "integer": exp.DataType.build("BIGINT", dialect="doris"),
            "decimal": exp.DataType.build("DECIMAL(18, 4)", dialect="doris"),
            "string": exp.DataType.build("VARCHAR", dialect="doris"),
            "date": exp.DataType.build("DATE", dialect="doris"),
            "datetime": exp.DataType.build("DATETIME", dialect="doris"),
            "boolean": exp.DataType.build("BOOLEAN", dialect="doris"),
        },
    }


_TYPED_NULL_MAP = _build_typed_null_map()


@dataclass
class BindContext:
    """Tracks ordered query bind parameters and emits SQLGlot placeholder AST nodes."""

    params: list[Any] = field(default_factory=list)

    def add_param(self, value: Any) -> exp.Placeholder:
        """Append ``value`` and return a fresh placeholder AST node bound to its index."""
        idx = len(self.params)
        self.params.append(value)
        node = exp.Placeholder()
        node.meta["bind_index"] = idx
        return node


def typed_null_expr(data_type: str, dialect: DialectName) -> exp.Cast:
    """Build a dialect-appropriate ``CAST(NULL AS <type>)`` expression for UNION ALL alignment."""
    sg_dialect = sqlglot_dialect(dialect)
    canonical = _DATA_TYPE_ALIASES.get(data_type.strip().lower())
    if canonical is None:
        raise ValueError(f"Unsupported data_type for typed_null_expr: {data_type!r}")
    dtype = _TYPED_NULL_MAP[dialect][canonical]
    _ = sg_dialect
    return exp.cast(exp.Null(), dtype.copy())


def null_safe_eq(
    left: exp.Expression,
    right: exp.Expression,
    dialect: DialectName,
) -> exp.NullSafeEQ:
    """Build a NULL-safe equality node (``IS NOT DISTINCT FROM`` in PG, ``<=>`` in MySQL/Doris)."""
    sqlglot_dialect(dialect)
    return exp.NullSafeEQ(this=left, expression=right)


def _to_literal_expr(value: Any) -> exp.Expression:
    try:
        return exp.convert(value)
    except ValueError:
        return exp.Literal.string(str(value))


class _BindAwareGeneratorMixin(Generator):
    """Renders `%s` bind placeholders or escaped literal previews in exact SQL emission order."""

    def __init__(
        self,
        *,
        bind_params: list[Any],
        lineage_mode: bool,
        nonce: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._source_params = bind_params
        self._lineage_mode = lineage_mode
        self._nonce = nonce
        self._cursor = 0
        self.captured_params: list[Any] = []

    def _next_param_value(self, expression: exp.Placeholder) -> Any:
        bind_index = expression.meta.get("bind_index")
        if isinstance(bind_index, int):
            if not (0 <= bind_index < len(self._source_params)):
                raise ValueError(
                    f"Placeholder bind_index {bind_index} out of range for "
                    f"{len(self._source_params)} bound parameters."
                )
            return self._source_params[bind_index]

        if self._cursor >= len(self._source_params):
            raise ValueError(
                "Placeholder count exceeds bound parameters in BindContext."
            )
        val = self._source_params[self._cursor]
        self._cursor += 1
        return val

    def placeholder_sql(self, expression: exp.Placeholder) -> str:
        if expression.this or expression.args.get("jdbc"):
            return super().placeholder_sql(expression)

        val = self._next_param_value(expression)
        if self._lineage_mode:
            return self.sql(_to_literal_expr(val))

        seq = len(self.captured_params)
        self.captured_params.append(val)
        return f"__SL_BIND_{self._nonce}_{seq}__"


class _PostgresBindGenerator(_BindAwareGeneratorMixin, Postgres.Generator):
    pass


class _MySQLBindGenerator(_BindAwareGeneratorMixin, MySQL.Generator):
    pass


class _DorisBindGenerator(_BindAwareGeneratorMixin, Doris.Generator):
    pass


_GENERATOR_CLASSES: dict[DialectName, type[_BindAwareGeneratorMixin]] = {
    "postgresql": _PostgresBindGenerator,
    "mysql": _MySQLBindGenerator,
    "doris": _DorisBindGenerator,
}


def render_query(
    ast: exp.Expression,
    bind_ctx: BindContext,
    dialect: DialectName,
) -> tuple[str, list[Any], str]:
    """Render an AST into ``(sql, bind_params, lineage_sql)`` without mutating ``ast``."""
    sg_dialect = sqlglot_dialect(dialect)
    gen_cls = _GENERATOR_CLASSES[dialect]
    nonce = uuid.uuid4().hex

    sql_gen = gen_cls(
        bind_params=bind_ctx.params,
        lineage_mode=False,
        nonce=nonce,
        identify=True,
        dialect=sg_dialect,
    )
    raw_sql = sql_gen.sql(ast)

    # Reconstruct bind_params strictly in final left-to-right SQL string order
    # (SQLGlot evaluates SELECT/WHERE before WITH when assembling query strings).
    token_re = re.compile(rf"__SL_BIND_{nonce}_(\d+)__")
    ordered_params = [
        sql_gen.captured_params[int(match.group(1))]
        for match in token_re.finditer(raw_sql)
    ]
    sql = token_re.sub("%s", raw_sql)

    lineage_gen = gen_cls(
        bind_params=bind_ctx.params,
        lineage_mode=True,
        identify=True,
        dialect=sg_dialect,
    )
    lineage_sql = lineage_gen.sql(ast)

    return sql, ordered_params, lineage_sql
