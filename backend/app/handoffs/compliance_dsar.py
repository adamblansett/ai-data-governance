"""Signed Phase 3 inter-agent DSAR handoff receiver (compliance-auditor -> data-governance)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import Principal, require_role
from app.core.telemetry import TelemetryRegistry, get_telemetry
from app.db.models import DsarHandoffDelivery, GovernanceProposal
from app.db.session import get_app_settings, get_db_session
from app.governance.service import append_audit_event, create_proposal
from app.pii.detector import detect_in_text

SIGNATURE_HEADER = "X-Workforce-Signature"
TIMESTAMP_HEADER = "X-Workforce-Timestamp"
SIGNATURE_PREFIX = "v1="
DEFAULT_REPLAY_WINDOW_SECONDS = 300

_CONTRACT_FILENAME = "compliance_dsar_triggered.v1.json"
_REPO_CONTRACT_PATH = Path(__file__).resolve().parents[3] / "contracts" / _CONTRACT_FILENAME

_EMBEDDED_CONTRACT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://ai-workforce-platform.dev/contracts/compliance_dsar_triggered.v1.json",
    "title": "Compliance DSAR Triggered Event (v1)",
    "description": (
        "Signed inter-agent handoff contract from ai-compliance-auditor to "
        "ai-data-governance for DSAR fulfillment."
    ),
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "event_type",
        "delivery_id",
        "correlation_id",
        "source_agent",
        "target_agent",
        "occurred_at",
        "payload",
    ],
    "properties": {
        "schema_version": {"const": "1.0"},
        "event_type": {"const": "compliance.dsar.triggered.v1"},
        "delivery_id": {"type": "string", "minLength": 8, "maxLength": 128},
        "correlation_id": {"type": "string", "minLength": 4, "maxLength": 128},
        "source_agent": {"const": "ai-compliance-auditor"},
        "target_agent": {"const": "ai-data-governance"},
        "occurred_at": {"type": "string", "format": "date-time"},
        "approval": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["approver_id", "approver_role", "approved_at", "ticket_id"],
            "properties": {
                "approver_id": {"type": "string", "minLength": 2},
                "approver_role": {"type": "string", "minLength": 2},
                "approved_at": {"type": "string", "format": "date-time"},
                "ticket_id": {"type": "string", "minLength": 3},
                "rationale": {"type": "string"},
            },
        },
        "payload": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "dsar_id",
                "subject_id_hash",
                "jurisdiction",
                "request_type",
                "initiator_id",
                "sla_due_at",
                "target_datastores",
                "identity_verified",
            ],
            "properties": {
                "dsar_id": {"type": "string", "pattern": "^DSAR-[0-9]{4,10}$"},
                "subject_id_hash": {"type": "string", "minLength": 16},
                "jurisdiction": {"type": "string", "enum": ["GDPR", "CCPA", "CPRA", "UK-GDPR"]},
                "request_type": {
                    "type": "string",
                    "enum": ["access", "portability", "rectification", "erasure"],
                },
                "initiator_id": {"type": "string", "minLength": 2},
                "sla_due_at": {"type": "string", "format": "date-time"},
                "identity_verified": {"type": "boolean"},
                "legal_hold": {"type": "boolean"},
                "target_datastores": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string", "minLength": 2},
                },
            },
        },
    },
}


class HandoffSignatureError(ValueError):
    """Base error raised when an inter-agent HMAC signature cannot be verified."""


class HandoffMissingSignatureError(HandoffSignatureError):
    """Raised when required signature or timestamp headers are missing or malformed."""


class HandoffReplayWindowError(HandoffSignatureError):
    """Raised when the signed timestamp falls outside the permitted replay window."""


class HandoffInvalidSignatureError(HandoffSignatureError):
    """Raised when the HMAC-SHA256 digest does not match in constant time."""


def _compute_hmac_digest(raw_body: bytes, secret: str, timestamp: int) -> str:
    if not secret:
        raise ValueError("Handoff signing secret must not be empty.")
    signing_input = f"{timestamp}.".encode() + raw_body
    return hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()


def sign_dsar_handoff(
    raw_body: bytes,
    secret: str,
    timestamp: int | None = None,
) -> tuple[str, str]:
    """Sign raw request bytes using timestamp-bound HMAC-SHA256 (`{timestamp}.{raw_body}`)."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    digest = _compute_hmac_digest(raw_body, secret, ts)
    return str(ts), f"{SIGNATURE_PREFIX}{digest}"


def build_signed_dsar_headers(
    raw_body: bytes,
    secret: str,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Return HTTP headers containing timestamp, HMAC signature, and JSON content type."""
    ts_header, sig_header = sign_dsar_handoff(raw_body, secret, timestamp=timestamp)
    return {
        TIMESTAMP_HEADER: ts_header,
        SIGNATURE_HEADER: sig_header,
        "Content-Type": "application/json",
    }


def verify_dsar_signature(
    raw_body: bytes,
    secret: str,
    timestamp_header: str | None,
    signature_header: str | None,
    *,
    now: int | None = None,
    max_age_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> int:
    """Verify timestamp-bound HMAC-SHA256 signature in constant time with replay window."""
    if not timestamp_header or not signature_header:
        raise HandoffMissingSignatureError(
            f"Missing required headers: {TIMESTAMP_HEADER} and {SIGNATURE_HEADER}."
        )

    try:
        ts = int(timestamp_header.strip())
    except ValueError as exc:
        raise HandoffMissingSignatureError(
            f"Invalid integer timestamp in {TIMESTAMP_HEADER}."
        ) from exc

    current_ts = int(time.time()) if now is None else int(now)
    drift = abs(current_ts - ts)
    if drift > max_age_seconds:
        raise HandoffReplayWindowError(
            f"Timestamp {ts} exceeds the {max_age_seconds}s replay window (drift={drift}s)."
        )

    sig_value = signature_header.strip()
    if not sig_value.startswith(SIGNATURE_PREFIX):
        raise HandoffInvalidSignatureError(
            f"Signature header must start with {SIGNATURE_PREFIX!r}."
        )

    provided_digest = sig_value[len(SIGNATURE_PREFIX) :]
    expected_digest = _compute_hmac_digest(raw_body, secret, ts)
    if not hmac.compare_digest(provided_digest, expected_digest):
        raise HandoffInvalidSignatureError("HMAC-SHA256 signature verification failed.")

    return ts


@lru_cache(maxsize=1)
def load_dsar_contract_schema() -> dict[str, Any]:
    """Load canonical compliance_dsar_triggered.v1.json schema from repo root or fallback."""
    if _REPO_CONTRACT_PATH.is_file():
        data: dict[str, Any] = json.loads(_REPO_CONTRACT_PATH.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(data)
        return data
    Draft202012Validator.check_schema(_EMBEDDED_CONTRACT_SCHEMA)
    return _EMBEDDED_CONTRACT_SCHEMA


@lru_cache(maxsize=1)
def _get_contract_validator() -> Draft202012Validator:
    schema = load_dsar_contract_schema()
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_dsar_contract(payload: Any) -> list[str]:
    """Validate decoded JSON against contracts/compliance_dsar_triggered.v1.json."""
    validator = _get_contract_validator()
    errors = sorted(validator.iter_errors(payload), key=lambda err: list(err.path))
    return [
        f"{'.'.join(str(part) for part in err.path) or '<root>'}: {err.message}"
        for err in errors
    ]


def redact_pii_for_audit(text: str | None) -> str | None:
    """Redact any detected PII spans before persisting freeform text into audit logs."""
    if text is None:
        return None
    spans = detect_in_text(text, include_ner=True)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for span in spans:
        parts.append(text[cursor : span.start])
        parts.append(f"[REDACTED_{span.entity_type}]")
        cursor = span.end
    parts.append(text[cursor:])
    return "".join(parts)


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


class HITLApproval(BaseModel):
    """Human-in-the-Loop DPO approval metadata enforcing Segregation of Duties."""

    model_config = ConfigDict(extra="forbid")

    approver_id: str = Field(..., min_length=2)
    approver_role: str = Field(..., min_length=2)
    approved_at: datetime
    ticket_id: str = Field(..., min_length=3)
    rationale: str | None = None


class ComplianceDSARPayload(BaseModel):
    """Payload for `compliance.dsar.triggered.v1` events."""

    model_config = ConfigDict(extra="forbid")

    dsar_id: str = Field(..., pattern=r"^DSAR-[0-9]{4,10}$")
    subject_id_hash: str = Field(..., min_length=16)
    jurisdiction: Literal["GDPR", "CCPA", "CPRA", "UK-GDPR"]
    request_type: Literal["access", "portability", "rectification", "erasure"]
    initiator_id: str = Field(..., min_length=2)
    sla_due_at: datetime
    identity_verified: bool
    legal_hold: bool = False
    target_datastores: list[str] = Field(..., min_length=1)


class ComplianceDSAREvent(BaseModel):
    """Canonical envelope for `ai-compliance-auditor` -> `ai-data-governance` DSAR handoff."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"]
    event_type: Literal["compliance.dsar.triggered.v1"]
    delivery_id: str = Field(..., min_length=8, max_length=128)
    correlation_id: str = Field(..., min_length=4, max_length=128)
    source_agent: Literal["ai-compliance-auditor"]
    target_agent: Literal["ai-data-governance"]
    occurred_at: datetime
    approval: HITLApproval | None = None
    payload: ComplianceDSARPayload


class ComplianceDSARHandoffResponse(BaseModel):
    """Response payload returned on accepted or idempotently replayed DSAR handoffs."""

    status: Literal["accepted"] = "accepted"
    workflow: Literal["compliance-to-governance"] = "compliance-to-governance"
    delivery_id: str
    correlation_id: str
    dsar_id: str
    source_agent: str
    target_agent: str
    idempotent_replay: bool
    action_taken: str
    proposal_id: str | None = None
    audit_hash: str
    sla_remaining_hours: float
    hitl_approved: bool
    details: dict[str, Any] = Field(default_factory=dict)


class DsarHandoffRecordResponse(BaseModel):
    """Summary of a persisted DSAR handoff delivery."""

    id: str
    delivery_id: str
    correlation_id: str
    dsar_id: str
    jurisdiction: str
    request_type: str
    sla_due_at: datetime
    legal_hold: bool
    status: str
    action_taken: str
    proposal_id: str | None
    approver_id: str | None
    approver_role: str | None
    created_at: datetime


router = APIRouter(prefix="/handoffs", tags=["handoffs"])


@router.get("/contracts/compliance-dsar")
async def get_compliance_dsar_contract() -> dict[str, Any]:
    """Return the canonical Phase 3 DSAR handoff JSON Schema contract."""
    return load_dsar_contract_schema()


@router.get("/compliance-dsar", response_model=list[DsarHandoffRecordResponse])
async def list_compliance_dsar_handoffs(
    _: Principal = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> list[DsarHandoffRecordResponse]:
    """List accepted Phase 3 DSAR handoffs ordered newest first."""
    res = await session.execute(
        select(DsarHandoffDelivery).order_by(DsarHandoffDelivery.created_at.desc()).limit(100)
    )
    rows = list(res.scalars().all())
    return [
        DsarHandoffRecordResponse(
            id=row.id,
            delivery_id=row.delivery_id,
            correlation_id=row.correlation_id,
            dsar_id=row.dsar_id,
            jurisdiction=row.jurisdiction,
            request_type=row.request_type,
            sla_due_at=row.sla_due_at,
            legal_hold=row.legal_hold,
            status=row.status,
            action_taken=row.action_taken,
            proposal_id=row.proposal_id,
            approver_id=row.approver_id,
            approver_role=row.approver_role,
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.post("/compliance-dsar", response_model=ComplianceDSARHandoffResponse)
async def receive_compliance_dsar_handoff(
    request: Request,
    settings: Settings = Depends(get_app_settings),
    telemetry: TelemetryRegistry = Depends(get_telemetry),
    session: AsyncSession = Depends(get_db_session),
) -> ComplianceDSARHandoffResponse:
    """Receive, verify, gate, and audit a signed Phase 3 DSAR handoff event."""
    raw_body = await request.body()
    ts_header = request.headers.get(TIMESTAMP_HEADER)
    sig_header = request.headers.get(SIGNATURE_HEADER)

    # 1. Verify timestamp-bound HMAC-SHA256 signature and 300s replay window.
    try:
        verify_dsar_signature(
            raw_body,
            settings.handoff_signing_secret,
            ts_header,
            sig_header,
            max_age_seconds=settings.handoff_replay_window_seconds,
        )
    except HandoffReplayWindowError as exc:
        telemetry.record_dsar_replay_rejected()
        telemetry.record_dsar_handoff(
            request_type="unknown",
            jurisdiction="unknown",
            outcome="replay_rejected",
        )
        await append_audit_event(
            session,
            domain="handoff",
            action="handoff.dsar.replay_rejected",
            actor="ai-compliance-auditor",
            details={
                "reason": str(exc),
                "body_sha256": hashlib.sha256(raw_body).hexdigest(),
            },
        )
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": "replay_window_exceeded", "reason": str(exc)},
        ) from exc
    except HandoffSignatureError as exc:
        telemetry.record_dsar_signature_rejected()
        telemetry.record_dsar_handoff(
            request_type="unknown",
            jurisdiction="unknown",
            outcome="signature_rejected",
        )
        await append_audit_event(
            session,
            domain="handoff",
            action="handoff.dsar.signature_rejected",
            actor="ai-compliance-auditor",
            details={
                "reason": str(exc),
                "body_sha256": hashlib.sha256(raw_body).hexdigest(),
            },
        )
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": "invalid_signature", "reason": str(exc)},
        ) from exc

    # 2. Decode JSON and validate against canonical contract schema + Pydantic model.
    try:
        parsed: Any = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        telemetry.record_dsar_handoff(
            request_type="unknown",
            jurisdiction="unknown",
            outcome="validation_rejected",
        )
        await append_audit_event(
            session,
            domain="handoff",
            action="handoff.dsar.validation_rejected",
            actor="ai-compliance-auditor",
            details={"reason": "Malformed JSON payload"},
        )
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "invalid_json", "reason": str(exc)},
        ) from exc

    schema_errors = validate_dsar_contract(parsed)
    if schema_errors:
        telemetry.record_dsar_handoff(
            request_type="unknown",
            jurisdiction="unknown",
            outcome="validation_rejected",
        )
        await append_audit_event(
            session,
            domain="handoff",
            action="handoff.dsar.validation_rejected",
            actor="ai-compliance-auditor",
            details={"errors": schema_errors},
        )
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "contract_validation_failed", "errors": schema_errors},
        )

    try:
        event = ComplianceDSAREvent.model_validate(parsed)
    except ValidationError as exc:
        telemetry.record_dsar_handoff(
            request_type="unknown",
            jurisdiction="unknown",
            outcome="validation_rejected",
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "model_validation_failed", "errors": exc.errors()},
        ) from exc

    dsar = event.payload
    due_dt = _normalize_utc(dsar.sla_due_at)
    remaining_hours = round(max(0.0, (due_dt - datetime.now(UTC)).total_seconds()) / 3600.0, 2)
    subject_hash_prefix = f"{dsar.subject_id_hash[:12]}..."
    redacted_rationale = (
        redact_pii_for_audit(event.approval.rationale) if event.approval is not None else None
    )

    # 3. Enforce delivery_id idempotency (prevent duplicate DSAR intake).
    existing_res = await session.execute(
        select(DsarHandoffDelivery).where(DsarHandoffDelivery.delivery_id == event.delivery_id)
    )
    existing = existing_res.scalar_one_or_none()
    if existing is not None:
        replay_audit = await append_audit_event(
            session,
            domain="handoff",
            action="handoff.dsar.idempotent_replay",
            actor=event.source_agent,
            resource_id=existing.dsar_id,
            details={
                "delivery_id": existing.delivery_id,
                "correlation_id": existing.correlation_id,
                "dsar_id": existing.dsar_id,
                "original_audit_hash": existing.audit_event_hash,
                "proposal_id": existing.proposal_id,
            },
        )
        telemetry.record_dsar_handoff(
            request_type=existing.request_type,
            jurisdiction=existing.jurisdiction,
            outcome="idempotent_replay",
        )
        return ComplianceDSARHandoffResponse(
            delivery_id=existing.delivery_id,
            correlation_id=existing.correlation_id,
            dsar_id=existing.dsar_id,
            source_agent=event.source_agent,
            target_agent=event.target_agent,
            idempotent_replay=True,
            action_taken=existing.action_taken,
            proposal_id=existing.proposal_id,
            audit_hash=replay_audit.event_hash,
            sla_remaining_hours=remaining_hours,
            hitl_approved=existing.approver_id is not None,
            details={
                "jurisdiction": existing.jurisdiction,
                "request_type": existing.request_type,
                "legal_hold": existing.legal_hold,
                "subject_id_hash_prefix": subject_hash_prefix,
                "target_datastores": json.loads(existing.target_datastores_json),
            },
        )

    # 4. Enforce legal-hold block on destructive erasure (HTTP 409 Conflict).
    if dsar.legal_hold and dsar.request_type == "erasure":
        reason = (
            f"DSAR erasure request {dsar.dsar_id} ({dsar.jurisdiction}) is blocked by an "
            "active legal hold and cannot be executed until legal counsel lifts the hold."
        )
        audit_ev = await append_audit_event(
            session,
            domain="handoff",
            action="handoff.dsar.legal_hold_blocked",
            actor=event.source_agent,
            resource_id=dsar.dsar_id,
            details={
                "delivery_id": event.delivery_id,
                "correlation_id": event.correlation_id,
                "dsar_id": dsar.dsar_id,
                "jurisdiction": dsar.jurisdiction,
                "request_type": dsar.request_type,
                "subject_id_hash_prefix": subject_hash_prefix,
                "legal_hold": True,
                "policy_rule": "DSAR_LEGAL_HOLD_ERASURE_BLOCKED",
                "approval_rationale": redacted_rationale,
            },
        )
        await session.commit()
        telemetry.record_dsar_conflict("legal_hold_active")
        telemetry.record_dsar_handoff(
            request_type=dsar.request_type,
            jurisdiction=dsar.jurisdiction,
            outcome="legal_hold_conflict_409",
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "legal_hold_active",
                "policy_rule": "DSAR_LEGAL_HOLD_ERASURE_BLOCKED",
                "dsar_id": dsar.dsar_id,
                "delivery_id": event.delivery_id,
                "correlation_id": event.correlation_id,
                "reason": reason,
                "audit_hash": audit_ev.event_hash,
            },
        )

    # 5. Enforce identity verification before DSAR fulfillment (HTTP 409 Conflict).
    if not dsar.identity_verified:
        reason = (
            f"DSAR request {dsar.dsar_id} ({dsar.jurisdiction}) requires verified data-subject "
            "identity before fulfillment."
        )
        audit_ev = await append_audit_event(
            session,
            domain="handoff",
            action="handoff.dsar.identity_unverified",
            actor=event.source_agent,
            resource_id=dsar.dsar_id,
            details={
                "delivery_id": event.delivery_id,
                "correlation_id": event.correlation_id,
                "dsar_id": dsar.dsar_id,
                "jurisdiction": dsar.jurisdiction,
                "request_type": dsar.request_type,
                "subject_id_hash_prefix": subject_hash_prefix,
                "policy_rule": "DSAR_IDENTITY_VERIFICATION_REQUIRED",
            },
        )
        await session.commit()
        telemetry.record_dsar_conflict("identity_unverified")
        telemetry.record_dsar_handoff(
            request_type=dsar.request_type,
            jurisdiction=dsar.jurisdiction,
            outcome="identity_conflict_409",
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "identity_verification_required",
                "policy_rule": "DSAR_IDENTITY_VERIFICATION_REQUIRED",
                "dsar_id": dsar.dsar_id,
                "delivery_id": event.delivery_id,
                "correlation_id": event.correlation_id,
                "reason": reason,
                "audit_hash": audit_ev.event_hash,
            },
        )

    # 6. Enforce HTTP 409 DPO HITL gate + Segregation of Duties on destructive erasure.
    if dsar.request_type == "erasure":
        approval = event.approval
        sod_violation = (
            approval is not None
            and approval.approver_id.strip().lower() == dsar.initiator_id.strip().lower()
        )
        role_mismatch = (
            approval is not None and approval.approver_role.strip().lower() != "dpo"
        )
        if approval is None or sod_violation or role_mismatch:
            if sod_violation and approval is not None:
                reason = (
                    f"Segregation of Duties violation: approver_id '{approval.approver_id}' "
                    f"cannot match initiator '{dsar.initiator_id}' for DSAR erasure {dsar.dsar_id}."
                )
            elif role_mismatch and approval is not None:
                reason = (
                    f"Insufficient approval role '{approval.approver_role}' for DSAR erasure "
                    f"{dsar.dsar_id}; required role 'dpo'."
                )
            else:
                reason = (
                    f"DSAR erasure request {dsar.dsar_id} ({dsar.jurisdiction}) requires "
                    "Data Protection Officer (DPO) HITL approval before irreversible deletion."
                )

            pending_proposal = await create_proposal(
                session,
                domain="dsar",
                action_type="dsar_erasure",
                title=f"DPO HITL Gate: {dsar.dsar_id} ({dsar.jurisdiction}) Erasure",
                summary=(
                    f"Awaiting DPO approval for DSAR erasure {dsar.dsar_id} across "
                    f"{len(dsar.target_datastores)} datastore(s)."
                ),
                risk_level="high",
                payload={
                    "dsar_id": dsar.dsar_id,
                    "delivery_id": event.delivery_id,
                    "correlation_id": event.correlation_id,
                    "jurisdiction": dsar.jurisdiction,
                    "request_type": dsar.request_type,
                    "subject_id_hash_prefix": subject_hash_prefix,
                    "target_datastores": dsar.target_datastores,
                    "sla_due_at": due_dt.isoformat(),
                },
                before_snapshot={"dsar_id": dsar.dsar_id, "status": "hitl_blocked"},
                created_by=dsar.initiator_id,
            )

            audit_ev = await append_audit_event(
                session,
                domain="handoff",
                action="handoff.dsar.hitl_blocked",
                actor=event.source_agent,
                resource_id=dsar.dsar_id,
                details={
                    "delivery_id": event.delivery_id,
                    "correlation_id": event.correlation_id,
                    "dsar_id": dsar.dsar_id,
                    "jurisdiction": dsar.jurisdiction,
                    "request_type": dsar.request_type,
                    "subject_id_hash_prefix": subject_hash_prefix,
                    "required_role": "dpo",
                    "policy_rule": "DSAR_ERASURE_DPO_REQUIRED",
                    "proposal_id": pending_proposal.id,
                    "approval_rationale": redacted_rationale,
                    "reason": reason,
                },
            )
            await session.commit()
            telemetry.record_dsar_conflict("dpo_hitl_required")
            telemetry.record_dsar_handoff(
                request_type=dsar.request_type,
                jurisdiction=dsar.jurisdiction,
                outcome="hitl_conflict_409",
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "hitl_approval_required",
                    "required_role": "dpo",
                    "policy_rule": "DSAR_ERASURE_DPO_REQUIRED",
                    "dsar_id": dsar.dsar_id,
                    "delivery_id": event.delivery_id,
                    "correlation_id": event.correlation_id,
                    "proposal_id": pending_proposal.id,
                    "reason": reason,
                    "audit_hash": audit_ev.event_hash,
                },
            )

    # 7. Accepted intake: create governance record, audit with PII redaction, persist delivery.
    action_taken = f"dsar_{dsar.request_type}_dispatched"
    proposal = GovernanceProposal(
        domain="dsar",
        action_type=f"dsar_{dsar.request_type}",
        title=f"DSAR {dsar.request_type.title()}: {dsar.dsar_id} ({dsar.jurisdiction})",
        summary=(
            f"Signed Phase 3 DSAR handoff {dsar.dsar_id} from {event.source_agent} targeting "
            f"{', '.join(dsar.target_datastores)}."
        ),
        status="approved",
        risk_level="high" if dsar.request_type == "erasure" else "medium",
        payload_json=json.dumps(
            {
                "dsar_id": dsar.dsar_id,
                "delivery_id": event.delivery_id,
                "correlation_id": event.correlation_id,
                "jurisdiction": dsar.jurisdiction,
                "request_type": dsar.request_type,
                "subject_id_hash_prefix": subject_hash_prefix,
                "target_datastores": dsar.target_datastores,
                "sla_due_at": due_dt.isoformat(),
                "legal_hold": dsar.legal_hold,
            },
            default=str,
        ),
        before_snapshot_json=json.dumps({"dsar_id": dsar.dsar_id, "status": "received"}),
        after_snapshot_json=json.dumps({"action_taken": action_taken}),
        created_by=dsar.initiator_id,
        reviewed_by=(
            event.approval.approver_id if event.approval is not None else "autonomous-dsar-policy"
        ),
        review_notes=redacted_rationale,
        reviewed_at=(
            _normalize_utc(event.approval.approved_at)
            if event.approval is not None
            else datetime.now(UTC)
        ),
    )
    session.add(proposal)
    await session.flush()

    audit_details: dict[str, Any] = {
        "delivery_id": event.delivery_id,
        "correlation_id": event.correlation_id,
        "dsar_id": dsar.dsar_id,
        "jurisdiction": dsar.jurisdiction,
        "request_type": dsar.request_type,
        "subject_id_hash_prefix": subject_hash_prefix,
        "target_datastores": dsar.target_datastores,
        "legal_hold": dsar.legal_hold,
        "action_taken": action_taken,
        "proposal_id": proposal.id,
        "sla_due_at": due_dt.isoformat(),
        "hitl_approved": event.approval is not None,
    }
    if event.approval is not None:
        audit_details.update(
            {
                "approved_by": event.approval.approver_id,
                "approver_role": event.approval.approver_role,
                "approval_ticket_id": event.approval.ticket_id,
                "approval_rationale": redacted_rationale,
            }
        )

    audit_ev = await append_audit_event(
        session,
        domain="handoff",
        action="handoff.dsar.accepted",
        actor=event.approval.approver_id if event.approval is not None else event.source_agent,
        resource_id=dsar.dsar_id,
        details=audit_details,
    )

    delivery_row = DsarHandoffDelivery(
        delivery_id=event.delivery_id,
        correlation_id=event.correlation_id,
        dsar_id=dsar.dsar_id,
        subject_id_hash=dsar.subject_id_hash,
        jurisdiction=dsar.jurisdiction,
        request_type=dsar.request_type,
        initiator_id=dsar.initiator_id,
        sla_due_at=due_dt,
        identity_verified=dsar.identity_verified,
        legal_hold=dsar.legal_hold,
        target_datastores_json=json.dumps(dsar.target_datastores),
        status="accepted",
        action_taken=action_taken,
        proposal_id=proposal.id,
        approver_id=event.approval.approver_id if event.approval is not None else None,
        approver_role=event.approval.approver_role if event.approval is not None else None,
        approval_ticket_id=event.approval.ticket_id if event.approval is not None else None,
        audit_event_hash=audit_ev.event_hash,
    )
    session.add(delivery_row)
    await session.flush()

    telemetry.record_dsar_handoff(
        request_type=dsar.request_type,
        jurisdiction=dsar.jurisdiction,
        outcome="accepted",
    )

    return ComplianceDSARHandoffResponse(
        delivery_id=event.delivery_id,
        correlation_id=event.correlation_id,
        dsar_id=dsar.dsar_id,
        source_agent=event.source_agent,
        target_agent=event.target_agent,
        idempotent_replay=False,
        action_taken=action_taken,
        proposal_id=proposal.id,
        audit_hash=audit_ev.event_hash,
        sla_remaining_hours=remaining_hours,
        hitl_approved=event.approval is not None,
        details={
            "jurisdiction": dsar.jurisdiction,
            "request_type": dsar.request_type,
            "legal_hold": dsar.legal_hold,
            "subject_id_hash_prefix": subject_hash_prefix,
            "target_datastores": dsar.target_datastores,
            "approval_rationale_redacted": redacted_rationale,
        },
    )
