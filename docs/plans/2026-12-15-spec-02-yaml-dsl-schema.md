# Spec 02 Declarative YAML SSOT, Query DSL & Static Validator Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use executing-plans to implement this plan task-by-task.

**Goal:** Implement Spec 02 ([02-yaml-dsl-schema.md](../spec/02-yaml-dsl-schema.md))—line-aware multi-file YAML loader/exporter, Pydantic models for all 6 YAML asset classes, `SemanticQueryDSL` & `DSLValidator` (`FR-301`), `DomainIR` + directed weighted multigraph builder, `VAL-001`–`VAL-012` static validator (`FR-203`), and `semanticctl validate` wiring.

**Architecture:** YAML bundles load through a line-tracking `SafeLoader` into strict Pydantic v2 domain models (`extra="forbid"`), compile into a JSON-serializable `DomainIR` multigraph (compatible with Spec 01's `DomainIRCache`), and validate via SQLGlot AST inspection before publish. Runtime queries validate against `SemanticQueryDSL` + `DSLValidator`, performing fuzzy matching, enum alias normalization, `HAVING` metric-filter routing, and `:granularity` validation.

**Tech Stack:** Python 3.12 · Pydantic v2 · PyYAML · SQLGlot · Typer · pytest

---

### Task 1: Line-Aware YAML Loader, Multi-File Bundle Merger & Canonical Exporter

**Files:**
- Modify: `pyproject.toml:10-28` (declare `pyyaml>=6.0` explicitly)
- Create: `src/semantic_layer/domain/yaml_loader.py`
- Create: `tests/unit/test_yaml_loader.py`

**Step 1: Write failing tests (`tests/unit/test_yaml_loader.py`)**

```python
from pathlib import Path

import pytest

from semantic_layer.domain.yaml_loader import (
    YAMLSyntaxValidationError,
    dump_canonical_yaml,
    load_yaml_bundle,
)


def test_load_single_yaml_tracks_line_numbers(tmp_path: Path) -> None:
    p = tmp_path / "domain.yaml"
    p.write_text(
        'version: "1.0"\n'
        "domain: sales\n"
        "datasource: prod_doris\n"
        "entities:\n"
        "  - name: sales_order\n"
        "    primary_key: order_id\n",
        encoding="utf-8",
    )
    bundle = load_yaml_bundle(p)
    assert bundle.data["domain"] == "sales"
    loc = bundle.line_index.locate(("entities", 0, "name"))
    assert loc.file_path == str(p)
    assert loc.line == 5


def test_load_directory_merges_domain_parts_deterministically(tmp_path: Path) -> None:
    (tmp_path / "domain.yaml").write_text(
        'version: "1.0"\ndomain: sales\ndatasource: prod_doris\n', encoding="utf-8"
    )
    (tmp_path / "entities").mkdir()
    (tmp_path / "entities" / "orders.yaml").write_text(
        "entities:\n  - name: sales_order\n    primary_key: order_id\n", encoding="utf-8"
    )
    (tmp_path / "metrics").mkdir()
    (tmp_path / "metrics" / "gmv.yaml").write_text(
        "metrics:\n  - name: gross_gmv\n    type: atomic\n    entity: sales_order\n    expression: SUM(total_amount)\n",
        encoding="utf-8",
    )

    bundle = load_yaml_bundle(tmp_path)
    assert len(bundle.data["entities"]) == 1
    assert len(bundle.data["metrics"]) == 1
    assert bundle.raw_files["domain.yaml"].startswith('version: "1.0"')
    assert bundle.line_index.locate(("metrics", 0, "name")).line == 2


def test_invalid_yaml_raises_line_numbered_error(tmp_path: Path) -> None:
    p = tmp_path / "broken.yaml"
    p.write_text("domain: sales\nentities:\n  - name: [unclosed\n", encoding="utf-8")
    with pytest.raises(YAMLSyntaxValidationError) as exc:
        load_yaml_bundle(p)
    assert exc.value.line == 3
    assert str(p) in exc.value.file_path


def test_canonical_yaml_round_trip() -> None:
    payload = {"version": "1.0", "domain": "sales", "datasource": "prod_doris"}
    text = dump_canonical_yaml(payload)
    assert "domain: sales" in text
    assert "version: '1.0'" in text or 'version: "1.0"' in text
```

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_yaml_loader.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.domain.yaml_loader'`

**Step 3: Implement `src/semantic_layer/domain/yaml_loader.py` and update `pyproject.toml`**

- Add `"pyyaml>=6.0",` to `dependencies` in `pyproject.toml`.
- Implement `SourceLocation(file_path, line)`, `LineIndex` (mapping tuple key paths like `("entities", 0, "name")` to `SourceLocation`), `YAMLSyntaxValidationError(file_path, line, message)`, `LoadedYAMLBundle(data, raw_files, line_index)`, `load_yaml_bundle(path: Path) -> LoadedYAMLBundle`, and `dump_canonical_yaml(data: dict[str, Any]) -> str` (using `yaml.safe_dump(..., sort_keys=False, allow_unicode=True)`).
- Use a custom `yaml.SafeLoader` subclass (`_LineLoader`) recording `node.start_mark.line + 1` per mapping key and sequence item, then rebasing tuple paths when merging `entities/*.yaml`, `metrics/*.yaml`, `glossary.yaml`, and `verified_queries.yaml`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_yaml_loader.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS (4 passed)

```bash
git add pyproject.toml src/semantic_layer/domain/yaml_loader.py tests/unit/test_yaml_loader.py
git commit -m "feat: add line-aware multi-file YAML loader and canonical exporter"
```

---

### Task 2: Declarative YAML SSOT Pydantic Models (`yaml_schema.py`)

**Files:**
- Create: `src/semantic_layer/domain/yaml_schema.py`
- Create: `tests/unit/test_yaml_schema.py`

**Step 1: Write failing tests (`tests/unit/test_yaml_schema.py`)**

```python
import pytest
from pydantic import ValidationError

from semantic_layer.domain.yaml_schema import DomainBundle


def test_valid_domain_bundle_parses_all_six_asset_classes() -> None:
    raw = {
        "version": "1.0",
        "domain": "sales_analytics",
        "display_name": "销售分析域",
        "datasource": "prod_doris",
        "timezone": "Asia/Shanghai",
        "imports": [{"domain": "core_crm", "alias": "crm"}],
        "entities": [
            {
                "name": "sales_order",
                "display_name": "销售订单",
                "description": "订单主表",
                "physical_source": {
                    "table": "dwd.fact_sales_order",
                    "partition": {
                        "column": "dt",
                        "dimension": "order_date",
                        "physical_format": "date",
                        "require_filter": True,
                        "max_range_days": 366,
                        "derived_from": {
                            "dimension": "created_at",
                            "buffer_days_before": 1,
                            "buffer_days_after": 1,
                        },
                    },
                },
                "primary_key": "order_id",
                "default_time_dimension": "order_date",
                "rls_policies": [
                    {
                        "name": "tenant_iso",
                        "column": "tenant_id",
                        "context_key": "tenant_id",
                        "operator": "eq",
                        "bypass_roles": ["super_admin"],
                    }
                ],
                "measures": [{"name": "total_amount", "column": "total_amount", "type": "decimal"}],
                "dimensions": [
                    {"name": "order_date", "column": "dt", "type": "date"},
                    {"name": "created_at", "column": "created_at", "type": "datetime"},
                    {"name": "is_test", "column": "is_test", "type": "integer", "hidden": True},
                    {
                        "name": "region",
                        "column": "region_code",
                        "type": "string",
                        "enum_mapping": {"EAST_CHINA": ["华东", "华东区"]},
                    },
                ],
                "relationships": [
                    {
                        "name": "to_customer",
                        "target_entity": "core_crm.customer",
                        "cardinality": "many_to_one",
                        "join_on": "sales_order.customer_id = customer.customer_id",
                        "is_default": True,
                    }
                ],
            }
        ],
        "metrics": [
            {
                "name": "gross_gmv",
                "type": "atomic",
                "entity": "sales_order",
                "expression": "SUM(total_amount)",
            },
            {
                "name": "valid_gmv",
                "type": "derived",
                "entity": "sales_order",
                "base_expression": "SUM(sales_order.total_amount)",
                "filters": ["sales_order.is_test = 0"],
            },
            {
                "name": "aov",
                "type": "composite",
                "expression": "valid_gmv / gross_gmv",
                "non_additive": True,
            },
        ],
        "glossary": [
            {
                "term": "GMV",
                "synonyms": ["成交额"],
                "mapped_metrics": ["valid_gmv"],
                "definition": "有效成交额",
            }
        ],
        "verified_queries": [
            {
                "id": "vq_1",
                "question": "华东区有效成交额",
                "dsl": {"metrics": ["valid_gmv"], "dimensions": ["sales_order.region"]},
            }
        ],
    }
    bundle = DomainBundle.model_validate(raw)
    assert bundle.domain == "sales_analytics"
    assert bundle.entities[0].dimensions[2].hidden is True


def test_physical_source_forbids_both_table_and_virtual_view() -> None:
    with pytest.raises(ValidationError):
        DomainBundle.model_validate(
            {
                "version": "1.0",
                "domain": "d",
                "datasource": "ds",
                "entities": [
                    {
                        "name": "e",
                        "primary_key": "id",
                        "physical_source": {
                            "table": "t",
                            "virtual_view": "SELECT 1",
                        },
                    }
                ],
            }
        )


def test_derived_metric_requires_base_metric_or_entity_base_expression() -> None:
    with pytest.raises(ValidationError):
        DomainBundle.model_validate(
            {
                "version": "1.0",
                "domain": "d",
                "datasource": "ds",
                "metrics": [{"name": "m", "type": "derived", "filters": ["x = 1"]}],
            }
        )
```

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_yaml_schema.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.domain.yaml_schema'`

**Step 3: Implement `src/semantic_layer/domain/yaml_schema.py`**

Implement strict Pydantic v2 models (`ConfigDict(extra="forbid")`) for `DataSourceYAMLConfig`, `DomainImport`, `PartitionDerivedFrom`, `PartitionConfig`, `PhysicalSource` (with `@model_validator` checking `bool(table) ^ bool(virtual_view)`), `RLSPolicy`, `MeasureDef`, `DimensionDef`, `RelationshipDef`, `EntityDef`, `MetricDef` (supporting `atomic`, `derived` Form A & Form B, `composite`), `GlossaryEntry`, `VerifiedQueryDef`, and `DomainBundle`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_yaml_schema.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS (3 passed)

```bash
git add src/semantic_layer/domain/yaml_schema.py tests/unit/test_yaml_schema.py
git commit -m "feat: add Pydantic schemas for declarative YAML SSOT"
```

---

### Task 3: `SemanticQueryDSL`, `SelfHealingError` & `DSLValidator` (`FR-301`)

**Files:**
- Create: `src/semantic_layer/domain/dsl_schema.py`
- Create: `src/semantic_layer/domain/dsl_validator.py`
- Create: `tests/unit/test_dsl_schema.py`

**Step 1: Write failing tests (`tests/unit/test_dsl_schema.py`)**

Test:
- `SemanticQueryDSL` rejects unknown keys (`extra="forbid"`), defaults `time_dimension.granularity == "none"`, validates `limit` bounds `1..5000`.
- `DSLValidator` normalizes enum aliases (`"华东区"` → `"EAST_CHINA"`), raises `AMBIGUOUS_ENUM_ALIAS` when an alias maps to multiple codes.
- `DSLValidator` returns `UNKNOWN_METRIC` / `UNKNOWN_DIMENSION` with up to 3 fuzzy `suggested_matches`.
- `DSLValidator` routes metric-referencing filters (`field: "valid_gmv"`) to `having_filters` and rejects `scope_entity` or `like` on metric filters.
- `DSLValidator` validates `<dim>:<granularity>` suffixes in `dimensions` (rejects non-date dimensions with `:month`) and validates `order_by` fields (rejects `time_dimension.name` in `order_by` when `granularity == "none"`).

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_dsl_schema.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `dsl_schema.py` and `dsl_validator.py`**

- `dsl_schema.py`: `TimeDimensionDSL`, `FilterConditionDSL`, `OrderByDSL`, `SemanticQueryDSL`, `SelfHealingError` (`error_code`, `http_status`, `retryable_by_agent`, `message`, `details`, `suggested_fix`), and `DSLValidationError(Exception)` carrying a `SelfHealingError`.
- `dsl_validator.py`: `ValidatedDSL(raw, resolved_metrics, resolved_dimensions, where_filters, having_filters, time_spec)` + `DSLValidator.validate(dsl: SemanticQueryDSL, domain_ir: DomainIR) -> ValidatedDSL` using `difflib.get_close_matches` + substring scoring for fuzzy matches.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_dsl_schema.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/domain/dsl_schema.py src/semantic_layer/domain/dsl_validator.py tests/unit/test_dsl_schema.py
git commit -m "feat: add SemanticQueryDSL schema, SelfHealingError, and DSLValidator"
```

---

### Task 4: Compiled `DomainIR` & Directed Weighted Multigraph Builder

**Files:**
- Create: `src/semantic_layer/domain/ir.py`
- Create: `tests/unit/test_ir.py`

**Step 1: Write failing tests (`tests/unit/test_ir.py`)**

Test:
- Building `DomainIR` from `DomainBundle` (plus optional imported `DomainIR` map) generates asymmetric directed edges: forward `many_to_one` (`weight = 2.0 - 0.1` when `is_default=True`) and reverse `one_to_many` (`weight = 100.0`).
- Cross-domain `imports` (`core_crm.customer` and alias `crm.customer`) resolve cleanly into `EntityIR` lookup.
- `DomainIR.to_dict()` / `DomainIR.from_dict()` round-trips losslessly (compatible with Spec 01 `DomainSnapshot.compiled_ir`).

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_ir.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/domain/ir.py`**

Include `CARDINALITY_WEIGHTS = {"one_to_one": 1.0, "many_to_one": 2.0, "one_to_many": 100.0, "many_to_many": float("inf")}` and `REVERSE_CARDINALITY = {"one_to_one": "one_to_one", "many_to_one": "one_to_many", "one_to_many": "many_to_one", "many_to_many": "many_to_many"}`, `EdgeIR`, `EntityIR`, `MetricIR`, `DomainIR`, and `build_domain_ir(bundle: DomainBundle, imported_irs: dict[str, DomainIR] | None = None) -> DomainIR`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_ir.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/domain/ir.py tests/unit/test_ir.py
git commit -m "feat: add DomainIR and directed weighted multigraph builder"
```

---

### Task 5: Static Model Validator `VAL-001` through `VAL-012` (`FR-203`)

**Files:**
- Create: `src/semantic_layer/domain/validator.py`
- Create: `tests/unit/test_validator.py`

**Step 1: Write failing tests (`tests/unit/test_validator.py`)**

Write focused tests verifying clean publish on a valid domain bundle AND failure detection with exact `rule_id`, `severity="ERROR"`, and YAML `line` on each rule:
- `VAL-001` duplicate entity/metric/dimension/role names
- `VAL-002` missing `primary_key` in entity fields/crawled columns
- `VAL-003` cross-domain datasource mismatch
- `VAL-004` missing physical column against mock `SchemaSnapshotProvider` (`ERROR` when snapshot exists; `WARN` when uncrawled)
- `VAL-005` unsafe `virtual_view` (`DELETE`, multi-statement, or `pg_sleep`)
- `VAL-006` metric AST subquery, cyclic composite metrics (`a -> b -> a`), or `1:N` traversal in derived filter
- `VAL-007` atomic metric missing aggregate function
- `VAL-008` `join_on` with `OR`, duplicate unnamed edges, or multiple `is_default: true`
- `VAL-009` safe-subgraph (`1:1`/`N:1`) cycle without `exclude_from_auto_path` / `max_depth`
- `VAL-010` invalid `partition` (`max_range_days <= 0` or missing column) or `rls_policies`
- `VAL-011` `verified_queries[].dsl` referencing unknown metric
- `VAL-012` missing/unpublished/mismatched `imports` domain

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_validator.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/domain/validator.py`**

Implement `ValidationIssue`, `ValidationResult`, `SchemaSnapshotProvider` / `ImportedDomainProvider` protocols, and `StaticModelValidator.validate(loaded: LoadedYAMLBundle, ...) -> ValidationResult` checking all 12 rules (`VAL-001`–`VAL-012`) using SQLGlot AST walking and DFS cycle detection, attaching exact `(file_path, line)` from `loaded.line_index`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_validator.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/domain/validator.py tests/unit/test_validator.py
git commit -m "feat: implement FR-203 static model validator (VAL-001 to VAL-012)"
```

---

### Task 6: Wire Static Validator into `semanticctl validate`

**Files:**
- Modify: `src/semantic_layer/cli/semanticctl.py:9-18`
- Modify: `tests/unit/test_cli.py`

**Step 1: Write failing tests in `tests/unit/test_cli.py`**

Add `test_semanticctl_validate_passes_on_valid_yaml` (exit code 0) and `test_semanticctl_validate_reports_line_numbered_errors_and_exits_nonzero` (writes a domain YAML with `VAL-007`/`VAL-008` violation, asserts exit code 1, rule ID, and line number in stdout; also test `--json` output).

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_cli.py -v`
Expected: FAIL (exit code 0 instead of 1 on invalid YAML)

**Step 3: Update `src/semantic_layer/cli/semanticctl.py`**

Wire `validate(path: Path, json_output: bool = typer.Option(False, "--json"))` to call `load_yaml_bundle(path)` and `StaticModelValidator().validate(...)`, printing either JSON or human-readable `[SEVERITY] RULE_ID (file:line): message` and raising `typer.Exit(code=1)` when `not result.valid`.

**Step 4: Run full unit test suite & lint, then commit**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`
Expected: All unit tests PASS, ruff PASS

```bash
git add src/semantic_layer/cli/semanticctl.py tests/unit/test_cli.py
git commit -m "feat: wire StaticModelValidator into semanticctl validate"
```
