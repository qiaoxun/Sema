from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import SQLAlchemyError

from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.exploratory_pipeline import ExploratoryCompilerPipeline
from semantic_layer.compiler.exploratory_validator import ExploratoryQueryValidator
from semantic_layer.domain.exploratory_dsl import ExploratoryQueryDSL
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle
from semantic_layer.execution.executor import QueryExecutor

pytestmark = pytest.mark.integration


class PostgreSQLAdapter:
    """Execute a compiled query against the fixture's real PostgreSQL connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        return await self.connection.exec_driver_sql(sql, tuple(params))

    async def get_backend_id(self) -> str:
        result = await self.connection.exec_driver_sql("SELECT pg_backend_pid() AS backend_id")
        return str(result.mappings().one()["backend_id"])

    async def begin_read_only(self) -> None:
        await self.connection.exec_driver_sql("BEGIN READ ONLY")


def _domain_ir() -> Any:
    return build_domain_ir(
        DomainBundle.model_validate(
            {
                "version": "1",
                "domain": "integration_sales",
                "datasource": "integration",
                "exploratory_queries": {"enabled": True, "allowed_roles": ["analyst"]},
                "entities": [
                    {
                        "name": "orders",
                        "primary_key": "id",
                        "physical_source": {"table": "sl_exploratory_orders"},
                        "rls_policies": [
                            {
                                "name": "tenant_isolation",
                                "column": "tenant_id",
                                "context_key": "tenant_id",
                                "operator": "eq",
                            }
                        ],
                        "exploratory": {
                            "enabled": True,
                            "mandatory_filters": [
                                {
                                    "name": "exclude_test_orders",
                                    "field": "is_test",
                                    "operator": "eq",
                                    "value": False,
                                }
                            ],
                        },
                        "measures": [
                            {
                                "name": "amount",
                                "column": "amount",
                                "type": "decimal",
                                "allow_exploratory": True,
                            }
                        ],
                        "dimensions": [
                            {"name": "region", "column": "region", "type": "string"},
                            {"name": "is_test", "column": "is_test", "type": "boolean", "hidden": True},
                        ],
                    }
                ],
            }
        ),
        tenant_id="tenant-a",
    )


def _request() -> ExploratoryQueryDSL:
    return ExploratoryQueryDSL.model_validate(
        {
            "domain": "integration_sales",
            "root_entity": "orders",
            "purpose": {
                "user_question": "Revenue by region",
                "reason": "integration test",
                "considered_metrics": [],
            },
            "aggregations": [{"function": "sum", "field": "orders.amount", "alias": "total"}],
            "dimensions": ["orders.region"],
            "limit": 10,
        }
    )


@pytest.mark.asyncio
async def test_exploratory_execution_enforces_rls_and_mandatory_filters(
    integration_database: Any, database_connection: Any
) -> None:
    """Compile and run an exploratory aggregate against a controlled PostgreSQL table."""
    if integration_database.dialect != "postgresql":
        pytest.skip("exploratory executor integration coverage uses PostgreSQL")

    try:
        await database_connection.exec_driver_sql(
            "CREATE TEMP TABLE sl_exploratory_orders ("
            "id integer, tenant_id text, region text, amount numeric, is_test boolean)"
        )
        await database_connection.exec_driver_sql(
            "INSERT INTO sl_exploratory_orders VALUES "
            "(1, 'tenant-a', 'east', 100, false), "
            "(2, 'tenant-a', 'east', 900, true), "
            "(3, 'tenant-b', 'east', 800, false), "
            "(4, 'tenant-a', 'west', 50, false)"
        )
        await database_connection.commit()
    except SQLAlchemyError as exc:  # configured integration accounts can be read-only
        await database_connection.rollback()
        pytest.skip(f"PostgreSQL integration account cannot create controlled temp table: {exc}")

    caller = CallerContext(
        tenant_id="tenant-a",
        user_id="integration-analyst",
        roles=("analyst",),
        can_execute_exploratory_query=True,
        trace_id="trace-integration-exploratory-001",
    )
    domain_ir = _domain_ir()
    validated = ExploratoryQueryValidator.validate(_request(), domain_ir, caller)
    compiled = ExploratoryCompilerPipeline().compile(
        validated, domain_ir, dialect="postgresql", caller_context=caller
    )
    result = await QueryExecutor(query_timeout_seconds=5).execute(
        compiled, PostgreSQLAdapter(database_connection), grants=["SELECT"]
    )

    assert result["rows"] == [
        {"region": "east", "total": Decimal(100)},
        {"region": "west", "total": Decimal(50)},
    ]
    assert "exclude_test_orders" in validated.mandatory_filter_names
    assert any(item["policy"] == "tenant_isolation" for item in compiled.audit_metadata)
