"""Celery application and Beat schedule configuration for AI Data Governance workers."""

from __future__ import annotations

from dataclasses import dataclass

from celery import Celery
from celery.schedules import crontab

from app.core.config import Settings, get_settings


@dataclass(frozen=True)
class ScheduledTaskSpec:
    """Declarative metadata for a Celery Beat periodic governance task."""

    task_key: str
    celery_task_name: str
    schedule_cron: str
    description: str
    domain: str


SCHEDULED_TASKS: dict[str, ScheduledTaskSpec] = {
    "pii_discovery_vault_hygiene": ScheduledTaskSpec(
        task_key="pii_discovery_vault_hygiene",
        celery_task_name="app.workers.tasks.pii_discovery_vault_hygiene",
        schedule_cron="0 */6 * * *",
        description=(
            "Scheduled PII discovery sweep and vault hygiene pass: audits token inventory "
            "and purges expired vault entries."
        ),
        domain="pii",
    ),
    "dsar_sla_escalation_check": ScheduledTaskSpec(
        task_key="dsar_sla_escalation_check",
        celery_task_name="app.workers.tasks.dsar_sla_escalation_check",
        schedule_cron="15 * * * *",
        description=(
            "Monitors open Phase 3 DSAR handoffs against 30-day statutory SLA deadlines "
            "and escalates overdue or <72h at-risk requests."
        ),
        domain="dsar",
    ),
    "schema_hygiene_orphan_sweep": ScheduledTaskSpec(
        task_key="schema_hygiene_orphan_sweep",
        celery_task_name="app.workers.tasks.schema_hygiene_orphan_sweep",
        schedule_cron="30 2 * * *",
        description=(
            "PostgreSQL schema-hygiene and orphan-record sweep: checks connector schema "
            "health and reclaims stale orphaned background jobs."
        ),
        domain="schema_audit",
    ),
    "audit_chain_integrity_verify": ScheduledTaskSpec(
        task_key="audit_chain_integrity_verify",
        celery_task_name="app.workers.tasks.audit_chain_integrity_verify",
        schedule_cron="*/15 * * * *",
        description=(
            "Verifies SHA-256 hash-chain continuity across all audit events and updates "
            "the Prometheus governance_audit_chain_healthy gauge."
        ),
        domain="governance",
    ),
}


def build_celery_app(settings: Settings | None = None) -> Celery:
    """Create and configure the Celery application with Beat schedules."""
    cfg = settings or get_settings()
    app = Celery(
        "ai_data_governance",
        broker=cfg.resolved_celery_broker_url,
        backend=cfg.resolved_celery_result_backend,
        include=["app.workers.tasks"],
    )
    app.conf.update(
        timezone="UTC",
        enable_utc=True,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_always_eager=cfg.celery_task_always_eager,
        task_eager_propagates=True,
        worker_prefetch_multiplier=1,
        beat_schedule={
            "pii-discovery-vault-hygiene": {
                "task": SCHEDULED_TASKS["pii_discovery_vault_hygiene"].celery_task_name,
                "schedule": crontab(minute=0, hour="*/6"),
            },
            "dsar-sla-escalation-check": {
                "task": SCHEDULED_TASKS["dsar_sla_escalation_check"].celery_task_name,
                "schedule": crontab(minute=15),
            },
            "schema-hygiene-orphan-sweep": {
                "task": SCHEDULED_TASKS["schema_hygiene_orphan_sweep"].celery_task_name,
                "schedule": crontab(minute=30, hour=2),
            },
            "audit-chain-integrity-verify": {
                "task": SCHEDULED_TASKS["audit_chain_integrity_verify"].celery_task_name,
                "schedule": crontab(minute="*/15"),
            },
        },
    )
    return app


celery_app = build_celery_app()
