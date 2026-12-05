"""
FastAPI main application entry point
"""
import sys
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError

# Force UTF-8 output on Windows to prevent UnicodeEncodeError crashes on emoji print statements
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

from backend.config import settings
from backend.database import engine, Base
from backend.routers import auth, chat, applications, survey
from backend.schemas import StandardResponse


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifecycle management - startup and shutdown events
    """
    # Startup
    print("=" * 60)
    print("🚀 Starting SIS Chatbot Portal API...")
    print(f"   Environment: {settings.ENVIRONMENT}")
    print(f"   CORS Origins: {settings.CORS_ORIGINS}")
    
    # Create tables in development
    try:
        if settings.ENVIRONMENT == "development":
            from backend.models import app_owned_tables, missing_master_tables
            async with engine.begin() as conn:
                # The TAMILNILAM master tables (district_unicode, taluk) are
                # loaded from pg_dumps, not created here -- create_all() would
                # otherwise build an empty stub from the mapped columns alone.
                absent = await conn.run_sync(missing_master_tables)
                await conn.run_sync(
                    lambda sync_conn: Base.metadata.create_all(
                        sync_conn, tables=app_owned_tables()))
                if absent:
                    print(f"   ⚠️  master table(s) missing: {', '.join(absent)} "
                          f"— run backend.sample_db.load_master_dumps")
                print("   ✅ Database tables created/verified")
    except Exception as e:
        print(f"   ⚠️  Database initialization warning: {e}")
    
    # Initialize pgvector store
    try:
        from backend.services.pgvector_store import init_pgvector, get_collection_stats
        init_pgvector()
        stats = get_collection_stats()
        print(f"   ✅ pgvector store ready ({stats['document_count']} documents)")
    except Exception as e:
        print(f"   ⚠️  pgvector initialization warning: {e}")
        print(f"      Ensure 'CREATE EXTENSION IF NOT EXISTS vector;' has been run")

    # Chat attachments: they live in PostgreSQL, so a restart keeps every live
    # one. What a restart is a good moment for is dropping the expired ones.
    _sweep_task = None
    try:
        import asyncio
        from backend.database import AsyncSessionLocal
        from backend.services import attachment_store
        attachment_store.storage_dir()
        async with AsyncSessionLocal() as _session:
            removed = await attachment_store.cleanup_expired(_session)
        _sweep_task = asyncio.create_task(attachment_store.cleanup_forever(AsyncSessionLocal))
        print(f"   ✅ Chat attachment store ready "
              f"({removed} expired attachment(s) cleared)")
    except Exception as e:
        print(f"   ⚠️  Chat attachment store warning: {e}")

    
    # "Overdue" is a fact about today: re-derive it now and every few hours, so an
    # answer given days after the projection was built is not stale.
    _overdue_task = None
    try:
        import asyncio as _asyncio
        from backend.database import AsyncSessionLocal as _Session
        from backend.services import overdue_refresh
        _overdue_task = _asyncio.create_task(overdue_refresh.refresh_forever(_Session))
        print("   ✅ Overdue flags refresh scheduled")
    except Exception as e:
        print(f"   ⚠️  Overdue refresh warning: {e}")

    # Check Ollama connectivity
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{settings.OLLAMA_BASE_URL}/api/tags", timeout=5.0)
            if response.status_code == 200:
                print(f"   ✅ Ollama connected ({settings.OLLAMA_BASE_URL})")
            else:
                print(f"   ⚠️  Ollama returned status {response.status_code}")
    except Exception as e:
        print(f"   ⚠️  Ollama connection warning: {e}")
        print(f"      Make sure Ollama is running: ollama serve")

    # semantic_intent's greeting/smalltalk/thanks/farewell prototypes used to
    # embed lazily on whichever officer's message first reached the general_query
    # fallback, so that officer's turn paid for embedding ~55 prototypes AND
    # negatives on top of their own query (3-16s the first time). Embedding them
    # here means the first real request never pays that cost.
    # Not awaited (P3.6.3): a cold Ollama must not hold up start-up, and a request that arrives
    # first simply joins this one shared build or abstains. The router is optional.
    try:
        from backend.services.chatbot import semantic_intent
        semantic_intent.warm_up()
        print("   ✅ Semantic intent prototype warm-up started (background)")
    except Exception as e:
        print(f"   ⚠️  Semantic intent warm-up warning: {e}")

    # Pre-warm the primary LLM in the background on real server startup so the
    # first interactive question does not absorb a cold model load + 2.8k-token
    # Modelfile system-prompt prefill inside its 60s first-token budget.
    _llm_warmup_task = None
    if "pytest" not in sys.modules:
        async def _warmup_primary_llm():
            try:
                from backend.services import rag_llm
                await rag_llm._llm().ainvoke("OK")
                print(f"   ✅ LLM model warmed ({settings.LLM_MODEL})")
            except Exception as exc:
                print(f"   ⚠️  LLM warm-up warning: {exc}")

        try:
            import asyncio as _asyncio_warm
            _llm_warmup_task = _asyncio_warm.create_task(_warmup_primary_llm())
        except Exception as e:
            print(f"   ⚠️  LLM warm-up scheduling warning: {e}")

    print("   ✅ API Server Ready")
    print("=" * 60)
    
    yield
    
    # Shutdown
    print("\n" + "=" * 60)
    print("🛑 Shutting down SIS Chatbot Portal API...")
    if _llm_warmup_task:
        _llm_warmup_task.cancel()
    if _overdue_task:
        _overdue_task.cancel()
    if _sweep_task:
        _sweep_task.cancel()
    from backend.routers.chat import _extraction_executor
    _extraction_executor.shutdown(wait=False, cancel_futures=True)
    try:
        from backend.services.chatbot import semantic_intent
        await semantic_intent.shutdown()
    except Exception:
        pass
    await engine.dispose()
    print("   ✅ Database connections closed")
    print("=" * 60)


# Create FastAPI app
app = FastAPI(
    title="SIS Chatbot Portal API",
    description="AI-Powered Chatbot Portal API for Sub Inspector Surveyor (SIS) Officers - Tamil Nadu",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/api/docs" if settings.ENVIRONMENT == "development" else None,
    redoc_url="/api/redoc" if settings.ENVIRONMENT == "development" else None,
)

# ========== MIDDLEWARE ==========

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$" if settings.ENVIRONMENT == "development" else None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"]
)


# ========== EXCEPTION HANDLERS ==========

@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    """Handle 404 Not Found errors"""
    return JSONResponse(
        status_code=status.HTTP_404_NOT_FOUND,
        content=StandardResponse.error_response(
            message="Resource not found",
            data={"path": str(request.url)}
        ).model_dump()
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Handle 422 Validation errors.

    A field_validator that raises a plain ValueError/AssertionError (the
    documented Pydantic v2 way to fail validation) comes back from
    `exc.errors()` with the raised exception OBJECT itself under
    `ctx.error`, not a string -- `JSONResponse` -> `json.dumps` cannot
    serialize that and the handler crashes with an unrelated 500 for what
    should have been an ordinary 422. `jsonable_encoder` is what FastAPI's
    own default handler uses for exactly this; mirrored here since this
    handler replaces that default.
    """
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=StandardResponse.error_response(
            message="Validation error",
            data={"errors": jsonable_encoder(exc.errors())}
        ).model_dump()
    )


@app.exception_handler(500)
async def internal_server_error_handler(request: Request, exc):
    """Handle 500 Internal Server Error"""
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=StandardResponse.error_response(
            message="Internal server error",
            data={"error": str(exc) if settings.ENVIRONMENT == "development" else None}
        ).model_dump()
    )


# ========== ROUTERS ==========

# Include routers
app.include_router(auth.router, tags=["Authentication"])
app.include_router(chat.router, tags=["Chat"])
app.include_router(applications.router, tags=["Applications"])
app.include_router(survey.router, tags=["Survey"])

# ========== STATIC FILES ==========
import os
from fastapi.staticfiles import StaticFiles

frontend_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")
if os.path.exists(frontend_path):
    app.mount("/frontend", StaticFiles(directory=frontend_path, html=True), name="frontend")



# ========== ROOT ENDPOINTS ==========

@app.get("/", response_model=StandardResponse)
async def root():
    """
    Root endpoint - API information
    """
    return StandardResponse.success_response(
        data={
            "service": "SIS Chatbot Portal API",
            "version": "2.0.0",
            "environment": settings.ENVIRONMENT,
            "docs": "/api/docs" if settings.ENVIRONMENT == "development" else "disabled",
            "status": "operational"
        },
        message="SIS Chatbot Portal API is running"
    )


@app.get("/health", response_model=StandardResponse)
async def health_check():
    """
    Health check endpoint - returns API health status
    """
    return StandardResponse.success_response(
        data={
            "status": "healthy",
            "service": "SIS Chatbot API",
            "database": "connected",
            "environment": settings.ENVIRONMENT
        },
        message="System is healthy"
    )
