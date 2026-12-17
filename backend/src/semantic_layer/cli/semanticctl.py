from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

import httpx
import jwt
import typer

from semantic_layer.auth.crypto import CredentialCipher
from semantic_layer.config import Settings
from semantic_layer.domain.validator import (
    StaticModelValidator,
    ValidationIssue,
    ValidationResult,
)
from semantic_layer.domain.yaml_loader import (
    YAMLSyntaxValidationError,
    load_yaml_bundle,
)
from semantic_layer.storage.datasources import PostgresDatasourceStore
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.migrations import MigrationRunner

HttpClientFactory = Callable[[str, dict[str, str]], httpx.Client]


def _default_http_client_factory(base_url: str, headers: dict[str, str]) -> httpx.Client:
    return httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=30.0)


http_client_factory: HttpClientFactory = _default_http_client_factory

app = typer.Typer(name="semanticctl", help="SemanticLayer GitOps & admin CLI")
db_app = typer.Typer(help="Metadata database migration and audit partition maintenance")
app.add_typer(db_app, name="db")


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


def _resolve_dsn(dsn: str | None) -> str:
    if dsn and dsn.strip():
        return dsn.strip()
    return Settings().meta_db_dsn.get_secret_value()


def _build_auth_headers(token: str | None) -> dict[str, str]:
    if token and token.strip():
        return {"Authorization": f"Bearer {token.strip()}"}
    return {}


def _request_json(
    server_url: str,
    token: str | None,
    method: str,
    path: str,
    **kwargs: Any,
) -> Any:
    headers = _build_auth_headers(token)
    try:
        with http_client_factory(server_url.rstrip("/"), headers) as client:
            response = client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        typer.echo(f"Request failed ({method} {path}): {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if not response.is_success:
        try:
            body_text = json.dumps(response.json(), indent=2)
        except ValueError:
            body_text = response.text
        typer.echo(
            f"Admin API error {response.status_code} ({method} {path}): {body_text}",
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        return response.json()
    except ValueError as exc:
        typer.echo(f"Invalid JSON response from {method} {path}", err=True)
        raise typer.Exit(code=1) from exc


def _safe_relative_export_path(raw_path: str) -> Path:
    cleaned = raw_path.strip().replace("\\", "/").lstrip("/")
    posix = PurePosixPath(cleaned)
    if not cleaned or posix.is_absolute() or ".." in posix.parts:
        raise ValueError(f"Unsafe exported file path: {raw_path!r}")
    return Path(*posix.parts)


def _write_exported_bundle(out: Path, files: dict[str, str]) -> None:
    if len(files) == 1 and out.suffix.lower() in {".yaml", ".yml"} and not out.is_dir():
        out.parent.mkdir(parents=True, exist_ok=True)
        only_content = next(iter(files.values()))
        out.write_text(only_content, encoding="utf-8")
        return

    base_dir = out.parent if out.suffix.lower() in {".yaml", ".yml"} and not out.is_dir() else out
    for rel_name, content in files.items():
        rel_path = _safe_relative_export_path(rel_name)
        target = base_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _split_cli_items(values: Sequence[str] | None) -> list[str]:
    if not values:
        return []
    parsed: list[str] = []
    for raw in values:
        for part in raw.split(","):
            cleaned = part.strip()
            if cleaned:
                parsed.append(cleaned)
    return parsed


@app.command("dev-token")
def dev_token(
    tenant_id: Annotated[
        str,
        typer.Option("--tenant-id", help="Tenant ID claim"),
    ] = "default",
    user_id: Annotated[
        str,
        typer.Option("--user-id", help="User ID (sub) claim"),
    ] = "dev-admin",
    roles: Annotated[
        list[str] | None,
        typer.Option("--roles", help="Caller role(s), repeatable or comma-separated"),
    ] = None,
    org_scopes: Annotated[
        list[str] | None,
        typer.Option("--org-scopes", help="Org scope(s), repeatable or comma-separated"),
    ] = None,
    ttl_sec: Annotated[
        int,
        typer.Option("--ttl-sec", min=1, help="Token lifetime in seconds"),
    ] = 3600,
    secret: Annotated[
        str | None,
        typer.Option(
            "--secret",
            envvar="SL_JWT_SECRET",
            help="HS256 signing secret (or SL_JWT_SECRET)",
        ),
    ] = None,
) -> None:
    """Mint a signed HS256 development JWT compatible with verify_jwt_token."""
    clean_tenant = tenant_id.strip()
    clean_user = user_id.strip()
    if not clean_tenant or not clean_user:
        typer.echo("--tenant-id and --user-id must not be empty.", err=True)
        raise typer.Exit(code=1)

    resolved_secret = secret if secret is not None else os.environ.get("SL_JWT_SECRET")
    if not resolved_secret or not resolved_secret.strip():
        typer.echo("Missing JWT secret: pass --secret or set SL_JWT_SECRET.", err=True)
        raise typer.Exit(code=1)
    if len(resolved_secret.encode("utf-8")) < 32:
        typer.echo(
            "JWT secret must contain at least 32 UTF-8 bytes for HS256.",
            err=True,
        )
        raise typer.Exit(code=1)

    now = int(time.time())
    parsed_roles = ["admin"] if roles is None else _split_cli_items(roles)
    parsed_scopes = _split_cli_items(org_scopes)
    claims = {
        "tenant_id": clean_tenant,
        "sub": clean_user,
        "roles": parsed_roles,
        "org_scopes": parsed_scopes,
        "iat": now,
        "exp": now + ttl_sec,
    }
    token = jwt.encode(claims, resolved_secret, algorithm="HS256")
    typer.echo(token)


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
            typer.echo(f"Validation passed ({len(result.warnings)} warning(s))")
        else:
            typer.echo(
                f"Validation failed ({len(result.errors)} error(s), {len(result.warnings)} warning(s))"
            )

    if not result.valid:
        raise typer.Exit(code=1)


@db_app.command("migrate")
def db_migrate(
    dsn: Annotated[
        str | None,
        typer.Option("--dsn", envvar="SL_META_DB_DSN", help="Metadata PostgreSQL DSN"),
    ] = None,
) -> None:
    """Apply pending ordered SQL migrations to the metadata PostgreSQL database."""
    resolved_dsn = _resolve_dsn(dsn)

    async def _run() -> list[str]:
        meta_db = MetadataDB(dsn=resolved_dsn)
        await meta_db.open()
        try:
            runner = MigrationRunner(meta_db)
            applied_versions = await runner.apply_pending()
            ensure_partitions = getattr(runner, "ensure_monthly_partitions", None)
            if callable(ensure_partitions):
                await ensure_partitions()
            return applied_versions
        finally:
            await meta_db.close()

    applied = asyncio.run(_run())
    if applied:
        typer.echo(f"Applied migrations: {', '.join(applied)}")
    else:
        typer.echo("No pending migrations.")


@db_app.command("maintain")
def db_maintain(
    retention_days: Annotated[
        int,
        typer.Option(
            "--retention-days",
            envvar="SL_AUDIT_RETENTION_DAYS",
            min=1,
            help="Retention window in days for monthly audit log partitions",
        ),
    ] = 30,
    months_ahead: Annotated[
        int,
        typer.Option(
            "--months-ahead",
            min=0,
            help="Number of future monthly partitions to pre-create",
        ),
    ] = 2,
    dsn: Annotated[
        str | None,
        typer.Option("--dsn", envvar="SL_META_DB_DSN", help="Metadata PostgreSQL DSN"),
    ] = None,
) -> None:
    """Pre-create monthly query_audit_logs partitions and drop expired ones."""
    resolved_dsn = _resolve_dsn(dsn)

    async def _run() -> tuple[list[str], list[str]]:
        meta_db = MetadataDB(dsn=resolved_dsn)
        await meta_db.open()
        try:
            runner = MigrationRunner(meta_db)
            ensured = await runner.ensure_monthly_partitions(months_ahead=months_ahead)
            dropped = await runner.drop_expired_partitions(retention_days=retention_days)
            return ensured, dropped
        finally:
            await meta_db.close()

    ensured, dropped = asyncio.run(_run())
    typer.echo(
        json.dumps(
            {
                "ensured_partitions": ensured,
                "dropped_partitions": dropped,
                "retention_days": retention_days,
            },
            indent=2,
        )
    )


@app.command("rotate-keys")
def rotate_keys(
    dsn: Annotated[
        str | None,
        typer.Option("--dsn", envvar="SL_META_DB_DSN", help="Metadata PostgreSQL DSN"),
    ] = None,
) -> None:
    """Re-encrypt stored datasource credentials to the active master_key_id."""
    settings = Settings()
    resolved_dsn = dsn.strip() if dsn and dsn.strip() else settings.meta_db_dsn.get_secret_value()
    cipher = CredentialCipher.from_settings(settings)

    async def _run() -> int:
        meta_db = MetadataDB(dsn=resolved_dsn)
        await meta_db.open()
        try:
            store = PostgresDatasourceStore(meta_db, cipher)
            return await store.rotate_keys()
        finally:
            await meta_db.close()

    rotated = asyncio.run(_run())
    typer.echo(f"Rotated credentials for {rotated} datasource(s).")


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
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SL_ADMIN_TOKEN", help="Admin Bearer token"),
    ] = None,
) -> None:
    """Publish a domain YAML bundle via Admin API."""
    try:
        loaded = load_yaml_bundle(path)
    except (YAMLSyntaxValidationError, FileNotFoundError) as exc:
        typer.echo(f"Failed to load YAML bundle: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    payload = _request_json(
        server_url,
        token,
        "POST",
        f"/api/v1/admin/models/{domain}/publish",
        json={"files": loaded.raw_files},
    )
    typer.echo(json.dumps(payload, indent=2))


@app.command()
def export(
    domain: Annotated[str, typer.Argument(help="Source domain name")],
    out: Annotated[
        Path,
        typer.Option(help="Output YAML file or directory path"),
    ] = Path("./domain.yaml"),
    server_url: Annotated[
        str,
        typer.Option(envvar="SL_SERVER_URL", help="SemanticLayer server URL"),
    ] = "http://localhost:8000",
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SL_ADMIN_TOKEN", help="Admin Bearer token"),
    ] = None,
) -> None:
    """Export canonical YAML SSOT from server."""
    payload = _request_json(
        server_url,
        token,
        "GET",
        f"/api/v1/admin/models/{domain}/export",
    )
    files = payload.get("files")
    if not isinstance(files, dict) or not files:
        typer.echo("Export response did not include any YAML files.", err=True)
        raise typer.Exit(code=1)

    _write_exported_bundle(out, {str(k): str(v) for k, v in files.items()})
    typer.echo(
        json.dumps(
            {
                "domain": payload.get("domain", domain),
                "version_num": payload.get("version_num"),
                "checksum_sha256": payload.get("checksum_sha256"),
                "files": sorted(files.keys()),
                "out": str(out),
            },
            indent=2,
        )
    )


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
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="SL_ADMIN_TOKEN", help="Admin Bearer token"),
    ] = None,
) -> None:
    """Trigger FR-102 schema metadata crawl."""
    clean_schemas = [item.strip() for item in schema if item.strip()]
    if not clean_schemas:
        typer.echo("At least one non-empty --schema is required.", err=True)
        raise typer.Exit(code=1)

    payload = _request_json(
        server_url,
        token,
        "POST",
        f"/api/v1/admin/datasources/{datasource}/crawl",
        json={"schemas": clean_schemas},
    )
    typer.echo(json.dumps(payload, indent=2))
