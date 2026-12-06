# Autonomous Task Lifecycle (Design-Only)

Status: **Proposed design** (no runtime implementation in this WP). Grounded in inspected source at `28fb3d4` (`feat/public-readonly-mcp`).

## 1. Objective / operating model

| Role | Responsibility |
|---|---|
| ChatGPT | Architecture, task planning, acceptance criteria, code review, next-task generation. |
| OpenCode | Repository inspection, implementation, testing, reporting (local execution engine). |
| Automation Controller | Durable orchestration, task state, checkpoints, bounded retries, quota/session exhaustion recovery, resumability. |
| User | Initiates approved workflow; intervenes only at defined authorization/ambiguity boundaries. |

This document defines the target lifecycle. It does **not** authorize remote execution, public task submission, or runtime behavior changes.

## 2. Current capability inventory (implemented, evidence)

| Area | Implemented evidence | Notes |
|---|---|---|
| Mission orchestrator | `src/opencode_bridge/orchestrator.py` (`MissionOrchestrator`, `ingest_message`, `create_task`, `approve_task`, `submit_and_execute`, `resume_pending`, `run_cycle`, `recover`, `pause/resume`, `evaluate_governance`) | Mission-scoped state owner; no autonomous loop in MCP CLI. |
| Mission state machine | `src/opencode_bridge/state_machine.py` (`OrchState`, `_TRANSITIONS`, `recovery_target`, `EXECUTION_IN_FLIGHT`, `WAITING_STATES`, `TERMINAL_STATES`) | Covers mission phases (delivery/reconciliation), not full per-task lifecycle requested here. |
| Legacy task controller | `src/opencode_bridge/controller.py` (`TaskController`, `TaskStatus`, worker loop, submit/approve/cancel/execute) | Has own statuses/worker; **not** used by MCP CLI (`cli.py` builds `MissionOrchestrator`). |
| Task persistence (legacy) | `src/opencode_bridge/db.py` `SCHEMA` (`tasks`, `approvals`, `audit_events`); `models.py` (`TaskRecord`, `TaskStatus`) | Used by legacy `TaskController`. |
| Orchestration persistence (WP-423+) | `src/opencode_bridge/db.py` `ORCH_SCHEMA` (`missions`, `inbound_messages`, `dev_tasks`, `executions`, `deliveries`, `approval_requests`, `provider_state`, `checkpoints`) | Unique constraints: `inbound_messages.message_id`, `dev_tasks(mission_id,originating_message_id)`, `executions.task_id UNIQUE`, `deliveries.originating_execution_id UNIQUE`. |
| Research persistence | `db.py` `RESEARCH_SCHEMA` (`research_tasks` idempotency key unique). | Separate read-only research lane. |
| Contracts/validation | `src/opencode_bridge/contracts.py` (inbound/dev_task/execution/delivery/research validators & constructors) | Bounded fields, explicit schema versions. |
| Governance/policy | `orchestrator.py` `evaluate_governance`, `DESTRUCTIVE_PATTERNS`, `CREDENTIAL_PATTERNS`, `PRODUCTION_PATTERNS`, `COMMIT_PUSH_PATTERNS`; `safety.py`; `policy.py` (`classify_task`) | ChatGPT text never treated as authorization; repo/branch allowlist; sensitive/prod patterns blocked. |
| OpenCode adapter/execution boundary | `opencode_adapter.py` (`OpenCodeAdapter`, `MockOpenCodeAdapter`); `executors.py` (`ExecutionInterface`, `FakeOpenCodeExecutor`, `TaskControllerExecutor`) | Adapter is HTTP client; executor boundary returns structured results. |
| Retry/cooldown | `retry.py` (`RetryPolicy`, `CooldownGate`, `RetryBudget`, `parse_retry_after`) | Bounded backoff/jitter/cooldown primitives exist. |
| Recovery | `orchestrator.recover()` + `state_machine.recovery_target()`; execution persisted before submit; uncertain submit reconciled, not resubmitted. | Mission-level reconciliation exists. |
| MCP local surface | `mcp_server.py` (`TOOL_DEFINITIONS`, `handle_rpc`, `_call_tool`, `MCPServerHTTP`) | Auth fail-closed for MCP; `/health` unauthenticated in local mode. |
| Public read-only MCP isolation | `public_mcp_cli.py`, `mcp_server.py` (`PUBLIC_TOOL_DEFINITIONS`, `public_mode`, `allowed_tool_names`, public health auth, rate limit) | Exactly 2 tools (`public_health`, `public_echo_message`), loopback, dedicated `PUBLIC_MCP_AUTH_TOKEN`, no execution components, no `.env` load. |
| Tests | `tests/test_wp423_*`, `test_wp425_opencode_execution.py`, `test_wp430_mcp_server.py`, `test_public_mcp_mode.py` etc. | E2E public subprocess tests and dotenv isolation tests present. |

## 3. Gaps (current vs target)

| Target need | Current state | Gap |
|---|---|---|
| Durable per-task lifecycle with requested states (RECEIVED/VALIDATING/REJECTED/QUEUED/APPROVED/RUNNING/CHECKPOINTED/RETRY_WAIT/COMPLETED/FAILED/CANCELLED/PAUSED_FOR_USER) | Mission states (`OrchState`) + legacy task statuses + dev_task statuses (`draft/validated/awaiting_approval/ready/running/completed/failed/blocked/cancelled`) | No single canonical per-task state machine matching requested lifecycle; naming/semantics split across legacy and WP-423. |
| Durable task IDs/correlation/ownership | `dev_tasks.task_id`, `originating_message_id`, `mission_id`; inbound has `correlation_id/message_id`; executions/deliveries have IDs. | No explicit task owner/lease/worker-id; correlation is present but not surfaced as one canonical envelope. |
| Idempotency/dedup for submissions | Unique message/task/execution/delivery constraints; research idempotency key. | Good base; needs explicit idempotency key for externally submitted dev tasks and retry-safe command IDs. |
| Approval gate | `approval_requests` + `approve_task` in orchestrator; TaskController approval hash. | Works for governed tasks; needs explicit policy decision record per transition and user-visible pause reason. |
| Bounded retries/backoff | `RetryPolicy`/`CooldownGate` exist; provider cooldown persisted. | No durable per-task retry schedule/state (`RETRY_WAIT`) or next-attempt timestamp; retry logic not a task lifecycle driver. |
| Checkpoints/resume | `checkpoints` table + recovery reconciliation. | Checkpoints are generic JSON blobs; no typed checkpoint schema/version, no step-level resume cursor, no artifact manifest. |
| Crash recovery | `recover()` reconciles in-flight execution; persists execution before submit. | No worker lease/heartbeat; stale RUNNING detection is limited; no automatic requeue policy with bounded attempts. |
| Cancellation/pause semantics | `pause/resume` mission; TaskController cancel; research cancel. | No per-task CANCELLED/PAUSED_FOR_USER lifecycle with safe pre/post-side-effect rules. |
| Audit history | `audit_events` (legacy) and `log_orch_event`; checkpoints/provider_state. | Not a unified append-only task transition log with actor/reason/old/new state. |
| Remote/public execution submission | Public MCP explicitly denies mutating tools. | No public task submission by design; must remain absent. |

## 4. Proposed canonical task lifecycle (target)

### States (proposed)
- `RECEIVED` — request accepted and durably recorded (no execution).
- `VALIDATING` — schema/policy/repo/worktree validation in progress.
- `REJECTED` — invalid or policy-disallowed (terminal).
- `QUEUED` — valid, approved/not-approval-required, eligible for execution.
- `AWAITING_APPROVAL` — valid but requires human approval.
- `APPROVED` — explicit human approval recorded before queueing.
- `RUNNING` — worker lease held; execution step active.
- `CHECKPOINTED` — durable progress recorded; safe to resume/retry.
- `RETRY_WAIT` — retryable failure recorded; next attempt scheduled.
- `PAUSED_FOR_USER` — blocked on human decision/input; no automatic execution.
- `COMPLETED` — objective met and result/evidence persisted (terminal).
- `FAILED` — terminal failure or exhausted retries (terminal).
- `CANCELLED` — explicitly cancelled at safe boundary (terminal).

### Transition rules (proposed)
```mermaid
stateDiagram-v2
    [*] --> RECEIVED
    RECEIVED --> VALIDATING
    VALIDATING --> REJECTED
    VALIDATING --> AWAITING_APPROVAL
    VALIDATING --> QUEUED
    AWAITING_APPROVAL --> APPROVED
    AWAITING_APPROVAL --> REJECTED
    AWAITING_APPROVAL --> CANCELLED
    APPROVED --> QUEUED
    QUEUED --> RUNNING
    QUEUED --> PAUSED_FOR_USER
    QUEUED --> CANCELLED
    RUNNING --> CHECKPOINTED
    RUNNING --> COMPLETED
    RUNNING --> RETRY_WAIT
    RUNNING --> PAUSED_FOR_USER
    RUNNING --> FAILED
    RUNNING --> CANCELLED
    CHECKPOINTED --> QUEUED
    CHECKPOINTED --> RUNNING
    CHECKPOINTED --> PAUSED_FOR_USER
    CHECKPOINTED --> FAILED
    RETRY_WAIT --> QUEUED
    RETRY_WAIT --> PAUSED_FOR_USER
    RETRY_WAIT --> FAILED
    RETRY_WAIT --> CANCELLED
    PAUSED_FOR_USER --> QUEUED
    PAUSED_FOR_USER --> CANCELLED
    PAUSED_FOR_USER --> FAILED
    REJECTED --> [*]
    COMPLETED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

### Invariants
- Persist state transition **before** acknowledging an external side effect when possible; when impossible (uncertain submit), persist `uncertain` + checkpoint and reconcile.
- `COMPLETED` only after result/evidence record is durable.
- No automatic retry for non-idempotent/unknown-side-effect steps.
- Policy denial is `REJECTED` or `PAUSED_FOR_USER`, never “best effort”.
- Public-read-only MCP cannot create or mutate tasks.

## 5. Durable data model (proposed additive)

Do not replace existing tables in place. Add/extend with migration:

- `tasks_v2` (or extend `dev_tasks`) — `task_id` PK, `idempotency_key` UNIQUE, `source`, `correlation_id`, `mission_id`, `owner`, `state`, `priority`, `repo`, `branch`, `worktree`, `requested_by`, `created_at/updated_at`, `approval_state`, `retry_count`, `max_retries`, `next_retry_at`, `lease_owner`, `lease_until`, `cancel_requested`, `pause_reason`, `result_ref`, `error_code`, `error_detail`.
- `task_transitions` — append-only (`task_id`, `from`, `to`, `reason`, `actor`, `metadata_json`, `created_at`).
- `task_checkpoints` — (`task_id`, `step`, `cursor_json`, `idempotency_token`, `artifacts_json`, `created_at`), unique per task+step+token as needed.
- `task_commands` — durable outbox for side-effecting commands (`command_id` UNIQUE, `task_id`, `type`, `payload_json`, `status`, `attempt`, `last_error`).

Use existing unique constraints pattern (`executions.task_id`, `deliveries.originating_execution_id`) for side-effect de-dup.

## 6. Crash/restart semantics (proposed)

1. **Receive/validate**: insert task row + transition in transaction (`RECEIVED`->`VALIDATING`...). If crash before commit, client retries with same idempotency key; no duplicate.
2. **Before side effect**: persist command/checkpoint (`RUNNING` + command `pending` with deterministic command_id).
3. **Side effect uncertain** (timeout/disconnect after submit): mark checkpoint `uncertain`, move to `PAUSED_FOR_USER` or `RETRY_WAIT` only when reconciliation proves safe; never blind resubmit.
4. **After result observed**: persist result/checkpoint, then transition to `COMPLETED`/next step.
5. **Stale RUNNING on startup**: if lease expired and no heartbeat, move to recovery path; consult command/checkpoint/result evidence; reconcile before rerun.
6. **Controller/machine restart**: load non-terminal tasks, rehydrate leases as expired, run recovery decision table (no duplicate side effects).

## 7. Phased implementation plan (independently testable)

| WP | Scope | Tests / acceptance | Risk |
|---|---|---|---|
| WP-ATL-01 | Docs + state-machine contract (this WP) | Docs match inspected code; no runtime diff. | Low |
| WP-ATL-02 | Add additive DB tables (`tasks_v2`/transitions/checkpoints/commands) + migration tests | SQLite migration, uniqueness, backward compat with existing DB. | Medium |
| WP-ATL-03 | Pure task-state transition engine (no OpenCode) | Unit tests for every allowed/denied transition, idempotent duplicate submit. | Low |
| WP-ATL-04 | Local mock executor + durable command outbox | Mock/dry-run runs, crash-between-steps simulation, no duplicate side effect. | Medium |
| WP-ATL-05 | Recovery/retry scheduler (bounded) | Stale lease recovery, RETRY_WAIT backoff, quota/auth pause cases. | Medium |
| WP-ATL-06 | CLI/operator surfaces (local only) | Status/list/cancel/pause/resume; no public MCP changes. | Medium |
| WP-ATL-07 | Real OpenCode adapter integration behind same engine | Reuse existing adapter/executor contracts; reconcile uncertain submit. | High |

## 8. Acceptance criteria — local-only mock/dry-run prototype

- Can submit a local task with idempotency key; duplicate returns same task ID.
- Task moves through `RECEIVED -> VALIDATING -> QUEUED -> RUNNING -> COMPLETED` in mock mode.
- Policy-blocked task becomes `REJECTED`; approval-required task pauses at `AWAITING_APPROVAL`.
- Simulated crash after command persisted but before completion causes recovery to resume/reconcile without duplicate command execution.
- Simulated quota exhaustion moves task to `RETRY_WAIT` or `PAUSED_FOR_USER` with persisted reason and next action.
- All transitions appended to audit log; state query shows current state and last checkpoint.
- No public MCP tool added/changed; public mode still exposes exactly `public_health` and `public_echo_message`.
- No F&O/live execution paths used.

## 9. Recommended smallest safe first implementation milestone

**WP-ATL-02 + WP-ATL-03 (additive schema + pure transition engine), local-only, no OpenCode execution wiring.**
This proves durable state/idempotency/audit semantics without touching public MCP or real execution. Follow with WP-ATL-04 mock outbox before any real OpenCode automation.
