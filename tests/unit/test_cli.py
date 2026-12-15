from pathlib import Path

from typer.testing import CliRunner

from semantic_layer.cli.semanticctl import app

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_semanticctl_help_lists_core_commands() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("validate", "apply", "export", "crawl"):
        assert cmd in result.stdout


def test_semanticctl_subcommands_run_cleanly(tmp_path: Path) -> None:
    runner = CliRunner()
    domain_file = tmp_path / "domain.yaml"
    domain_file.write_text("domain: sales\n", encoding="utf-8")
    export_file = tmp_path / "exported.yaml"

    cases = [
        ["validate", str(domain_file)],
        ["apply", "sales", str(domain_file)],
        ["export", "sales", "--out", str(export_file)],
        ["crawl", "pg_main", "--schema", "public"],
    ]
    for args in cases:
        result = runner.invoke(app, args)
        assert result.exit_code == 0, f"{args} failed: {result.stdout}"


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
