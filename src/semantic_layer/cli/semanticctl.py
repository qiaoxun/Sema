import json
from pathlib import Path
from typing import Annotated

import typer

from semantic_layer.domain.validator import (
    StaticModelValidator,
    ValidationIssue,
    ValidationResult,
)
from semantic_layer.domain.yaml_loader import (
    YAMLSyntaxValidationError,
    load_yaml_bundle,
)

app = typer.Typer(name="semanticctl", help="SemanticLayer GitOps & admin CLI")


def _format_issue_location(issue: ValidationIssue) -> str:
    if issue.file_path and issue.line is not None:
        return f"{issue.file_path}:{issue.line}"
    if issue.file_path:
        return issue.file_path
    if issue.line is not None:
        return f"line {issue.line}"
    return "<unknown>"


def _run_validation(path: Path) -> ValidationResult:
    try:
        loaded = load_yaml_bundle(path)
    except YAMLSyntaxValidationError as exc:
        issue = ValidationIssue(
            rule_id="VAL-001",
            severity="ERROR",
            message=exc.message,
            file_path=exc.file_path,
            line=exc.line,
        )
        return ValidationResult(valid=False, issues=[issue])
    return StaticModelValidator().validate(loaded)


@app.command()
def validate(
    path: Annotated[
        Path,
        typer.Argument(exists=True, help="Domain YAML file or directory"),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON output"),
    ] = False,
) -> None:
    """Run FR-203 static model validation."""
    result = _run_validation(path)

    if json_output:
        typer.echo(json.dumps(result.to_dict(), indent=2))
    else:
        for issue in result.issues:
            loc = _format_issue_location(issue)
            typer.echo(f"[{issue.severity}] {issue.rule_id} ({loc}): {issue.message}")
        if result.valid:
            typer.echo(
                f"Validation passed ({len(result.warnings)} warning(s))"
            )
        else:
            typer.echo(
                f"Validation failed ({len(result.errors)} error(s), {len(result.warnings)} warning(s))"
            )

    if not result.valid:
        raise typer.Exit(code=1)


@app.command()
def apply(
    domain: Annotated[str, typer.Argument(help="Target domain name")],
    path: Annotated[
        Path,
        typer.Argument(exists=True, help="Domain YAML file or directory"),
    ],
    server_url: Annotated[
        str,
        typer.Option(envvar="SL_SERVER_URL", help="SemanticLayer server URL"),
    ] = "http://localhost:8000",
) -> None:
    """Publish a domain YAML bundle via Admin API."""
    typer.echo(f"Applying {domain} from {path} to {server_url}")


@app.command()
def export(
    domain: Annotated[str, typer.Argument(help="Source domain name")],
    out: Annotated[
        Path,
        typer.Option(help="Output YAML file path"),
    ] = Path("./domain.yaml"),
    server_url: Annotated[
        str,
        typer.Option(envvar="SL_SERVER_URL", help="SemanticLayer server URL"),
    ] = "http://localhost:8000",
) -> None:
    """Export canonical YAML SSOT from server."""
    typer.echo(f"Exporting {domain} from {server_url} to {out}")


@app.command()
def crawl(
    datasource: Annotated[str, typer.Argument(help="Datasource identifier")],
    schema: Annotated[
        list[str],
        typer.Option("--schema", help="Target schema(s) to crawl"),
    ],
    server_url: Annotated[
        str,
        typer.Option(envvar="SL_SERVER_URL", help="SemanticLayer server URL"),
    ] = "http://localhost:8000",
) -> None:
    """Trigger FR-102 schema metadata crawl."""
    typer.echo(f"Crawling {datasource} schemas={schema} via {server_url}")
