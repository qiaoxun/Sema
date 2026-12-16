import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from semantic_layer.cli import semanticctl
from semantic_layer.cli.semanticctl import app

REPO_ROOT = Path(__file__).resolve().parents[2]


def _valid_domain_yaml() -> str:
    return (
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
    )


def test_semanticctl_help_lists_core_commands() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("validate", "apply", "export", "crawl"):
        assert cmd in result.stdout


def test_semanticctl_subcommands_run_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    domain_file = tmp_path / "domain.yaml"
    yaml_text = _valid_domain_yaml()
    domain_file.write_text(yaml_text, encoding="utf-8")
    export_file = tmp_path / "exported.yaml"
    captured: list[tuple[str, str, dict[str, Any] | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured.append((request.method, request.url.path, body))
        if request.url.path == "/api/v1/admin/models/sales/publish":
            return httpx.Response(
                200,
                json={
                    "domain": "sales",
                    "version_id": "ver-1",
                    "version_num": 1,
                    "checksum_sha256": "sha256-sales-1",
                    "assets_indexed": 2,
                    "warnings": [],
                },
            )
        if request.url.path == "/api/v1/admin/models/sales/export":
            return httpx.Response(
                200,
                json={
                    "domain": "sales",
                    "version_num": 1,
                    "checksum_sha256": "sha256-sales-1",
                    "files": {"domain.yaml": yaml_text},
                },
            )
        if request.url.path == "/api/v1/admin/datasources/pg_main/crawl":
            return httpx.Response(
                200,
                json={
                    "datasource_id": "pg_main",
                    "tables_crawled": 1,
                    "snapshots": [],
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        semanticctl,
        "http_client_factory",
        lambda base_url, headers: httpx.Client(
            base_url=base_url,
            headers=headers,
            transport=transport,
        ),
    )

    cases = [
        ["validate", str(domain_file)],
        ["apply", "sales", str(domain_file)],
        ["export", "sales", "--out", str(export_file)],
        ["crawl", "pg_main", "--schema", "public"],
    ]
    for args in cases:
        result = runner.invoke(app, args)
        assert result.exit_code == 0, f"{args} failed: {result.stdout}"

    assert export_file.read_text(encoding="utf-8") == yaml_text
    assert captured == [
        ("POST", "/api/v1/admin/models/sales/publish", {"files": {"domain.yaml": yaml_text}}),
        ("GET", "/api/v1/admin/models/sales/export", None),
        ("POST", "/api/v1/admin/datasources/pg_main/crawl", {"schemas": ["public"]}),
    ]


def test_semanticctl_validate_passes_on_valid_yaml(tmp_path: Path) -> None:
    runner = CliRunner()
    domain_file = tmp_path / "domain.yaml"
    domain_file.write_text(_valid_domain_yaml(), encoding="utf-8")

    result = runner.invoke(app, ["validate", str(domain_file)])
    assert result.exit_code == 0, result.stdout
    assert "passed" in result.stdout.lower()

    json_result = runner.invoke(app, ["validate", str(domain_file), "--json"])
    assert json_result.exit_code == 0, json_result.stdout
    payload = json.loads(json_result.stdout)
    assert payload["valid"] is True
    assert payload["issues"] == []


def test_semanticctl_validate_reports_line_numbered_errors_and_exits_nonzero(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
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
        "  - name: bad_atomic\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "amt * 1.1"\n'
    )
    bad_line = next(
        idx
        for idx, line in enumerate(yaml_text.splitlines(), start=1)
        if 'expression: "amt * 1.1"' in line
    )
    domain_file = tmp_path / "domain.yaml"
    domain_file.write_text(yaml_text, encoding="utf-8")

    result = runner.invoke(app, ["validate", str(domain_file)])
    assert result.exit_code == 1
    assert "[ERROR] VAL-007" in result.stdout
    assert f"{domain_file}:{bad_line}" in result.stdout

    json_result = runner.invoke(app, ["validate", str(domain_file), "--json"])
    assert json_result.exit_code == 1
    payload = json.loads(json_result.stdout)
    assert payload["valid"] is False
    assert any(
        issue["rule_id"] == "VAL-007"
        and issue["line"] == bad_line
        and issue["file_path"] == str(domain_file)
        for issue in payload["issues"]
    )


def test_semanticctl_validate_handles_yaml_syntax_error(tmp_path: Path) -> None:
    runner = CliRunner()
    broken_file = tmp_path / "broken.yaml"
    broken_file.write_text(
        'version: "1.0"\ndomain: sales\nentities:\n  - name: [unclosed\n',
        encoding="utf-8",
    )

    result = runner.invoke(app, ["validate", str(broken_file)])
    assert result.exit_code == 1
    assert f"{broken_file}:4" in result.stdout

    json_result = runner.invoke(app, ["validate", str(broken_file), "--json"])
    assert json_result.exit_code == 1
    payload = json.loads(json_result.stdout)
    assert payload["valid"] is False
    assert payload["issues"][0]["file_path"] == str(broken_file)
    assert payload["issues"][0]["line"] == 4


def test_dockerfile_exists_and_runs_non_root() -> None:
    dockerfile = REPO_ROOT / "docker" / "Dockerfile"
    assert dockerfile.exists()
    content = dockerfile.read_text(encoding="utf-8")
    assert "python:3.12-slim" in content
    assert "appuser" in content
    assert "USER appuser" in content
    assert "EXPOSE 8000" in content
    assert "uvicorn" in content
    assert "semantic_layer.main:app" in content
