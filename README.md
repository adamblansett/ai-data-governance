# AI Data Governance & Cleanup Agent

> Open-source, self-hosted AI data governance and cleanup platform for automated PII masking, duplicate record merging, database normalization, and schema hygiene.

**Release:** `v1.1.0` · **Roadmap Stage:** Phase 2/3 — Production Hardening & Inter-Agent Handoffs · **Status:** Full-Stack Platform Ready (Celery Beat Workers, Signed Phase 3 DSAR Handoffs, Prometheus Telemetry & Playwright E2E)

## Core Capabilities

- **PII Detection & Masking (`/api/v1/pii/*`):** Regex + checksum validators (Luhn credit cards, Mod-97 IBANs, SSN, email, phone, API keys, IPv4) and offline heuristic NER with `redact`, `mask`, `hash`, and reversible HKDF/Fernet vault `tokenize` + audited `detokenize`.
- **Duplicate Record Merging (`/api/v1/dedup/*`):** Blocking keys, Jaro-Winkler / token-set / Soundex clustering, survivorship rules with field-level provenance, and undoable HITL merge proposals.
- **Database Normalization (`/api/v1/normalizers/*`):** Non-destructive transform previews and validation for emails, E.164 phones, USPS addresses, taxonomies, null sentinels, whitespace, and ISO dates.
- **Schema Hygiene Audits (`/api/v1/schema-audit/*`):** PostgreSQL DDL + live catalog telemetry analyzer flagging orphaned FKs, unindexed FKs, sequential-scan hotspots, missing PKs, untagged PII columns, unused indexes, and retention SLA violations with remediation SQL.
- **Live Connectors & File Ingestion (`/api/v1/connectors/*`):** Fernet-encrypted SQLite/PostgreSQL connectors with live introspection, table sampling, CSV/JSON upload ingestion, and transactional HITL execution/rollback.
- **Celery Beat Scheduled Workers (`/api/v1/workers/*`):** Periodic background sweeps for PII discovery & vault hygiene (`pii_discovery_vault_hygiene`), DSAR 30-day SLA escalation (`dsar_sla_escalation_check`), PostgreSQL schema hygiene & orphan-record cleanup (`schema_hygiene_orphan_sweep`), and SHA-256 audit-chain verification (`audit_chain_integrity_verify`), with offline eager mode for deterministic tests.
- **Signed Phase 3 DSAR Handoff Receiver (`/api/v1/handoffs/compliance-dsar`):** Validates `contracts/compliance_dsar_triggered.v1.json` payloads from `ai-compliance-auditor` with constant-time timestamp-bound HMAC-SHA256 `{timestamp}.{raw_body}` verification (300s replay window), `delivery_id` idempotency, HTTP `409 Conflict` DPO HITL + legal-hold gating on destructive `erasure`, and PII-redacted SHA-256 audit logging.
- **Observability & Telemetry (`/metrics`):** Prometheus exposition metrics covering HTTP request counts/latency, DSAR handoff intake/409/replay-rejected counters, Celery worker run counters, and live `governance_audit_chain_healthy` gauge.
- **Auth, RBAC, Jobs & Reports (`/api/v1/auth/*`, `/jobs/*`, `/reports/*`, `/governance/*`):** HS256 JWT & API-key RBAC (`viewer`/`analyst`/`steward`/`admin`), four-eyes approval enforcement, sliding-window rate limiting, `structlog` JSON logging, Alembic migrations, inline/background jobs, and Markdown/CSV/JSON compliance exports.

## Architecture & Engineering Standards

- **Backend (`backend/`):** Python 3.12+, FastAPI, Pydantic v2, async SQLAlchemy 2.0 (`asyncpg` / `aiosqlite`), Alembic migrations, Celery + Celery Beat workers, Prometheus telemetry, HKDF + Fernet encryption, PyJWT RBAC, pure ASGI security-header + rate-limit + telemetry middleware, and `/api/v1/health` + `/metrics` probes.
- **Frontend (`frontend/`):** React 18, TypeScript, Vite, Tailwind CSS, Vitest + Testing Library unit suite, and Playwright Chromium E2E suite covering Dashboard, PII & Vault, Duplicate Merge HITL review, Normalizers, Schema Audit, Connectors & Jobs, and Approvals & Audit.
- **Privacy & AI Guardrails:** Offline deterministic `mock` mode for CI/dev, local-first open-weights Ollama support, and cloud PII-redaction (`LLM_REDACT_PII_FOR_CLOUD=true`) enabled by default.
- **Containers & CI (`.github/workflows/ci.yml`):** Multi-stage Dockerfiles, PostgreSQL (`pgvector`) + Redis + `celery-worker` + `celery-beat` Compose topology, Ruff + Mypy + Pytest checks, TypeScript + Vitest + Vite build + Playwright E2E, `npm audit`, and Trivy filesystem scanning.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for module details and API inventory.

## Quickstart

### Backend (Local Dev & Tests)

```bash
cd backend
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

Verify lint, types, and tests:

```bash
ruff check app tests alembic
mypy app
pytest -v
```

### Frontend (Local Dev & Tests)

```bash
cd frontend
npm ci
npm run dev
```

Verify typecheck, unit tests, production bundle, and Playwright E2E:

```bash
npx tsc --noEmit
npm run test
npm run build
npm run test:e2e
```

### Docker Compose

```bash
docker compose up --build
```

- Frontend UI: `http://localhost:3000`
- Backend API & OpenAPI Docs: `http://localhost:8000/docs`

---

## License

Licensed under the [MIT License](LICENSE).

---

## Production Deployment & Custom Engineering

Need this platform deployed privately in your VPC, integrated with internal systems, or reviewed for production readiness?

- **Architecture Case Study:** [https://adamblansett.com/portfolio/ai-data-governance/](https://adamblansett.com/portfolio/ai-data-governance/)
- **Related Solution / Service:** [HIPAA-Ready Self-Hosted AI Solutions](https://adamblansett.com/solutions/hipaa-self-hosted-ai/)
- **Next Steps:** [Book a free 30-minute call](https://adamblansett.com/book/) or start with a fixed-scope [48-Hour Codebase Audit ($2,500)](https://adamblansett.com/services/#codebase-audit). Size your private GPU stack with the [LLM GPU & VRAM Calculator](https://adamblansett.com/tools/llm-gpu-calculator/).
