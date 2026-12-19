"""FastAPI Application Entrypoint.

Task A1: Stands up the FastAPI application and registers router stubs
for all 8 DOC3 §12 endpoint groups under the /api/v1 prefix.

Task A6: Registers global exception handlers for all six DOC3 §13 error types.
"""

from contextlib import asynccontextmanager
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    analytics,
    ask,
    cases,
    entities,
    evidence,
    graph,
    ingestion,
    patterns,
)
from app.config import get_config
from app.contracts.errors import GraphUnavailableError, register_exception_handlers
from app.graph.connection import close_driver, health_check


def _cors_origins() -> list[str]:
    raw = os.getenv("CORS_ORIGINS", "")
    configured = [origin.strip() for origin in raw.split(",") if origin.strip()]
    defaults = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    return list(dict.fromkeys([*defaults, *configured]))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan handler — run startup/shutdown logic here."""
    yield
    # Shutdown: release the Neo4j connection pool (A4)
    close_driver()


app = FastAPI(
    title="AI-Powered Criminal Network Analysis System",
    description="Backend API for Criminal Network Analysis System (DOC3 §12)",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$|^https://[a-zA-Z0-9-]+\.vercel\.app$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register all 8 DOC3 §12 router groups prefixed with /api/v1
app.include_router(entities.router, prefix="/api/v1")
app.include_router(graph.router, prefix="/api/v1")
app.include_router(analytics.router, prefix="/api/v1")
app.include_router(patterns.router, prefix="/api/v1")
app.include_router(evidence.router, prefix="/api/v1")
app.include_router(ask.router, prefix="/api/v1")
app.include_router(cases.router, prefix="/api/v1")
app.include_router(ingestion.router, prefix="/api/v1")

# Register all six DOC3 §13 error type handlers (A6)
register_exception_handlers(app)


@app.get("/api/v1/health")
def api_health() -> dict[str, object]:
    """Check API readiness and Neo4j connectivity (DOC4 Track A DoD)."""
    if not health_check():
        raise GraphUnavailableError("Neo4j graph is unavailable. Try again later.")
    cfg = get_config()
    return {
        "status": "ok",
        "neo4j": "connected",
        "dataset": cfg.DEFAULT_DATASET,
        "live_adapter_enabled": cfg.LIVE_ADAPTER_ENABLED,
    }
