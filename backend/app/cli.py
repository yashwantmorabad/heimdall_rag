"CLI for heimdall-rag: ingest documents, ask questions (dev tool)."

import sys
import time
import asyncio
from pathlib import Path
from uuid import UUID

import typer

from app.rag.ingestion.pipeline import ingest_file
from app.rag.pipeline import answer_question
from app.rag.generation.llm import OllamaLLM
from app.core.config import get_settings

#default dev tenant
DEFAULT_TENANT_ID=UUID("00000000-0000-0000-0000-000000000001")
app=typer.Typer(help="Heimdall RAG CLI: ingest documents, ask questions.")

@app.command()
def ask(
    question: str = typer.Argument(..., help="Question to ask"),
    tenant_id: UUID = typer.Option(DEFAULT_TENANT_ID, "--tenant-id", help="Tenant UUID"),
    top_k: int = typer.Option(20, "--top-k", help="Number of chunks to retrieve"),
):
    """
    Ask a question and get an answer with sources and per-step timings.

    Example:
        python -m app.cli ask "What is the library late fee?"
    """
    typer.echo(f"Question: {question}")
    typer.echo(f"Tenant: {tenant_id}")

    try:
        result = asyncio.run(answer_question(tenant_id, question, top_k))

        typer.echo(f"Answer:\n{result.answer}")

        if result.refused:
            typer.echo(f"\n--- Guardrail Refusal ---")
            typer.echo(f"Top-1 distance: {result.top_distance:.4f} > threshold: {get_settings().max_distance_threshold}")
            if result.sources:
                src = result.sources[0]
                page = src.page if src.page else "N/A"
                typer.echo(f"Closest source: {src.filename} (page {page}) — distance: {result.top_distance:.4f}")

        elif result.sources:
            typer.echo("\n--- Sources ---")
            for i, src in enumerate(result.sources, 1):
                page = src.page if src.page else "N/A"
                typer.echo(f"  [{i}] {src.filename} (page {page}) — distance: {src.distance:.4f}")

        typer.echo(f"\nTimings (ms): {result.timings}")
        typer.echo(f"Search: {result.timings['search_ms']}ms")
        typer.echo(f"LLM: {result.timings['llm_ms']}ms")
        typer.echo(f"Total: {result.timings['total_ms']}ms")

    except RuntimeError as e:
        if "Cannot reach Ollama" in str(e):
            typer.echo(f"\nError: {e}", err=True)
            typer.echo("Start Ollama with: ollama serve", err=True)
        else:
            typer.echo(f"\nError: {e}", err=True)
        sys.exit(1)

    except Exception as e:
        typer.echo(f"\nUnexpected error: {e}", err=True)
        sys.exit(1)
@app.command()
def ingest(
    file_path: Path = typer.Argument(..., exists=True, readable=True, help="File to ingest"),
    tenant_id: UUID = typer.Option(DEFAULT_TENANT_ID, "--tenant-id", help="Tenant UUID"),
):
    """
    Ingest a document: parse, clean, chunk, embed, store.

    Example:
    python -m app.cli ingest ./sample.pdf --tenant-id 00000000-0000-0000-0000-000000000001
    """
    typer.echo(f"Ingesting {file_path} for tenant {tenant_id}...")

    try:
        import asyncio
        stored = asyncio.run(ingest_file(file_path, tenant_id))
        typer.echo(f"Done. Chunks stored: {stored}")
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        sys.exit(1)

@app.command()
def create_key(
    name: str = typer.Argument(..., help="Key name/description"),
    tenant_id: UUID = typer.Option(DEFAULT_TENANT_ID, "--tenant-id", help="Tenant UUID"),
    scopes: str = typer.Option("documents,query", "--scopes", help="Comma-separated scopes"),
    expires_days: int | None = typer.Option(None, "--expires-days", help="Expiry in days (optional)"),
):
    """
    Create a new API key for the dev tenant.

    Ex:
        python -m app.cli create-key "My App" --scopes documents,query
    
    The key is shown ONCE - Save it anywhere secure. It cannot be retrieved again.
    """
    from app.services.keys import create_api_key
    from app.db.session import AsyncSessionLocal
    from datetime import datetime, timezone, timedelta
    import asyncio

    scope_list = [s.strip() for s in scopes.split(",")]

    async def _create():
        async with AsyncSessionLocal() as session:
            expires_at = None
            if expires_days:
                expires_at = datetime.now(timezone.utc) + timedelta(days=expires_days)
            api_key, full_key = await create_api_key(session, tenant_id, name, scope_list, expires_at)
            return api_key, full_key

    try:
        api_key, full_key = asyncio.run(_create())
        typer.echo(f"Key created: {api_key.name} (id: {api_key.id})")
        typer.echo(f"Prefix: {api_key.key_prefix}")
        typer.echo(f"Scopes: {', '.join(api_key.scopes)}")
        if api_key.expires_at:
            typer.echo(f"Expires: {api_key.expires_at.isoformat()}")
        typer.echo("")
        typer.echo(f"API Key (shown ONCE): {full_key}")
        typer.echo("")
        typer.echo("Save this key - it cannot be shown again.")
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        typer.echo(f"Unexpected error: {e}", err=True)
        sys.exit(1)


@app.command("purge-traces")
def purge_traces(
    retention_days: int | None = typer.Option(
        None, "--retention-days", help="Override trace_retention_days from settings"
    ),
):
    """
    Delete traces older than the retention window (spans and feedback cascade).

    Example:
        python -m app.cli purge-traces
        python -m app.cli purge-traces --retention-days 7
    """
    from datetime import datetime, timezone

    from app.db.session import AsyncSessionLocal
    from app.services.tracing import purge_old_traces

    days = retention_days if retention_days is not None else get_settings().trace_retention_days

    async def _purge():
        async with AsyncSessionLocal() as session:
            return await purge_old_traces(
                session, now=datetime.now(timezone.utc), retention_days=days
            )

    try:
        deleted = asyncio.run(_purge())
        typer.echo(f"Deleted {deleted} trace(s) older than {days} day(s).")
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    app()