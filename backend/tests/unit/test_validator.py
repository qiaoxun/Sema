from __future__ import annotations

from collections.abc import Collection
from pathlib import Path

import semantic_layer.domain.validator as validator_module
from semantic_layer.domain.ir import DomainIR, build_domain_ir
from semantic_layer.domain.validator import (
    StaticModelValidator,
    ValidationResult,
)
from semantic_layer.domain.yaml_loader import LoadedYAMLBundle, load_yaml_bundle
from semantic_layer.domain.yaml_schema import DomainBundle


class FakeSchemaProvider:
    """In-memory SchemaSnapshotProvider for unit tests."""

    def __init__(self, tables: dict[tuple[str, str], set[str] | None]) -> None:
        self._tables = tables

    def get_table_columns(self, datasource: str, table: str) -> Collection[str] | None:
        return self._tables.get((datasource, table))


class FakeImportProvider:
    """In-memory ImportedDomainProvider for unit tests."""

    def __init__(self, domains: dict[str, DomainIR]) -> None:
        self._domains = domains

    def get_published_domain(self, domain: str) -> DomainIR | None:
        return self._domains.get(domain)


def _line_of(text: str, needle: str) -> int:
    for idx, raw_line in enumerate(text.splitlines(), start=1):
        if needle in raw_line:
            return idx
    raise AssertionError(f"Needle {needle!r} not found in YAML text")


def _write_and_load(tmp_path: Path, yaml_text: str, filename: str = "domain.yaml") -> LoadedYAMLBundle:
    p = tmp_path / filename
    p.write_text(yaml_text, encoding="utf-8")
    return load_yaml_bundle(p)


def _make_crm_ir(datasource: str = "prod_doris") -> DomainIR:
    crm_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "core_crm",
            "datasource": datasource,
            "entities": [
                {
                    "name": "customer",
                    "physical_source": {"table": "dim.dim_customer"},
                    "primary_key": "customer_id",
                    "dimensions": [
                        {"name": "customer_id", "column": "customer_id", "type": "string"},
                        {"name": "tier", "column": "tier", "type": "string"},
                    ],
                }
            ],
            "metrics": [
                {
                    "name": "customer_count",
                    "type": "atomic",
                    "entity": "customer",
                    "expression": "COUNT_DISTINCT(customer_id)",
                }
            ],
        }
    )
    return build_domain_ir(crm_bundle)


def _valid_yaml_text() -> str:
    return (
        'version: "1.0"\n'
        "domain: sales_analytics\n"
        "datasource: prod_doris\n"
        "timezone: Asia/Shanghai\n"
        "imports:\n"
        "  - domain: core_crm\n"
        "    alias: crm\n"
        "entities:\n"
        "  - name: sales_order\n"
        "    physical_source:\n"
        "      table: dwd.fact_sales_order\n"
        "      partition:\n"
        "        column: dt\n"
        "        dimension: order_date\n"
        "        physical_format: date\n"
        "        require_filter: true\n"
        "        max_range_days: 366\n"
        "    primary_key: order_id\n"
        "    default_time_dimension: order_date\n"
        "    rls_policies:\n"
        "      - name: tenant_iso\n"
        "        column: tenant_id\n"
        "        context_key: tenant_id\n"
        "        operator: eq\n"
        "    measures:\n"
        "      - name: total_amount\n"
        "        column: total_amount\n"
        "        type: decimal\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "      - name: order_date\n"
        "        column: dt\n"
        "        type: date\n"
        "      - name: is_test\n"
        "        column: is_test\n"
        "        type: integer\n"
        "        hidden: true\n"
        "      - name: region\n"
        "        column: region_code\n"
        "        type: string\n"
        "    relationships:\n"
        "      - name: to_customer\n"
        "        target_entity: core_crm.customer\n"
        "        cardinality: many_to_one\n"
        '        join_on: "sales_order.customer_id = customer.customer_id AND customer.is_active = 1"\n'
        "        is_default: true\n"
        "metrics:\n"
        "  - name: gross_gmv\n"
        "    type: atomic\n"
        "    entity: sales_order\n"
        '    expression: "SUM(total_amount)"\n'
        "  - name: valid_gmv\n"
        "    type: derived\n"
        "    entity: sales_order\n"
        '    base_expression: "SUM(sales_order.total_amount)"\n'
        "    filters:\n"
        '      - "sales_order.is_test = 0"\n'
        "  - name: gross_order_count\n"
        "    type: atomic\n"
        "    entity: sales_order\n"
        '    expression: "COUNT(order_id)"\n'
        "  - name: valid_order_count\n"
        "    type: derived\n"
        "    base_metric: gross_order_count\n"
        "    filters:\n"
        '      - "is_test = 0"\n'
        "  - name: aov\n"
        "    type: composite\n"
        '    expression: "valid_gmv / valid_order_count"\n'
        "    non_additive: true\n"
        "verified_queries:\n"
        "  - id: vq_1\n"
        '    question: "华东有效成交额"\n'
        "    dsl:\n"
        '      metrics: ["valid_gmv"]\n'
        '      dimensions: ["sales_order.region"]\n'
        "      time_dimension:\n"
        '        name: "sales_order.order_date"\n'
        '        granularity: "month"\n'
        '        date_range: ["2026-01-01", "2026-03-31"]\n'
    )


def _valid_schema_provider() -> FakeSchemaProvider:
    return FakeSchemaProvider(
        {
            (
                "prod_doris",
                "dwd.fact_sales_order",
            ): {
                "order_id",
                "dt",
                "total_amount",
                "is_test",
                "region_code",
                "customer_id",
                "tenant_id",
            },
            (
                "prod_doris",
                "dim.dim_customer",
            ): {
                "customer_id",
                "tier",
                "is_active",
            },
        }
    )


def _assert_error(
    result: ValidationResult,
    rule_id: str,
    expected_line: int,
    file_path: str | None = None,
) -> None:
    assert result.valid is False
    matching = [
        issue
        for issue in result.issues
        if issue.rule_id == rule_id and issue.severity == "ERROR"
    ]
    assert matching, f"Expected {rule_id} ERROR, got issues={result.issues}"
    assert any(issue.line == expected_line for issue in matching), (
        f"Expected line {expected_line} for {rule_id}, got {[i.line for i in matching]}"
    )
    if file_path is not None:
        assert any(issue.file_path == file_path for issue in matching)


def test_clean_publish_valid_domain_bundle_passes(tmp_path: Path) -> None:
    loaded = _write_and_load(tmp_path, _valid_yaml_text())
    result = StaticModelValidator().validate(
        loaded,
        schema_provider=_valid_schema_provider(),
        import_provider=FakeImportProvider({"core_crm": _make_crm_ir()}),
    )
    assert result.valid is True
    assert result.errors == []
    assert result.issues == []


def test_clean_publish_supports_domain_bundle_convenience_wrapper() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "simple",
            "datasource": "prod_doris",
            "entities": [
                {
                    "name": "orders",
                    "physical_source": {"table": "dwd.orders"},
                    "primary_key": "order_id",
                    "measures": [{"name": "amt", "column": "amt", "type": "decimal"}],
                    "dimensions": [{"name": "order_id", "column": "order_id", "type": "string"}],
                }
            ],
            "metrics": [
                {
                    "name": "gmv",
                    "type": "atomic",
                    "entity": "orders",
                    "expression": "SUM(amt)",
                }
            ],
        }
    )
    result = StaticModelValidator().validate(bundle)
    assert result.valid is True
    assert result.errors == []
    assert any(i.rule_id == "VAL-004" and i.severity == "WARN" for i in result.issues)


def test_val_001_duplicate_names_and_schema_errors_with_line(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "      - name: order_id\n"
        "        column: order_id_2\n"
        "        type: string\n"
        "    relationships:\n"
        "      - name: dup_role\n"
        "        target_entity: orders\n"
        "        cardinality: many_to_one\n"
        '        join_on: "orders.order_id = orders.order_id"\n'
        "        exclude_from_auto_path: true\n"
        "      - name: dup_role\n"
        "        target_entity: orders\n"
        "        cardinality: many_to_one\n"
        '        join_on: "orders.order_id = orders.order_id_2"\n'
        "        exclude_from_auto_path: true\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "metrics:\n"
        "  - name: gmv\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "SUM(order_id)"\n'
        "  - name: gmv\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "COUNT(order_id)"\n'
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(loaded)
    _assert_error(result, "VAL-001", 11, str(tmp_path / "domain.yaml"))
    _assert_error(result, "VAL-001", 20, str(tmp_path / "domain.yaml"))
    _assert_error(result, "VAL-001", 25, str(tmp_path / "domain.yaml"))
    _assert_error(result, "VAL-001", 32, str(tmp_path / "domain.yaml"))

    bad_schema_yaml = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    measures:\n"
        "      - name: amt\n"
        "        column: amt\n"
        "        type: not_a_valid_type\n"
    )
    loaded_bad = _write_and_load(tmp_path, bad_schema_yaml, "bad.yaml")
    bad_res = StaticModelValidator().validate(loaded_bad)
    _assert_error(bad_res, "VAL-001", 10, str(tmp_path / "bad.yaml"))


def test_val_002_missing_primary_key_in_fields_and_crawled_columns(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    physical_source:\n"
        "      table: dwd.orders\n"
        "    primary_key: missing_pk\n"
        "    dimensions:\n"
        "      - name: region\n"
        "        column: region\n"
        "        type: string\n"
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    provider = FakeSchemaProvider({("prod_doris", "dwd.orders"): {"region"}})
    result = StaticModelValidator().validate(loaded, schema_provider=provider)
    _assert_error(result, "VAL-002", _line_of(yaml_text, "primary_key: missing_pk"))

    # Passes VAL-002 if crawled snapshot contains primary_key column
    provider_with_pk = FakeSchemaProvider({("prod_doris", "dwd.orders"): {"region", "missing_pk"}})
    res_ok = StaticModelValidator().validate(loaded, schema_provider=provider_with_pk)
    assert not [i for i in res_ok.issues if i.rule_id == "VAL-002"]


def test_val_003_cross_domain_imports_datasource_mismatch(tmp_path: Path) -> None:
    yaml_text = _valid_yaml_text()
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(
        loaded,
        schema_provider=_valid_schema_provider(),
        import_provider=FakeImportProvider({"core_crm": _make_crm_ir(datasource="prod_pg")}),
    )
    _assert_error(result, "VAL-003", _line_of(yaml_text, "- domain: core_crm"))


def test_val_004_physical_column_existence_error_and_warn(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    physical_source:\n"
        "      table: dwd.orders\n"
        "    primary_key: order_id\n"
        "    measures:\n"
        "      - name: total_amount\n"
        "        column: missing_col\n"
        "        type: decimal\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
    )
    loaded = _write_and_load(tmp_path, yaml_text)

    # Snapshot exists and lacks missing_col -> ERROR
    provider = FakeSchemaProvider({("prod_doris", "dwd.orders"): {"order_id"}})
    err_res = StaticModelValidator().validate(loaded, schema_provider=provider)
    _assert_error(err_res, "VAL-004", _line_of(yaml_text, "column: missing_col"))

    # Uncrawled (None) -> WARN, valid=True
    warn_res = StaticModelValidator().validate(loaded, schema_provider=FakeSchemaProvider({}))
    assert warn_res.valid is True
    assert warn_res.errors == []
    warns = [i for i in warn_res.issues if i.rule_id == "VAL-004" and i.severity == "WARN"]
    assert len(warns) >= 1
    assert warns[0].line == _line_of(yaml_text, "table: dwd.orders")


def test_virtual_view_validation_receives_requested_dialect(monkeypatch) -> None:
    captured: dict[str, str] = {}

    def fake_validate(sql: str, *, dialect: str, required_rls_columns: Collection[str]):
        captured["dialect"] = dialect
        return object()

    monkeypatch.setattr(validator_module, "validate_virtual_view_sql", fake_validate)
    bundle = DomainBundle.model_validate({
        "version": "1.0",
        "domain": "sales",
        "datasource": "prod_doris",
        "entities": [{
            "name": "orders",
            "physical_source": {"virtual_view": "SELECT id FROM orders"},
            "primary_key": "id",
            "dimensions": [{"name": "id", "column": "id", "type": "string"}],
        }],
    })

    result = StaticModelValidator().validate(bundle, dialect="doris")
    assert result.valid is True
    assert captured == {"dialect": "doris"}


def test_val_005_unsafe_virtual_view(tmp_path: Path) -> None:
    for bad_sql in (
        "DELETE FROM dwd.orders WHERE id = 1",
        "SELECT order_id FROM dwd.orders; DROP TABLE dwd.orders",
        "SELECT order_id, pg_sleep(5) FROM dwd.orders",
    ):
        yaml_text = (
            'version: "1.0"\n'
            "domain: sales\n"
            "datasource: prod_doris\n"
            "entities:\n"
            "  - name: orders\n"
            "    physical_source:\n"
            f'      virtual_view: "{bad_sql}"\n'
            "    primary_key: order_id\n"
            "    dimensions:\n"
            "      - name: order_id\n"
            "        column: order_id\n"
            "        type: string\n"
        )
        loaded = _write_and_load(tmp_path, yaml_text)
        result = StaticModelValidator().validate(loaded)
        _assert_error(result, "VAL-005", _line_of(yaml_text, "virtual_view:"))

    good_view_yaml = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    physical_source:\n"
        '      virtual_view: "WITH base AS (SELECT order_id FROM dwd.orders) SELECT order_id FROM base"\n'
        "    primary_key: order_id\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
    )
    good_res = StaticModelValidator().validate(_write_and_load(tmp_path, good_view_yaml, "good_view.yaml"))
    assert good_res.valid is True
    assert not [i for i in good_res.issues if i.rule_id == "VAL-005"]


def test_val_006_metric_ast_subquery_cycles_unresolved_and_1n_filter(tmp_path: Path) -> None:
    # 1. Subquery in metric expression + unresolved field + cyclic composite metrics
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    measures:\n"
        "      - name: amt\n"
        "        column: amt\n"
        "        type: decimal\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "  - name: order_items\n"
        "    primary_key: item_id\n"
        "    dimensions:\n"
        "      - name: item_id\n"
        "        column: item_id\n"
        "        type: string\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "      - name: sku\n"
        "        column: sku\n"
        "        type: string\n"
        "    relationships:\n"
        "      - name: to_order\n"
        "        target_entity: orders\n"
        "        cardinality: many_to_one\n"
        '        join_on: "order_items.order_id = orders.order_id"\n'
        "metrics:\n"
        "  - name: subq_metric\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "SUM((SELECT amt FROM orders))"\n'
        "  - name: bad_field_metric\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "SUM(nonexistent_col)"\n'
        "  - name: one_to_many_filter_metric\n"
        "    type: derived\n"
        "    entity: orders\n"
        '    base_expression: "SUM(amt)"\n'
        "    filters:\n"
        '      - "order_items.sku = \'A\'"\n'
        "  - name: comp_a\n"
        "    type: composite\n"
        '    expression: "comp_b + 1"\n'
        "  - name: comp_b\n"
        "    type: composite\n"
        '    expression: "comp_a * 2"\n'
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(loaded)
    _assert_error(result, "VAL-006", _line_of(yaml_text, "SUM((SELECT amt FROM orders))"))
    _assert_error(result, "VAL-006", _line_of(yaml_text, "SUM(nonexistent_col)"))
    _assert_error(result, "VAL-006", _line_of(yaml_text, "order_items.sku = 'A'"))
    _assert_error(result, "VAL-006", _line_of(yaml_text, "comp_b + 1"))


def test_val_007_atomic_missing_aggregate_and_composite_invalid_ops(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    measures:\n"
        "      - name: amt\n"
        "        column: amt\n"
        "        type: decimal\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "metrics:\n"
        "  - name: good_m\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "SUM(amt)"\n'
        "  - name: no_agg_atomic\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "amt * 1.1"\n'
        "  - name: bad_comp_op\n"
        "    type: composite\n"
        '    expression: "SUM(good_m)"\n'
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(loaded)
    _assert_error(result, "VAL-007", _line_of(yaml_text, 'expression: "amt * 1.1"'))
    _assert_error(result, "VAL-007", _line_of(yaml_text, 'expression: "SUM(good_m)"'))


def test_val_008_join_graph_integrity(tmp_path: Path) -> None:
    # OR in join_on, inequality in join_on, duplicate relationship, multiple is_default=true
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "    relationships:\n"
        "      - name: or_join\n"
        "        target_entity: customers\n"
        "        cardinality: many_to_one\n"
        '        join_on: "orders.cust_id = customers.cust_id OR orders.alt_id = customers.cust_id"\n'
        "      - name: ineq_join\n"
        "        target_entity: customers\n"
        "        cardinality: many_to_one\n"
        '        join_on: "orders.cust_id < customers.cust_id"\n'
        "      - name: dup_a\n"
        "        target_entity: customers\n"
        "        cardinality: many_to_one\n"
        '        join_on: "orders.cust_id = customers.cust_id"\n'
        "        is_default: true\n"
        "      - name: dup_b\n"
        "        target_entity: customers\n"
        "        cardinality: many_to_one\n"
        '        join_on: "orders.cust_id = customers.cust_id"\n'
        "        is_default: true\n"
        "  - name: customers\n"
        "    primary_key: cust_id\n"
        "    dimensions:\n"
        "      - name: cust_id\n"
        "        column: cust_id\n"
        "        type: string\n"
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(loaded)
    _assert_error(result, "VAL-008", _line_of(yaml_text, "OR orders.alt_id"))
    _assert_error(result, "VAL-008", _line_of(yaml_text, "orders.cust_id < customers.cust_id"))
    _assert_error(result, "VAL-008", _line_of(yaml_text, "name: dup_b"))


def test_val_009_safe_subgraph_cycle_and_self_join(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: org\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: employee\n"
        "    primary_key: emp_id\n"
        "    dimensions:\n"
        "      - name: emp_id\n"
        "        column: emp_id\n"
        "        type: string\n"
        "    relationships:\n"
        "      - name: manager\n"
        "        target_entity: employee\n"
        "        cardinality: many_to_one\n"
        '        join_on: "employee.manager_id = manager.emp_id"\n'
        "      - name: to_dept\n"
        "        target_entity: department\n"
        "        cardinality: many_to_one\n"
        '        join_on: "employee.dept_id = department.dept_id"\n'
        "  - name: department\n"
        "    primary_key: dept_id\n"
        "    dimensions:\n"
        "      - name: dept_id\n"
        "        column: dept_id\n"
        "        type: string\n"
        "    relationships:\n"
        "      - name: to_head\n"
        "        target_entity: employee\n"
        "        cardinality: one_to_one\n"
        '        join_on: "department.head_id = employee.emp_id"\n'
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(loaded)
    _assert_error(result, "VAL-009", _line_of(yaml_text, "name: manager"))
    val009_errors = [i for i in result.errors if i.rule_id == "VAL-009"]
    assert len(val009_errors) >= 2

    # Self-join with exclude_from_auto_path: true and cycle broken passes VAL-009
    fixed_yaml = yaml_text.replace(
        '        join_on: "employee.manager_id = manager.emp_id"\n',
        '        join_on: "employee.manager_id = manager.emp_id"\n        exclude_from_auto_path: true\n',
    ).replace(
        '        join_on: "department.head_id = employee.emp_id"\n',
        '        join_on: "department.head_id = employee.emp_id"\n        exclude_from_auto_path: true\n',
    )
    fixed_loaded = _write_and_load(tmp_path, fixed_yaml, "fixed.yaml")
    fixed_res = StaticModelValidator().validate(fixed_loaded)
    assert not [i for i in fixed_res.errors if i.rule_id == "VAL-009"]

    bounded_yaml = yaml_text.replace(
        '        join_on: "employee.manager_id = manager.emp_id"\n',
        '        join_on: "employee.manager_id = manager.emp_id"\n        max_depth: 3\n',
    ).replace(
        '        join_on: "department.head_id = employee.emp_id"\n',
        '        join_on: "department.head_id = employee.emp_id"\n        exclude_from_auto_path: true\n',
    )
    bounded_res = StaticModelValidator().validate(_write_and_load(tmp_path, bounded_yaml, "bounded.yaml"))
    assert not [i for i in bounded_res.errors if i.rule_id == "VAL-009"]


def test_val_010_partition_and_rls_config_validity(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    physical_source:\n"
        "      table: dwd.orders\n"
        "      partition:\n"
        "        column: dt\n"
        "        dimension: nonexistent_date_dim\n"
        "        require_filter: true\n"
        "        max_range_days: 0\n"
        "    primary_key: order_id\n"
        "    rls_policies:\n"
        "      - name: tenant_iso\n"
        "        column: missing_tenant_col\n"
        "        context_key: tenant_id\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "      - name: order_date\n"
        "        column: dt\n"
        "        type: date\n"
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    provider = FakeSchemaProvider({("prod_doris", "dwd.orders"): {"order_id", "dt"}})
    result = StaticModelValidator().validate(loaded, schema_provider=provider)
    _assert_error(result, "VAL-010", _line_of(yaml_text, "dimension: nonexistent_date_dim"))
    _assert_error(result, "VAL-010", _line_of(yaml_text, "max_range_days: 0"))
    _assert_error(result, "VAL-010", _line_of(yaml_text, "column: missing_tenant_col"))


def test_val_011_verified_queries_dry_run(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    measures:\n"
        "      - name: amt\n"
        "        column: amt\n"
        "        type: decimal\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "metrics:\n"
        "  - name: gmv\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "SUM(amt)"\n'
        "verified_queries:\n"
        "  - id: bad_metric_vq\n"
        '    question: "unknown metric"\n'
        "    dsl:\n"
        '      metrics: ["does_not_exist"]\n'
        "  - id: bad_dim_vq\n"
        '    question: "unknown dimension"\n'
        "    dsl:\n"
        '      metrics: ["gmv"]\n'
        '      dimensions: ["orders.unknown_dim"]\n'
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(loaded)
    _assert_error(result, "VAL-011", _line_of(yaml_text, 'metrics: ["does_not_exist"]') - 1)
    _assert_error(result, "VAL-011", _line_of(yaml_text, 'dimensions: ["orders.unknown_dim"]') - 2)


def test_val_012_cross_domain_imports_integrity(tmp_path: Path) -> None:
    yaml_text = (
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "imports:\n"
        "  - domain: missing_domain\n"
        "  - domain: core_crm\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "    relationships:\n"
        "      - name: to_missing_target\n"
        "        target_entity: core_crm.no_such_entity\n"
        "        cardinality: many_to_one\n"
        '        join_on: "orders.cust_id = no_such_entity.cust_id"\n'
    )
    loaded = _write_and_load(tmp_path, yaml_text)
    result = StaticModelValidator().validate(
        loaded,
        import_provider=FakeImportProvider({"core_crm": _make_crm_ir()}),
    )
    _assert_error(result, "VAL-012", _line_of(yaml_text, "- domain: missing_domain"))
    _assert_error(result, "VAL-012", _line_of(yaml_text, "target_entity: core_crm.no_such_entity"))


def test_exploratory_mandatory_filter_requires_known_entity_field() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "order_id",
                    "exploratory": {
                        "mandatory_filters": [
                            {"name": "bad", "field": "missing", "operator": "eq", "value": 0}
                        ]
                    },
                    "dimensions": [{"name": "is_test", "column": "is_test", "type": "integer"}],
                }
            ],
        }
    )

    result = StaticModelValidator().validate(bundle)
    assert any(issue.rule_id == "VAL-013" and "missing" in issue.message for issue in result.errors)



def test_exploratory_mandatory_filter_cannot_target_a_measure() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "id",
                    "exploratory": {
                        "mandatory_filters": [
                            {"name": "bad", "field": "amount", "operator": "eq", "value": 0}
                        ]
                    },
                    "measures": [{"name": "amount", "column": "amount", "type": "decimal"}],
                    "dimensions": [{"name": "id", "column": "id", "type": "integer"}],
                }
            ],
        }
    )

    result = StaticModelValidator().validate(bundle)
    assert any(
        issue.rule_id == "VAL-013" and "unknown semantic dimension 'amount'" in issue.message
        for issue in result.errors
    )


def test_exploratory_mandatory_filter_requires_value_compatible_with_field_type() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "order_id",
                    "exploratory": {
                        "mandatory_filters": [
                            {"name": "bad", "field": "is_test", "operator": "eq", "value": "yes"}
                        ]
                    },
                    "dimensions": [{"name": "is_test", "column": "is_test", "type": "integer"}],
                }
            ],
        }
    )

    result = StaticModelValidator().validate(bundle)
    assert any(issue.rule_id == "VAL-013" and "incompatible" in issue.message for issue in result.errors)


def test_exploratory_platform_caps_allow_the_exact_boundary() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "exploratory_queries": dict(validator_module.PLATFORM_EXPLORATORY_LIMITS),
        }
    )

    result = StaticModelValidator().validate(bundle)
    assert not [issue for issue in result.errors if issue.rule_id == "VAL-013"]


def test_exploratory_platform_caps_reject_values_above_the_boundary() -> None:
    caps = validator_module.PLATFORM_EXPLORATORY_LIMITS
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "exploratory_queries": {name: cap + 1 for name, cap in caps.items()},
        }
    )

    result = StaticModelValidator().validate(bundle)
    cap_errors = [issue for issue in result.errors if issue.rule_id == "VAL-013"]
    assert len(cap_errors) == len(caps)


def test_exploratory_mandatory_filters_accept_valid_temporal_values() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "order_id",
                    "exploratory": {
                        "mandatory_filters": [
                            {"name": "date", "field": "order_date", "operator": "eq", "value": "2026-02-28"},
                            {
                                "name": "datetime",
                                "field": "created_at",
                                "operator": "in",
                                "value": ["2026-02-28T09:00:00", "2026-02-28T10:00:00"],
                            },
                            {
                                "name": "timestamptz",
                                "field": "updated_at",
                                "operator": "between",
                                "value": ["2026-02-28T09:00:00Z", "2026-02-28T10:00:00+00:00"],
                            },
                        ]
                    },
                    "dimensions": [
                        {"name": "order_date", "column": "order_date", "type": "date"},
                        {"name": "created_at", "column": "created_at", "type": "datetime"},
                        {"name": "updated_at", "column": "updated_at", "type": "timestamptz"},
                    ],
                }
            ],
        }
    )

    result = StaticModelValidator().validate(bundle)
    assert not [issue for issue in result.errors if issue.rule_id == "VAL-013"]


def test_exploratory_mandatory_filters_reject_malformed_temporal_list_and_null_values() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "order_id",
                    "exploratory": {
                        "mandatory_filters": [
                            {"name": "bad-date", "field": "order_date", "operator": "eq", "value": "2026-02-30"},
                            {
                                "name": "bad-datetime-list",
                                "field": "created_at",
                                "operator": "in",
                                "value": ["2026-02-28T09:00:00", "not-a-datetime"],
                            },
                            {
                                "name": "date-only-datetime",
                                "field": "created_at",
                                "operator": "eq",
                                "value": "2026-02-28",
                            },
                            {
                                "name": "bad-timestamptz-range",
                                "field": "updated_at",
                                "operator": "between",
                                "value": ["2026-02-28T09:00:00Z", "2026-02-28T10:00:00"],
                            },
                            {"name": "not-a-list", "field": "order_date", "operator": "in", "value": "2026-02-28"},
                            {"name": "empty-list", "field": "order_date", "operator": "not_in", "value": []},
                            {"name": "bad-null", "field": "order_date", "operator": "is_null", "value": "unexpected"},
                        ]
                    },
                    "dimensions": [
                        {"name": "order_date", "column": "order_date", "type": "date"},
                        {"name": "created_at", "column": "created_at", "type": "datetime"},
                        {"name": "updated_at", "column": "updated_at", "type": "timestamptz"},
                    ],
                }
            ],
        }
    )

    result = StaticModelValidator().validate(bundle)
    assert len([issue for issue in result.errors if issue.rule_id == "VAL-013"]) == 7
