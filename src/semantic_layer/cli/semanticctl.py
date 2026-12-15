from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(name="semanticctl", help="SemanticLayer GitOps & admin CLI")


@app.command()
def validate(
    path: Annotated[
        Path,
        typer.Argument(exists=True, help="Domain YAML file or directory"),
    ],
) -> None:
    """Run FR-203 static model validation."""
    typer.echo(f"Validating {path} (validator wired in Spec 02)")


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
