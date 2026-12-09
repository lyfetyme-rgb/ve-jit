import json
import os
from datetime import datetime, timezone
from pathlib import Path

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app.pci_guard import redact as pci_redact


class AuditLogMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, log_path: str | None = None):
        super().__init__(app)
        self.log_path = Path(
            log_path or os.environ.get("AUDIT_LOG_PATH", "audit_logs/audit.log")
        )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    async def dispatch(self, request: Request, call_next):
        started = datetime.now(timezone.utc)
        response = await call_next(request)
        ended = datetime.now(timezone.utc)

        record = {
            "timestamp": started.isoformat(),
            "method": request.method,
            "path": request.url.path,
            # The audit log must never carry cardholder data — redact PAN-class
            # material from the query string before writing.
            "query": pci_redact(str(request.url.query)),
            "client": request.client.host if request.client else None,
            "status_code": response.status_code,
            "duration_ms": round((ended - started).total_seconds() * 1000, 2),
            "user_agent": request.headers.get("user-agent"),
        }

        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

        return response
