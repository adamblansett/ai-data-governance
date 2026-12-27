import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.db.models import AuditEvent, BackgroundJob, DsarHandoffDelivery, PiiVaultEntry
from app.handoffs.compliance_dsar import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    build_signed_dsar_headers,
)
from app.workers.tasks import audit_chain_integrity_verify, pii_discovery_vault_hygiene
from tests.conftest import build_test_app

TEST_HANDOFF_SECRET = "test-phase3-dsar-hmac-secret-32bytes-ok"


def _make_dsar_event(
    *,
    delivery_id: str = "deliv-dsar-0001",
    correlation_id: str = "corr-dsar-0001",
    dsar_id: str = "DSAR-202601",
    request_type: str = "access",
    jurisdiction: str = "GDPR",
    initiator_id: str = "compliance-bot",
    identity_verified: bool = True,
    legal_hold: bool = False,
    sla_hours_from_now: float = 240.0,
    approval: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    event: dict[str, Any] = {
        "schema_version": "1.0",
        "event_type": "compliance.dsar.triggered.v1",
        "delivery_id": delivery_id,
        "correlation_id": correlation_id,
        "source_agent": "ai-compliance-auditor",
        "target_agent": "ai-data-governance",
        "occurred_at": now.isoformat().replace("+00:00", "Z"),
        "payload": {
            "dsar_id": dsar_id,
            "subject_id_hash": "sha256_9f86d081884c7d659a2feaa0c55ad015",
            "jurisdiction": jurisdiction,
            "request_type": request_type,
            "initiator_id": initiator_id,
            "sla_due_at": (now + timedelta(hours=sla_hours_from_now))
            .isoformat()
            .replace("+00:00", "Z"),
            "identity_verified": identity_verified,
            "legal_hold": legal_hold,
            "target_datastores": ["postgres-crm", "pii-vault"],
        },
    }
    if approval is not None:
        event["approval"] = approval
    return event


def _encode_and_sign(
    payload: dict[str, Any],
    *,
    secret: str = TEST_HANDOFF_SECRET,
    timestamp: int | None = None,
) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = build_signed_dsar_headers(raw, secret, timestamp=timestamp)
    return raw, headers


@pytest.mark.asyncio
async def test_celery_schedules_and_all_four_scheduled_worker_tasks() -> None:
    app = build_test_app(
        handoff_signing_secret=TEST_HANDOFF_SECRET,
        celery_task_always_eager=True,
    )
    db = app.state.db
    await db.initialize()

    # Seed expired vault token, stale orphaned job, and DSAR deliveries (overdue, at-risk, on-track)
    now = datetime.now(UTC)
    async with db.session_factory() as session:
        session.add_all(
            [
                PiiVaultEntry(
                    token="TOK_EMAIL_EXPIRED1",
                    entity_type="EMAIL",
                    ciphertext="enc-expired",
                    value_hmac="hmac-expired",
                    policy_name="default",
                    expires_at=now - timedelta(hours=2),
                ),
                PiiVaultEntry(
                    token="TOK_EMAIL_ACTIVE01",
                    entity_type="EMAIL",
                    ciphertext="enc-active",
                    value_hmac="hmac-active",
                    policy_name="default",
                    expires_at=now + timedelta(days=30),
                ),
                BackgroundJob(
                    job_type="pii_scan",
                    status="queued",
                    execution_mode="background",
                    created_by="analyst",
                    params_json="{}",
                    created_at=now - timedelta(hours=36),
                ),
                DsarHandoffDelivery(
                    delivery_id="deliv-sla-overdue",
                    correlation_id="corr-sla-overdue",
                    dsar_id="DSAR-10001",
                    subject_id_hash="sha256_aaaaaaaaaaaaaaaaaaaaaaaa",
                    jurisdiction="GDPR",
                    request_type="access",
                    initiator_id="compliance-bot",
                    sla_due_at=now - timedelta(hours=4),
                    identity_verified=True,
                    legal_hold=False,
                    target_datastores_json='["postgres-crm"]',
                    status="accepted",
                    action_taken="dsar_access_dispatched",
                ),
                DsarHandoffDelivery(
                    delivery_id="deliv-sla-atrisk",
                    correlation_id="corr-sla-atrisk",
                    dsar_id="DSAR-10002",
                    subject_id_hash="sha256_bbbbbbbbbbbbbbbbbbbbbbbb",
                    jurisdiction="CCPA",
                    request_type="portability",
                    initiator_id="compliance-bot",
                    sla_due_at=now + timedelta(hours=24),
                    identity_verified=True,
                    legal_hold=False,
                    target_datastores_json='["postgres-crm"]',
                    status="accepted",
                    action_taken="dsar_portability_dispatched",
                ),
                DsarHandoffDelivery(
                    delivery_id="deliv-sla-ontrack",
                    correlation_id="corr-sla-ontrack",
                    dsar_id="DSAR-10003",
                    subject_id_hash="sha256_cccccccccccccccccccccccc",
                    jurisdiction="UK-GDPR",
                    request_type="rectification",
                    initiator_id="compliance-bot",
                    sla_due_at=now + timedelta(days=20),
                    identity_verified=True,
                    legal_hold=False,
                    target_datastores_json='["postgres-crm"]',
                    status="accepted",
                    action_taken="dsar_rectification_dispatched",
                ),
            ]
        )
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        sched_res = await client.get("/api/v1/workers/schedules")
        assert sched_res.status_code == 200
        sched_body = sched_res.json()
        assert sched_body["eager_mode"] is True
        assert sched_body["total_schedules"] == 4
        keys = {item["task_key"] for item in sched_body["schedules"]}
        assert keys == {
            "pii_discovery_vault_hygiene",
            "dsar_sla_escalation_check",
            "schema_hygiene_orphan_sweep",
            "audit_chain_integrity_verify",
        }

        # 1. PII discovery & vault hygiene sweep purges expired entry
        pii_run = await client.post("/api/v1/workers/tasks/pii_discovery_vault_hygiene/run")
        assert pii_run.status_code == 200
        pii_data = pii_run.json()
        assert pii_data["execution_mode"] == "eager"
        assert pii_data["status"] == "succeeded"
        assert pii_data["result"]["expired_tokens_purged"] == 1
        assert pii_data["result"]["vault_tokens_total"] == 1

        # 2. DSAR 30-day SLA escalation check flags overdue + at-risk + on-track
        sla_run = await client.post("/api/v1/workers/tasks/dsar_sla_escalation_check/run")
        assert sla_run.status_code == 200
        sla_result = sla_run.json()["result"]
        assert sla_result["active_dsars_checked"] == 3
        assert sla_result["overdue_count"] == 1
        assert sla_result["at_risk_count"] == 1
        assert sla_result["on_track_count"] == 1

        # 3. Schema hygiene & orphan sweep reclaims stale job
        orphan_run = await client.post("/api/v1/workers/tasks/schema_hygiene_orphan_sweep/run")
        assert orphan_run.status_code == 200
        assert orphan_run.json()["result"]["orphaned_jobs_reclaimed"] == 1

        # 4. SHA-256 audit-chain integrity verification
        audit_run = await client.post("/api/v1/workers/tasks/audit_chain_integrity_verify/run")
        assert audit_run.status_code == 200
        audit_result = audit_run.json()["result"]
        assert audit_result["valid"] is True
        assert audit_result["checked_count"] == 3

        # Unknown task key -> 404
        missing_run = await client.post("/api/v1/workers/tasks/does_not_exist/run")
        assert missing_run.status_code == 404

        # Prometheus metrics reflect worker runs & healthy audit chain
        metrics_res = await client.get("/metrics")
        assert metrics_res.status_code == 200
        text = metrics_res.text
        assert (
            'governance_worker_runs_total{status="succeeded",'
            'task_key="pii_discovery_vault_hygiene"} 1.0'
        ) in text
        assert (
            'governance_worker_runs_total{status="succeeded",'
            'task_key="dsar_sla_escalation_check"} 1.0'
        ) in text
        assert "governance_audit_chain_healthy 1.0" in text


def test_celery_tasks_execute_offline_via_eager_apply(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'celery_eager.db').as_posix()}"

    pii_res = pii_discovery_vault_hygiene.apply(kwargs={"database_url": db_url}).get()
    assert pii_res["task_key"] == "pii_discovery_vault_hygiene"
    assert pii_res["expired_tokens_purged"] == 0

    audit_res = audit_chain_integrity_verify.apply(kwargs={"database_url": db_url}).get()
    assert audit_res["task_key"] == "audit_chain_integrity_verify"
    assert audit_res["valid"] is True
    assert audit_res["checked_count"] == 1


@pytest.mark.asyncio
async def test_signed_dsar_handoff_security_idempotency_hitl_and_metrics() -> None:
    app = build_test_app(
        handoff_signing_secret=TEST_HANDOFF_SECRET,
        handoff_replay_window_seconds=300,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Contract endpoint exposes canonical JSON schema
        contract_res = await client.get("/api/v1/handoffs/contracts/compliance-dsar")
        assert contract_res.status_code == 200
        assert contract_res.json()["properties"]["event_type"]["const"] == (
            "compliance.dsar.triggered.v1"
        )

        # 1. Valid signed non-erasure DSAR handoff -> 200 OK
        access_payload = _make_dsar_event(
            delivery_id="deliv-access-0001",
            correlation_id="corr-access-0001",
            dsar_id="DSAR-202610",
            request_type="access",
            jurisdiction="GDPR",
        )
        raw_access, headers_access = _encode_and_sign(access_payload)
        res_ok = await client.post(
            "/api/v1/handoffs/compliance-dsar",
            content=raw_access,
            headers=headers_access,
        )
        assert res_ok.status_code == 200
        body_ok = res_ok.json()
        assert body_ok["status"] == "accepted"
        assert body_ok["idempotent_replay"] is False
        assert body_ok["action_taken"] == "dsar_access_dispatched"
        assert body_ok["proposal_id"] is not None

        # 2. Duplicate delivery_id idempotency -> 200 OK, idempotent_replay=True, same proposal
        raw_replay, headers_replay = _encode_and_sign(access_payload)
        res_replay = await client.post(
            "/api/v1/handoffs/compliance-dsar",
            content=raw_replay,
            headers=headers_replay,
        )
        assert res_replay.status_code == 200
        body_replay = res_replay.json()
        assert body_replay["idempotent_replay"] is True
        assert body_replay["proposal_id"] == body_ok["proposal_id"]

        # Confirm only 1 delivery row exists in DB
        listed = await client.get("/api/v1/handoffs/compliance-dsar")
        assert listed.status_code == 200
        assert len(listed.json()) == 1

        # 3. Tampered body after signing -> 401 Unauthorized
        tampered_raw = raw_access.replace(b"DSAR-202610", b"DSAR-999999")
        res_tampered = await client.post(
            "/api/v1/handoffs/compliance-dsar",
            content=tampered_raw,
            headers=headers_access,
        )
        assert res_tampered.status_code == 401
        assert res_tampered.json()["detail"]["error"] == "invalid_signature"

        # 4. Missing signature headers -> 401 Unauthorized
        res_missing = await client.post(
            "/api/v1/handoffs/compliance-dsar",
            content=raw_access,
            headers={"Content-Type": "application/json"},
        )
        assert res_missing.status_code == 401

        # 5. Stale timestamp (> 300s outside replay window) -> 401 Unauthorized
        stale_ts = int(time.time()) - 600
        raw_stale, headers_stale = _encode_and_sign(access_payload, timestamp=stale_ts)
        assert headers_stale[TIMESTAMP_HEADER] == str(stale_ts)
        assert headers_stale[SIGNATURE_HEADER].startswith("v1=")
        res_stale = await client.post(
            "/api/v1/handoffs/compliance-dsar",
            content=raw_stale,
            headers=headers_stale,
        )
        assert res_stale.status_code == 401
        assert res_stale.json()["detail"]["error"] == "replay_window_exceeded"

        # 6. Destructive erasure WITHOUT DPO approval -> HTTP 409 Conflict
        erasure_unapproved = _make_dsar_event(
            delivery_id="deliv-erasure-0001",
            correlation_id="corr-erasure-0001",
            dsar_id="DSAR-202620",
            request_type="erasure",
            jurisdiction="GDPR",
        )
        raw_e1, headers_e1 = _encode_and_sign(erasure_unapproved)
        res_e1 = await client.post(
            "/api/v1/handoffs/compliance-dsar",
            content=raw_e1,
            headers=headers_e1,
        )
        assert res_e1.status_code == 409
        e1_detail = res_e1.json()["detail"]
        assert e1_detail["error"] == "hitl_approval_required"
        assert e1_detail["required_role"] == "dpo"
        assert e1_detail["policy_rule"] == "DSAR_ERASURE_DPO_REQUIRED"

        # 7. Destructive erasure with wrong approver_role or SoD violation -> HTTP 409 Conflict
        erasure_bad_role = _make_dsar_event(
            delivery_id="deliv-erasure-0002",
            correlation_id="corr-erasure-0002",
            dsar_id="DSAR-202621",
            request_type="erasure",
            approval={
                "approver_id": "analyst-jane",
                "approver_role": "analyst",
                "approved_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "ticket_id": "SEC-101",
            },
        )
        raw_e2, headers_e2 = _encode_and_sign(erasure_bad_role)
        assert (
            await client.post(
                "/api/v1/handoffs/compliance-dsar", content=raw_e2, headers=headers_e2
            )
        ).status_code == 409

        erasure_sod = _make_dsar_event(
            delivery_id="deliv-erasure-0003",
            correlation_id="corr-erasure-0003",
            dsar_id="DSAR-202622",
            request_type="erasure",
            initiator_id="dpo-alice",
            approval={
                "approver_id": "dpo-alice",
                "approver_role": "dpo",
                "approved_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "ticket_id": "SEC-102",
            },
        )
        raw_e3, headers_e3 = _encode_and_sign(erasure_sod)
        res_sod = await client.post(
            "/api/v1/handoffs/compliance-dsar", content=raw_e3, headers=headers_e3
        )
        assert res_sod.status_code == 409
        assert "Segregation of Duties" in res_sod.json()["detail"]["reason"]

        # 8. Legal-hold active blocks erasure even with valid DPO approval -> HTTP 409 Conflict
        erasure_hold = _make_dsar_event(
            delivery_id="deliv-erasure-hold",
            correlation_id="corr-erasure-hold",
            dsar_id="DSAR-202623",
            request_type="erasure",
            legal_hold=True,
            approval={
                "approver_id": "dpo-claire",
                "approver_role": "dpo",
                "approved_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "ticket_id": "DPO-HOLD-1",
                "rationale": "Attempt erasure under active hold",
            },
        )
        raw_hold, headers_hold = _encode_and_sign(erasure_hold)
        res_hold = await client.post(
            "/api/v1/handoffs/compliance-dsar", content=raw_hold, headers=headers_hold
        )
        assert res_hold.status_code == 409
        assert res_hold.json()["detail"]["error"] == "legal_hold_active"

        # 9. Valid DPO-approved erasure with raw PII in rationale -> 200 OK & PII redacted in audit
        erasure_approved = _make_dsar_event(
            delivery_id="deliv-erasure-approved",
            correlation_id="corr-erasure-0001",
            dsar_id="DSAR-202620",
            request_type="erasure",
            jurisdiction="GDPR",
            initiator_id="compliance-bot",
            legal_hold=False,
            approval={
                "approver_id": "dpo-claire",
                "approver_role": "dpo",
                "approved_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "ticket_id": "DPO-2026-88",
                "rationale": (
                    "Verified subject alice.smith@example.com SSN 123-45-6789 for deletion"
                ),
            },
        )
        raw_e_ok, headers_e_ok = _encode_and_sign(erasure_approved)
        res_e_ok = await client.post(
            "/api/v1/handoffs/compliance-dsar", content=raw_e_ok, headers=headers_e_ok
        )
        assert res_e_ok.status_code == 200
        e_ok_body = res_e_ok.json()
        assert e_ok_body["action_taken"] == "dsar_erasure_dispatched"
        assert e_ok_body["hitl_approved"] is True

        # Audit log must never contain raw email/SSN and SHA-256 chain must be valid
        audit_events = (await client.get("/api/v1/governance/audit?limit=50")).json()
        serialized_audit = json.dumps(audit_events)
        assert "alice.smith@example.com" not in serialized_audit
        assert "123-45-6789" not in serialized_audit
        assert "[REDACTED_EMAIL]" in serialized_audit
        assert "[REDACTED_SSN]" in serialized_audit

        verify_res = (await client.get("/api/v1/governance/audit/verify")).json()
        assert verify_res["valid"] is True
        assert verify_res["checked_count"] >= 8

        # 10. Prometheus /metrics reports HTTP, DSAR intake/409/replay-rejected, and audit health
        metrics_res = await client.get("/metrics")
        assert metrics_res.status_code == 200
        assert "text/plain" in metrics_res.headers["content-type"]
        metrics_text = metrics_res.text
        assert "governance_http_requests_total{" in metrics_text
        assert "governance_http_request_duration_seconds_bucket{" in metrics_text
        assert (
            'governance_dsar_handoffs_total{jurisdiction="GDPR",outcome="accepted",'
            'request_type="access"} 1.0'
        ) in metrics_text
        assert (
            'governance_dsar_handoffs_total{jurisdiction="GDPR",outcome="accepted",'
            'request_type="erasure"} 1.0'
        ) in metrics_text
        assert (
            'governance_dsar_handoffs_total{jurisdiction="GDPR",outcome="idempotent_replay",'
            'request_type="access"} 1.0'
        ) in metrics_text
        assert 'governance_dsar_handoff_conflicts_total{reason="dpo_hitl_required"} 3.0' in (
            metrics_text
        )
        assert 'governance_dsar_handoff_conflicts_total{reason="legal_hold_active"} 1.0' in (
            metrics_text
        )
        assert "governance_dsar_handoff_replay_rejected_total 1.0" in metrics_text
        assert "governance_audit_chain_healthy 1.0" in metrics_text

        # 11. Tampering an audit record flips governance_audit_chain_healthy gauge to 0.0
        async with app.state.db.session_factory() as session:
            first_ev = (
                await session.execute(select(AuditEvent).order_by(AuditEvent.sequence_no.asc()))
            ).scalars().first()
            assert first_ev is not None
            await session.execute(
                update(AuditEvent)
                .where(AuditEvent.id == first_ev.id)
                .values(details_json='{"tampered": true}')
            )
            await session.commit()

        tampered_metrics = (await client.get("/metrics")).text
        assert "governance_audit_chain_healthy 0.0" in tampered_metrics
