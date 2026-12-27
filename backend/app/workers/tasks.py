"""Scheduled Celery Beat tasks and async executors for AI Data Governance."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select

from app.core.config import get_settings
from app.core.telemetry import TelemetryRegistry, get_default_telemetry
from app.db.models import (
    BackgroundJob,
    DataConnector,
    DsarHandoffDelivery,
    GovernanceProposal,
    PiiVaultEntry,
)
from app.db.session import DatabaseManager
from app.governance.service import append_audit_event, verify_audit_chain
from app.workers.celery_app import celery_app

DSAR_SLA_DAYS = 30
DSAR_ESCALATION_THRESHOLD_HOURS = 72.0
ORPHAN_JOB_MAX_AGE_HOURS = 24


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def execute_pii_discovery_vault_hygiene(
    db: DatabaseManager,
    telemetry: TelemetryRegistry,
) -> dict[str, Any]:
    """Audit encrypted PII vault inventory and purge expired vault entries."""
    task_key = "pii_discovery_vault_hygiene"
    started = time.perf_counter()
    await db.initialize()
    try:
        async with db.session_factory() as session:
            now = datetime.now(UTC)
            counts_res = await session.execute(
                select(PiiVaultEntry.entity_type, func.count(PiiVaultEntry.id)).group_by(
                    PiiVaultEntry.entity_type
                )
            )
            by_entity_type = {str(etype): int(cnt) for etype, cnt in counts_res.all()}
            total_before = sum(by_entity_type.values())

            expired_res = await session.execute(
                select(PiiVaultEntry.id).where(
                    PiiVaultEntry.expires_at.is_not(None),
                    PiiVaultEntry.expires_at <= now,
                )
            )
            expired_ids = [row[0] for row in expired_res.all()]
            if expired_ids:
                await session.execute(
                    delete(PiiVaultEntry).where(PiiVaultEntry.id.in_(expired_ids))
                )

            conn_res = await session.execute(select(func.count(DataConnector.id)))
            connectors_checked = int(conn_res.scalar_one() or 0)

            summary: dict[str, Any] = {
                "task_key": task_key,
                "checked_at": now.isoformat(),
                "vault_tokens_total": max(0, total_before - len(expired_ids)),
                "expired_tokens_purged": len(expired_ids),
                "by_entity_type": by_entity_type,
                "connectors_scanned": connectors_checked,
            }
            await append_audit_event(
                session,
                domain="pii",
                action="worker.pii_discovery_vault_hygiene",
                actor="celery-beat",
                details=summary,
            )
            await session.commit()

        telemetry.record_worker_run(
            task_key=task_key,
            status="succeeded",
            duration_seconds=time.perf_counter() - started,
        )
        return summary
    except Exception:
        telemetry.record_worker_run(
            task_key=task_key,
            status="failed",
            duration_seconds=time.perf_counter() - started,
        )
        raise


async def execute_dsar_sla_escalation_check(
    db: DatabaseManager,
    telemetry: TelemetryRegistry,
) -> dict[str, Any]:
    """Check Phase 3 DSAR deliveries against 30-day statutory SLA deadlines."""
    task_key = "dsar_sla_escalation_check"
    started = time.perf_counter()
    await db.initialize()
    try:
        async with db.session_factory() as session:
            now = datetime.now(UTC)
            res = await session.execute(
                select(DsarHandoffDelivery).order_by(DsarHandoffDelivery.sla_due_at.asc())
            )
            deliveries = list(res.scalars().all())

            overdue: list[dict[str, Any]] = []
            escalated: list[dict[str, Any]] = []
            on_track_count = 0

            for item in deliveries:
                if item.status == "completed":
                    continue
                due_at = _normalize_utc(item.sla_due_at)
                remaining_hours = round((due_at - now).total_seconds() / 3600.0, 2)
                entry = {
                    "dsar_id": item.dsar_id,
                    "jurisdiction": item.jurisdiction,
                    "request_type": item.request_type,
                    "remaining_hours": remaining_hours,
                    "legal_hold": item.legal_hold,
                }
                if remaining_hours <= 0:
                    overdue.append(entry)
                elif remaining_hours <= DSAR_ESCALATION_THRESHOLD_HOURS:
                    escalated.append(entry)
                else:
                    on_track_count += 1

            summary: dict[str, Any] = {
                "task_key": task_key,
                "checked_at": now.isoformat(),
                "sla_window_days": DSAR_SLA_DAYS,
                "escalation_threshold_hours": DSAR_ESCALATION_THRESHOLD_HOURS,
                "active_dsars_checked": len(overdue) + len(escalated) + on_track_count,
                "overdue_count": len(overdue),
                "at_risk_count": len(escalated),
                "on_track_count": on_track_count,
                "overdue_dsars": overdue,
                "at_risk_dsars": escalated,
            }
            await append_audit_event(
                session,
                domain="dsar",
                action="worker.dsar_sla_escalation_check",
                actor="celery-beat",
                details={
                    "active_dsars_checked": summary["active_dsars_checked"],
                    "overdue_count": summary["overdue_count"],
                    "at_risk_count": summary["at_risk_count"],
                    "on_track_count": summary["on_track_count"],
                },
            )
            await session.commit()

        telemetry.record_worker_run(
            task_key=task_key,
            status="succeeded",
            duration_seconds=time.perf_counter() - started,
        )
        return summary
    except Exception:
        telemetry.record_worker_run(
            task_key=task_key,
            status="failed",
            duration_seconds=time.perf_counter() - started,
        )
        raise


async def execute_schema_hygiene_orphan_sweep(
    db: DatabaseManager,
    telemetry: TelemetryRegistry,
) -> dict[str, Any]:
    """Sweep stale orphaned background jobs and summarize connector/proposal hygiene."""
    task_key = "schema_hygiene_orphan_sweep"
    started = time.perf_counter()
    await db.initialize()
    try:
        async with db.session_factory() as session:
            now = datetime.now(UTC)
            stale_cutoff = now - timedelta(hours=ORPHAN_JOB_MAX_AGE_HOURS)

            stale_jobs_res = await session.execute(
                select(BackgroundJob).where(
                    BackgroundJob.status.in_(["queued", "running"]),
                    BackgroundJob.created_at < stale_cutoff,
                )
            )
            stale_jobs = list(stale_jobs_res.scalars().all())
            for job in stale_jobs:
                job.status = "failed"
                job.error_message = (
                    f"Reclaimed by schema_hygiene_orphan_sweep after exceeding "
                    f"{ORPHAN_JOB_MAX_AGE_HOURS}h."
                )
                job.completed_at = now

            conn_res = await session.execute(select(DataConnector))
            connectors = list(conn_res.scalars().all())
            writable_connectors = sum(1 for c in connectors if not c.read_only)

            pending_props_res = await session.execute(
                select(func.count(GovernanceProposal.id)).where(
                    GovernanceProposal.status == "pending_review"
                )
            )
            pending_proposals = int(pending_props_res.scalar_one() or 0)

            summary: dict[str, Any] = {
                "task_key": task_key,
                "checked_at": now.isoformat(),
                "connectors_inspected": len(connectors),
                "writable_connectors": writable_connectors,
                "orphaned_jobs_reclaimed": len(stale_jobs),
                "pending_governance_proposals": pending_proposals,
            }
            await append_audit_event(
                session,
                domain="schema_audit",
                action="worker.schema_hygiene_orphan_sweep",
                actor="celery-beat",
                details=summary,
            )
            await session.commit()

        telemetry.record_worker_run(
            task_key=task_key,
            status="succeeded",
            duration_seconds=time.perf_counter() - started,
        )
        return summary
    except Exception:
        telemetry.record_worker_run(
            task_key=task_key,
            status="failed",
            duration_seconds=time.perf_counter() - started,
        )
        raise


async def execute_audit_chain_integrity_verify(
    db: DatabaseManager,
    telemetry: TelemetryRegistry,
) -> dict[str, Any]:
    """Verify SHA-256 audit-chain integrity and update Prometheus health gauge."""
    task_key = "audit_chain_integrity_verify"
    started = time.perf_counter()
    await db.initialize()
    try:
        async with db.session_factory() as session:
            verification = await verify_audit_chain(session)

        telemetry.set_audit_chain_health(
            valid=verification.valid,
            checked_count=verification.checked_count,
        )
        telemetry.record_worker_run(
            task_key=task_key,
            status="succeeded" if verification.valid else "degraded",
            duration_seconds=time.perf_counter() - started,
        )
        return {
            "task_key": task_key,
            "checked_at": datetime.now(UTC).isoformat(),
            "valid": verification.valid,
            "checked_count": verification.checked_count,
            "broken_at_sequence": verification.broken_at_sequence,
            "latest_hash": verification.latest_hash,
        }
    except Exception:
        telemetry.record_worker_run(
            task_key=task_key,
            status="failed",
            duration_seconds=time.perf_counter() - started,
        )
        raise


AsyncTaskExecutor = Callable[[DatabaseManager, TelemetryRegistry], Awaitable[dict[str, Any]]]

TASK_EXECUTORS: dict[str, AsyncTaskExecutor] = {
    "pii_discovery_vault_hygiene": execute_pii_discovery_vault_hygiene,
    "dsar_sla_escalation_check": execute_dsar_sla_escalation_check,
    "schema_hygiene_orphan_sweep": execute_schema_hygiene_orphan_sweep,
    "audit_chain_integrity_verify": execute_audit_chain_integrity_verify,
}


def _run_standalone_task(task_key: str, database_url: str | None = None) -> dict[str, Any]:
    """Execute a scheduled worker coroutine synchronously inside a Celery worker process."""
    cfg = get_settings()
    resolved_url = database_url or cfg.database_url
    db = DatabaseManager(resolved_url)
    telemetry = get_default_telemetry()

    async def _runner() -> dict[str, Any]:
        try:
            return await TASK_EXECUTORS[task_key](db, telemetry)
        finally:
            await db.dispose()

    return asyncio.run(_runner())


@celery_app.task(name="app.workers.tasks.pii_discovery_vault_hygiene")
def pii_discovery_vault_hygiene(database_url: str | None = None) -> dict[str, Any]:
    """Celery Beat task: PII discovery and vault hygiene sweep."""
    return _run_standalone_task("pii_discovery_vault_hygiene", database_url=database_url)


@celery_app.task(name="app.workers.tasks.dsar_sla_escalation_check")
def dsar_sla_escalation_check(database_url: str | None = None) -> dict[str, Any]:
    """Celery Beat task: DSAR 30-day SLA escalation check."""
    return _run_standalone_task("dsar_sla_escalation_check", database_url=database_url)


@celery_app.task(name="app.workers.tasks.schema_hygiene_orphan_sweep")
def schema_hygiene_orphan_sweep(database_url: str | None = None) -> dict[str, Any]:
    """Celery Beat task: PostgreSQL schema-hygiene and orphan-record sweep."""
    return _run_standalone_task("schema_hygiene_orphan_sweep", database_url=database_url)


@celery_app.task(name="app.workers.tasks.audit_chain_integrity_verify")
def audit_chain_integrity_verify(database_url: str | None = None) -> dict[str, Any]:
    """Celery Beat task: SHA-256 audit-chain integrity verification."""
    return _run_standalone_task("audit_chain_integrity_verify", database_url=database_url)


CELERY_TASK_REGISTRY: dict[str, Any] = {
    "pii_discovery_vault_hygiene": pii_discovery_vault_hygiene,
    "dsar_sla_escalation_check": dsar_sla_escalation_check,
    "schema_hygiene_orphan_sweep": schema_hygiene_orphan_sweep,
    "audit_chain_integrity_verify": audit_chain_integrity_verify,
}
