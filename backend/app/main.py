import atexit
import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from posthog import Posthog
from posthog.integrations.asgi import PosthogASGIMiddleware

from app.config import get_settings
from app.database import Base, engine
from app.routers import admin_deploy, admin_site_ops, admin_sources, analytics_public, api, feedback_public, manage_page, rankings_public, seo, tracking, weekly_json, weekly_public
from app.routers import admin as admin_router
from app.services.llm_observability import set_shared_client
from app.services.posthog_logs import ph_logger, setup_posthog_logs, shutdown_posthog_logs


logger = logging.getLogger("uvicorn.error")
_settings = get_settings()

# Build the PostHog client at app build time (middleware cannot be added once the app starts),
# only when a token is configured; otherwise leave it None and keep the app running.
_posthog_token = (_settings.posthog_project_token or "").strip()
posthog_client: Optional[Posthog]
if _posthog_token:
    posthog_client = Posthog(
        _posthog_token,
        host=_settings.posthog_host,
        enable_exception_autocapture=True,
    )
    atexit.register(posthog_client.shutdown)
    # Reuse this client for AI Observability ($ai_generation) captures from LLM service calls.
    set_shared_client(posthog_client)
    # Export only lines written to ph_logger to PostHog Logs (non-blocking batch exporter).
    setup_posthog_logs(_posthog_token, _settings.posthog_host)
else:
    posthog_client = None
    logger.warning(
        "POSTHOG_PROJECT_TOKEN variable required by PostHog is missing or un-configured, "
        "this causes events to be silently missed. This error stops appearing once POSTHOG_PROJECT_TOKEN is configured"
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    ph_logger.info("api_started", extra={"posthog_enabled": posthog_client is not None})
    yield
    ph_logger.info("api_shutting_down")
    shutdown_posthog_logs()
    # Flush queued events before exit without failing shutdown on network errors.
    if posthog_client is not None:
        try:
            posthog_client.flush()
        except Exception:
            pass


app = FastAPI(title="AI Pulse API", lifespan=lifespan)
app.state.posthog = posthog_client

if posthog_client is not None:
    app.add_middleware(PosthogASGIMiddleware, client=posthog_client)

_origins = [
    _settings.frontend_url.rstrip("/"),
    _settings.admin_frontend_url.rstrip("/") if _settings.admin_frontend_url else "",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o for o in list(dict.fromkeys(_origins)) if o],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(weekly_public.router)
app.include_router(seo.router)
app.include_router(tracking.router)
app.include_router(analytics_public.router)
app.include_router(feedback_public.router)
app.include_router(rankings_public.router)
app.include_router(weekly_json.router)
app.include_router(api.router)
app.include_router(manage_page.router)
app.include_router(admin_router.router)
# 运营统计 / 反馈 API 放在 /api/admin/*，避免与前端 SPA 路由 /admin/* 在生产环境争路径
app.include_router(admin_site_ops.router, prefix="/api/admin")
app.include_router(admin_sources.router, prefix="/api/admin")
app.include_router(admin_deploy.router, prefix="/api/admin")


@app.get("/health")
def health():
    return {"ok": True}


# Convenience alias when proxying under /api on same host.
@app.get("/api/health")
def api_health():
    return {"ok": True}
