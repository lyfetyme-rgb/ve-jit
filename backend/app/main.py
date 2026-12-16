import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import RedirectResponse

from app.business.errors import BusinessError
from app.config import settings
from app.security.middleware import CSRFMiddleware, RateLimitMiddleware
from app.security.principal import get_current_principal
from app.db.database import Base, engine
from app.planes import models as plane_models  # noqa: F401  (register plane tables with create_all)
from app.console import models as console_models  # noqa: F401  (register store console tables)
from app.business import models as business_models  # noqa: F401  (register commercial tables with create_all)
from app.edge import models as edge_models  # noqa: F401  (register edge tables with create_all)
from app.cloud import models as cloud_models  # noqa: F401  (register cloud reconciliation tables)
from app.edge.integrity import register as register_append_only

register_append_only()  # event store and audit ledger are INSERT-only
from app.api.health import router as health_router
from app.api.inventory import router as inventory_router
from app.api.queue import router as queue_router
from app.api.iot import router as iot_router
from app.api.analytics import router as analytics_router
from app.api.jit import router as jit_router
from app.api.auth import router as auth_router
from app.api.network_intelligence import router as network_intelligence_router
from app.api.compliance import router as compliance_router
from app.api.planes import router as planes_router
from app.api.commerce import router as commerce_router
from app.api.operations import router as operations_router
from app.api.intelligence import router as intelligence_router
from app.api.edge import router as edge_router
from app.api.cloud import router as cloud_router
from app.api.assurance import router as assurance_router
from app.api.console import router as console_router
from app.api.business import (
    platform_router as business_platform_router,
    public_router as business_public_router,
    router as business_router,
    webhook_router as billing_webhook_router,
)
from app.integrations import models as integration_models  # noqa: F401
from app.integrations.release_loop import router as release_loop_router
from app.integrations.self_healing import router as self_healing_router
from app.integrations.outbox_router import router as outbox_router
from app.cloud.replay_router import router as cloud_replay_router
from app.middleware.audit import AuditLogMiddleware
from app.core.queue_management_ai import QueueDataProvider, QueueManagementAI, QueueMetrics, QueueMonitor

logger = logging.getLogger(__name__)


class DemoQueueDataProvider(QueueDataProvider):
    async def get_queue_metrics(self, store_id: str) -> List[QueueMetrics]:
        now = datetime.now(timezone.utc)
        return [
            QueueMetrics(
                lane_id="lane_1",
                customers_in_line=7,
                average_wait_time=360.0,
                items_per_cart=20.0,
                cashier_speed=18.0,
                estimated_wait_new_customer=400.0,
                timestamp=now,
            ),
            QueueMetrics(
                lane_id="lane_2",
                customers_in_line=9,
                average_wait_time=420.0,
                items_per_cart=22.0,
                cashier_speed=19.0,
                estimated_wait_new_customer=460.0,
                timestamp=now,
            ),
        ]


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)

    from app.db.database import ensure_version_columns
    ensure_version_columns()

    # Deterministic edge policies must exist before any event is evaluated.
    from app.db.database import SessionLocal
    from app.edge.policy import seed_default_policies

    with SessionLocal() as seed_db:
        created = seed_default_policies(seed_db)
        logger.info("Edge policy seed: %d default rule(s) created", created)
        from app.console.seed import seed_demo

        demo = seed_demo(seed_db)
        logger.info("Store Console demo seed: %s", demo)

    ai_engine = QueueManagementAI(
        target_wait_seconds=settings.QUEUE_TARGET_WAIT_SECONDS,
        max_wait_seconds=settings.QUEUE_MAX_WAIT_SECONDS,
        alert_cooldown_seconds=settings.QUEUE_ALERT_COOLDOWN_SECONDS,
        avg_order_value=settings.QUEUE_AVG_ORDER_VALUE,
        safety_buffer=settings.QUEUE_SAFETY_BUFFER,
    )
    provider = DemoQueueDataProvider()
    queue_monitor = QueueMonitor(ai_engine, provider, poll_interval_seconds=settings.QUEUE_POLL_INTERVAL_SECONDS)
    task = asyncio.create_task(queue_monitor.monitor_queues(settings.STORE_ID))

    app.state.queue_monitor = queue_monitor
    app.state.queue_monitor_task = task
    logger.info("Queue monitor startup complete")

    try:
        yield
    finally:
        queue_monitor.stop()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        logger.info("Queue monitor shutdown complete")


app = FastAPI(title=settings.APP_NAME, version=settings.APP_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(AuditLogMiddleware)
app.add_middleware(CSRFMiddleware)
app.add_middleware(RateLimitMiddleware)


@app.exception_handler(BusinessError)
async def business_error_handler(request, exc: BusinessError):
    """Translate commercial service errors into normal API error bodies."""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


def _protected(router):
    """All API routers require a verified bearer token, except liveness probes
    and the login endpoint itself (which needs no prior token)."""

    app.include_router(router, dependencies=[Depends(get_current_principal)])


app.include_router(health_router)  # liveness/readiness probes stay public
app.include_router(auth_router)  # /login, /invites/accept, /password/* public; /me enforces auth
app.include_router(business_public_router)  # plans + audit-request intake
app.include_router(billing_webhook_router)  # Stripe signature-verified webhook
_protected(inventory_router)
_protected(queue_router)
_protected(iot_router)
_protected(analytics_router)
_protected(jit_router)
_protected(network_intelligence_router)
_protected(compliance_router)
_protected(planes_router)
_protected(commerce_router)
_protected(operations_router)
_protected(intelligence_router)
_protected(edge_router)
_protected(cloud_router)
_protected(cloud_replay_router)
_protected(assurance_router)
_protected(console_router)
_protected(business_router)
_protected(business_platform_router)
_protected(release_loop_router)
_protected(self_healing_router)
_protected(outbox_router)

frontend_candidates = [
    Path(__file__).resolve().parents[2] / "frontend",  # repo layout: backend/app/main.py -> repo root
    Path("/app/frontend"),                             # container layout: compose mounts ./frontend here
]
frontend_dir = next((candidate for candidate in frontend_candidates if candidate.exists()), None)
if frontend_dir is not None:
    app.mount("/ui", StaticFiles(directory=str(frontend_dir), html=True), name="ui")
    console_dir = frontend_dir / "console"
    if console_dir.exists():
        app.mount("/console", StaticFiles(directory=str(console_dir), html=True), name="console")


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/ui/")
