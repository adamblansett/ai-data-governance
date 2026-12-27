"""Prometheus /metrics telemetry registry and ASGI HTTP instrumentation middleware."""

from __future__ import annotations

import re
import time

from fastapi import Request
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.exposition import generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_NUMERIC_SEGMENT_RE = re.compile(r"(?<=/)\d+(?=/|$)")

PROMETHEUS_CONTENT_TYPE = CONTENT_TYPE_LATEST


def normalize_metrics_path(path: str) -> str:
    """Collapse dynamic path identifiers to keep Prometheus label cardinality bounded."""
    normalized = _UUID_RE.sub("{id}", path)
    normalized = _NUMERIC_SEGMENT_RE.sub("{id}", normalized)
    return normalized or "/"


class TelemetryRegistry:
    """Isolated Prometheus CollectorRegistry for HTTP, DSAR handoffs, workers, and audit health."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()

        self.http_requests_total = Counter(
            "governance_http_requests_total",
            "Total HTTP requests served by AI Data Governance API.",
            labelnames=("method", "path", "status"),
            registry=self.registry,
        )
        self.http_request_duration_seconds = Histogram(
            "governance_http_request_duration_seconds",
            "HTTP request latency distribution in seconds.",
            labelnames=("method", "path"),
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
            registry=self.registry,
        )
        self.http_requests_in_progress = Gauge(
            "governance_http_requests_in_progress",
            "HTTP requests currently in progress.",
            labelnames=("method",),
            registry=self.registry,
        )

        self.dsar_handoffs_total = Counter(
            "governance_dsar_handoffs_total",
            "Total signed Phase 3 DSAR handoffs processed by outcome.",
            labelnames=("request_type", "jurisdiction", "outcome"),
            registry=self.registry,
        )
        self.dsar_handoff_conflicts_total = Counter(
            "governance_dsar_handoff_conflicts_total",
            "Total Phase 3 DSAR handoffs blocked with HTTP 409 Conflict.",
            labelnames=("reason",),
            registry=self.registry,
        )
        self.dsar_handoff_replay_rejected_total = Counter(
            "governance_dsar_handoff_replay_rejected_total",
            "Total Phase 3 DSAR handoffs rejected for stale or out-of-window timestamps.",
            registry=self.registry,
        )
        self.dsar_handoff_signature_rejected_total = Counter(
            "governance_dsar_handoff_signature_rejected_total",
            "Total Phase 3 DSAR handoffs rejected for missing or invalid HMAC signatures.",
            registry=self.registry,
        )

        self.worker_runs_total = Counter(
            "governance_worker_runs_total",
            "Total Celery Beat / scheduled worker runs by task key and status.",
            labelnames=("task_key", "status"),
            registry=self.registry,
        )
        self.worker_run_duration_seconds = Histogram(
            "governance_worker_run_duration_seconds",
            "Execution latency in seconds for scheduled governance worker tasks.",
            labelnames=("task_key",),
            buckets=(0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 30.0),
            registry=self.registry,
        )

        self.audit_chain_healthy = Gauge(
            "governance_audit_chain_healthy",
            "SHA-256 audit chain integrity health gauge (1=valid, 0=tampered).",
            registry=self.registry,
        )
        self.audit_chain_events_total = Gauge(
            "governance_audit_chain_events_total",
            "Total verified events present in the SHA-256 audit chain.",
            registry=self.registry,
        )
        self.audit_chain_healthy.set(1.0)
        self.audit_chain_events_total.set(0.0)

    def record_http_request(
        self,
        *,
        method: str,
        path: str,
        status_code: int,
        duration_seconds: float,
    ) -> None:
        normalized_path = normalize_metrics_path(path)
        self.http_requests_total.labels(
            method=method,
            path=normalized_path,
            status=str(status_code),
        ).inc()
        self.http_request_duration_seconds.labels(
            method=method,
            path=normalized_path,
        ).observe(max(0.0, duration_seconds))

    def record_dsar_handoff(
        self,
        *,
        request_type: str,
        jurisdiction: str,
        outcome: str,
    ) -> None:
        self.dsar_handoffs_total.labels(
            request_type=request_type,
            jurisdiction=jurisdiction,
            outcome=outcome,
        ).inc()

    def record_dsar_conflict(self, reason: str) -> None:
        self.dsar_handoff_conflicts_total.labels(reason=reason).inc()

    def record_dsar_replay_rejected(self) -> None:
        self.dsar_handoff_replay_rejected_total.inc()

    def record_dsar_signature_rejected(self) -> None:
        self.dsar_handoff_signature_rejected_total.inc()

    def record_worker_run(
        self,
        *,
        task_key: str,
        status: str,
        duration_seconds: float,
    ) -> None:
        self.worker_runs_total.labels(task_key=task_key, status=status).inc()
        self.worker_run_duration_seconds.labels(task_key=task_key).observe(
            max(0.0, duration_seconds)
        )

    def set_audit_chain_health(self, *, valid: bool, checked_count: int) -> None:
        self.audit_chain_healthy.set(1.0 if valid else 0.0)
        self.audit_chain_events_total.set(float(max(0, checked_count)))

    def render_prometheus(self) -> bytes:
        return generate_latest(self.registry)


_DEFAULT_TELEMETRY = TelemetryRegistry()


def get_default_telemetry() -> TelemetryRegistry:
    """Return the process-wide fallback telemetry registry for background workers."""
    return _DEFAULT_TELEMETRY


def get_telemetry(request: Request) -> TelemetryRegistry:
    """Resolve TelemetryRegistry from FastAPI app state with safe fallback."""
    telemetry = getattr(request.app.state, "telemetry", None)
    if isinstance(telemetry, TelemetryRegistry):
        return telemetry
    return _DEFAULT_TELEMETRY


class TelemetryMiddleware:
    """Pure ASGI middleware tracking HTTP request counts, latency, and in-flight gauge."""

    def __init__(self, app: ASGIApp, telemetry: TelemetryRegistry) -> None:
        self.app = app
        self.telemetry = telemetry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/"))
        status_code = 500
        start = time.perf_counter()
        self.telemetry.http_requests_in_progress.labels(method=method).inc()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed = time.perf_counter() - start
            self.telemetry.http_requests_in_progress.labels(method=method).dec()
            self.telemetry.record_http_request(
                method=method,
                path=path,
                status_code=status_code,
                duration_seconds=elapsed,
            )
