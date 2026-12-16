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
    assert isinstance(bundle.data, dict)
    assert type(bundle.data) is dict
    assert type(bundle.data["entities"]) is list
    assert type(bundle.data["entities"][0]) is dict

    root_loc = bundle.line_index.locate(())
    assert root_loc.file_path == str(p)
    assert root_loc.line == 1

    entities_loc = bundle.line_index.locate(("entities",))
    assert entities_loc.file_path == str(p)
    assert entities_loc.line == 4

    item_loc = bundle.line_index.locate(("entities", 0))
    assert item_loc.file_path == str(p)
    assert item_loc.line == 5

    name_loc = bundle.line_index.locate(("entities", 0, "name"))
    assert name_loc.file_path == str(p)
    assert name_loc.line == 5

    pk_loc = bundle.line_index.locate(("entities", 0, "primary_key"))
    assert pk_loc.file_path == str(p)
    assert pk_loc.line == 6


def test_load_directory_merges_domain_parts_deterministically(tmp_path: Path) -> None:
    (tmp_path / "domain.yaml").write_text(
        'version: "1.0"\ndomain: sales\ndatasource: prod_doris\n', encoding="utf-8"
    )
    (tmp_path / "entities").mkdir()
    (tmp_path / "entities" / "b_orders.yaml").write_text(
        "entities:\n  - name: sales_order\n    primary_key: order_id\n", encoding="utf-8"
    )
    (tmp_path / "entities" / "a_customer.yaml").write_text(
        "entities:\n  - name: customer\n    primary_key: customer_id\n", encoding="utf-8"
    )
    (tmp_path / "metrics").mkdir()
    (tmp_path / "metrics" / "gmv.yaml").write_text(
        "metrics:\n"
        "  - name: gross_gmv\n"
        "    type: atomic\n"
        "    entity: sales_order\n"
        "    expression: SUM(total_amount)\n",
        encoding="utf-8",
    )
    (tmp_path / "glossary.yaml").write_text(
        "glossary:\n  - term: GMV\n    mapped_metrics: [gross_gmv]\n",
        encoding="utf-8",
    )
    (tmp_path / "verified_queries.yaml").write_text(
        "verified_queries:\n"
        "  - id: vq_1\n"
        "    question: Total GMV\n"
        "    dsl:\n"
        "      metrics: [gross_gmv]\n",
        encoding="utf-8",
    )

    bundle = load_yaml_bundle(tmp_path)
    assert [e["name"] for e in bundle.data["entities"]] == ["customer", "sales_order"]
    assert len(bundle.data["metrics"]) == 1
    assert len(bundle.data["glossary"]) == 1
    assert len(bundle.data["verified_queries"]) == 1
    assert bundle.raw_files["domain.yaml"].startswith('version: "1.0"')
    assert "entities/a_customer.yaml" in bundle.raw_files
    assert "entities/b_orders.yaml" in bundle.raw_files
    assert "metrics/gmv.yaml" in bundle.raw_files
    assert "glossary.yaml" in bundle.raw_files
    assert "verified_queries.yaml" in bundle.raw_files

    assert bundle.line_index.locate(("entities", 0, "name")).file_path == str(
        tmp_path / "entities" / "a_customer.yaml"
    )
    assert bundle.line_index.locate(("entities", 0, "name")).line == 2
    assert bundle.line_index.locate(("entities", 1, "name")).file_path == str(
        tmp_path / "entities" / "b_orders.yaml"
    )
    assert bundle.line_index.locate(("entities", 1, "name")).line == 2
    assert bundle.line_index.locate(("metrics", 0, "name")).file_path == str(
        tmp_path / "metrics" / "gmv.yaml"
    )
    assert bundle.line_index.locate(("metrics", 0, "name")).line == 2
    assert bundle.line_index.locate(("glossary", 0, "term")).file_path == str(
        tmp_path / "glossary.yaml"
    )
    assert bundle.line_index.locate(("glossary", 0, "term")).line == 2
    assert bundle.line_index.locate(("verified_queries", 0, "id")).file_path == str(
        tmp_path / "verified_queries.yaml"
    )
    assert bundle.line_index.locate(("verified_queries", 0, "id")).line == 2


def test_invalid_yaml_raises_line_numbered_error(tmp_path: Path) -> None:
    p = tmp_path / "broken.yaml"
    p.write_text("domain: sales\nentities:\n  - name: [unclosed\n", encoding="utf-8")
    with pytest.raises(YAMLSyntaxValidationError) as exc:
        load_yaml_bundle(p)
    assert exc.value.line == 3
    assert str(p) in exc.value.file_path
    assert exc.value.message


def test_canonical_yaml_round_trip(tmp_path: Path) -> None:
    payload = {
        "version": "1.0",
        "domain": "sales",
        "display_name": "销售域",
        "datasource": "prod_doris",
    }
    text = dump_canonical_yaml(payload)
    assert "domain: sales" in text
    assert "display_name: 销售域" in text
    assert "version: '1.0'" in text or 'version: "1.0"' in text
    assert text.index("version:") < text.index("domain:") < text.index("display_name:")

    round_trip_file = tmp_path / "round_trip.yaml"
    round_trip_file.write_text(text, encoding="utf-8")
    reloaded = load_yaml_bundle(round_trip_file)
    assert reloaded.data == payload
