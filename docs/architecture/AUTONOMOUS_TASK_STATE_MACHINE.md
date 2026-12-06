# Autonomous Task State Machine (Proposed)

Status: **Proposed design** (documentation only). Complements `AUTONOMOUS_TASK_LIFECYCLE.md`.

## 1. Scope

Defines the target **per-task** durable lifecycle for autonomous local development tasks. This is distinct from the existing **mission** state machine (`src/opencode_bridge/state_machine.py`, `OrchState`) which models message/delivery orchestration.

## 2. Existing state machines (implemented)

| Machine | Source | States (actual) | Purpose |
|---|---|---|---|
| Mission orchestration | `src/opencode_bridge/state_machine.py` | `READY, CHATGPT_MESSAGE_DETECTED, MESSAGE_PERSISTED, TASK_VALIDATION, TASK_READY, OPENCODE_SUBMISSION, OPENCODE_EXECUTION, RESULT_PERSISTED, CHATGPT_DELIVERY_PENDING, CHATGPT_DELIVERED, CHATGPT_REVIEW_PENDING, PAUSED, WAITING_FOR_APPROVAL, WAITING_FOR_CHATGPT, WAITING_FOR_OPENCODE, QUOTA_EXHAUSTED, AUTHENTICATION_REQUIRED, EXECUTION_INTERRUPTED, DELIVERY_FAILED, RECONCILIATION_REQUIRED, HUMAN_REVIEW_REQUIRED, COMPLETED, FAILED` | Mission/message flow + delivery/reconciliation. |
| Legacy task controller | `src/opencode_bridge/models.py` `TaskStatus` | `draft, validated, awaiting_approval, queued, running, completed, failed, blocked, cancelled` | Legacy controller worker queue. |
| WP-423 dev task status | `src/opencode_bridge/contracts.py` `TASK_STATUSES` | `draft, validated, awaiting_approval, ready, running, completed, failed, blocked, cancelled` | Orchestrator task records. |
| Execution status | `contracts.py` `EXECUTION_STATUSES` | `pending, submitted, running, completed, failed, interrupted, uncertain, blocked, cancelled` | OpenCode execution records. |

The proposed machine below unifies task lifecycle semantics for future implementation; migration must map existing statuses explicitly.

## 3. Proposed per-task states

| State | Meaning | Terminal | Auto-run allowed |
|---|---|---|---|
| `RECEIVED` | Request durably accepted; identity/idempotency recorded. | No | No |
| `VALIDATING` | Policy/schema/repo/worktree checks running. | No | No |
| `REJECTED` | Invalid or policy disallowed. | Yes | No |
| `QUEUED` | Eligible for execution; waiting for worker/slot. | No | Yes (only by local controller) |
| `AWAITING_APPROVAL` | Requires explicit human approval. | No | No |
| `APPROVED` | Approval recorded; ready to queue. | No | Controller may enqueue |
| `RUNNING` | Active lease held; command/step executing. | No | In progress |
| `CHECKPOINTED` | Durable progress saved; safe resume point. | No | Yes after recovery decision |
| `RETRY_WAIT` | Retryable failure; waiting for bounded backoff window. | No | Yes when due |
| `PAUSED_FOR_USER` | Needs human input/decision/ambiguity resolution. | No | No |
| `COMPLETED` | Accepted result/evidence persisted. | Yes | No |
| `FAILED` | Terminal failure (non-retryable or retries exhausted). | Yes | No |
| `CANCELLED` | Cancelled at safe boundary. | Yes | No |

## 4. Allowed transitions

```mermaid
stateDiagram-v2
    [*] --> RECEIVED
    RECEIVED --> VALIDATING: persisted
    VALIDATING --> REJECTED: invalid/policy_denied
    VALIDATING --> AWAITING_APPROVAL: approval_required
    VALIDATING --> QUEUED: valid_auto_eligible
    AWAITING_APPROVAL --> APPROVED: human_approved
    AWAITING_APPROVAL --> REJECTED: human_rejected/policy
    AWAITING_APPROVAL --> CANCELLED: cancelled
    APPROVED --> QUEUED: enqueued
    QUEUED --> RUNNING: lease_acquired
    QUEUED --> PAUSED_FOR_USER: operator_pause/blocker
    QUEUED --> CANCELLED: cancelled
    RUNNING --> CHECKPOINTED: step_persisted
    RUNNING --> COMPLETED: result_persisted
    RUNNING --> RETRY_WAIT: retryable_failure_bounded
    RUNNING --> PAUSED_FOR_USER: needs_human/quota_auth_ambiguity
    RUNNING --> FAILED: terminal_failure
    RUNNING --> CANCELLED: safe_cancel
    CHECKPOINTED --> QUEUED: resume_ready
    CHECKPOINTED --> RUNNING: resume_step
    CHECKPOINTED --> PAUSED_FOR_USER: manual_pause
    CHECKPOINTED --> FAILED: unrecoverable
    RETRY_WAIT --> QUEUED: backoff_elapsed
    RETRY_WAIT --> PAUSED_FOR_USER: operator_pause/quota
    RETRY_WAIT --> FAILED: retries_exhausted
    RETRY_WAIT --> CANCELLED: cancelled
    PAUSED_FOR_USER --> QUEUED: user_resolved
    PAUSED_FOR_USER --> CANCELLED: cancelled
    PAUSED_FOR_USER --> FAILED: abandoned/unrecoverable
```

Disallowed examples: `REJECTED -> RUNNING`, `COMPLETED -> RUNNING`, `FAILED -> QUEUED` (new task instead), `RECEIVED -> RUNNING` (must validate), `RUNNING -> QUEUED` without checkpoint/recovery rule.

## 5. Transition contract (proposed)

Every transition record must include:
- `task_id`, `idempotency_key`/command id where relevant
- `from_state`, `to_state`
- `reason_code` (machine-readable)
- `actor` (`system|user|controller|recovery`)
- `correlation_id`, `causation_id`
- `timestamp`
- `evidence_json` (bounded; no secrets)

Transition write must be atomic with the task row update (same DB transaction).

## 6. Retry/backoff rules

- Retry only for classified retryable errors (`opencode_rate_limited`, transient disconnect/timeout, uncertain-but-reconciled-safe cases as defined by policy).
- Never auto-retry: policy denial, auth required (unless user reauth completed), context exhaustion without checkpoint strategy, destructive/unknown side effect, duplicate-unsafe command.
- Bounded attempts: `retry_count < max_retries`; compute `next_retry_at` via `RetryPolicy` (`src/opencode_bridge/retry.py`) + jitter; persist `retry_after` when provider supplies it.
- `RETRY_WAIT` -> `QUEUED` only when due and safety preconditions pass.

## 7. Checkpoint/recovery rules

Checkpoint before/around side effects:
- `accepted` (task validated)
- `lease_acquired`
- `command_planned` (deterministic command id)
- `command_submitted` / `uncertain`
- `result_observed`
- `result_persisted`

Recovery decision table:

| Observed persisted state | Evidence | Recovery action |
|---|---|---|
| `RUNNING`, lease expired, no command submitted | no side effect evidence | move to `QUEUED` (or `RETRY_WAIT`) with incremented attempt. |
| `RUNNING`, command submitted, session/result unknown | uncertain submit | reconcile via existing session/result; do **not** resubmit. |
| `RUNNING`, result persisted but task not completed | durable result exists | transition to `COMPLETED`. |
| `RETRY_WAIT`, next_retry_at in future | cooldown/backoff | remain `RETRY_WAIT`. |
| `RETRY_WAIT`, due | budget available | `QUEUED`. |
| `AWAITING_APPROVAL` / `PAUSED_FOR_USER` | no new approval/input | remain paused. |

This extends existing `recovery_target()` semantics (reconcile in-flight execution; never resubmit).

## 8. Idempotency and duplicate safety

- Task creation: unique idempotency key (source + workspace + normalized request + explicit caller key where provided). Existing uniqueness patterns: `inbound_messages.message_id`, `dev_tasks(mission_id,originating_message_id)`, `executions.task_id`, `deliveries.originating_execution_id`, `research_tasks.idempotency_key`.
- Command execution: deterministic `command_id` per task+step+attempt; command outbox row UNIQUE.
- OpenCode submit: persist execution intent/session before/around submit (already done in `MissionOrchestrator.submit_and_execute`); uncertain submit => reconcile.
- Delivery: keep one delivery per execution (already enforced).

## 9. Pause/cancel semantics

- `PAUSED_FOR_USER`: requires `pause_reason`, `required_action`; no worker may execute.
- Cancel allowed from non-terminal states only at safe boundaries. If side effect may be in flight, move to reconciliation/checkpoint first; do not claim cancelled until safe.
- User-initiated pause/cancel is audited with actor identity.

## 10. Migration mapping (proposed)

| Existing | Proposed |
|---|---|
| legacy `draft` / WP423 `draft` | `RECEIVED` or `VALIDATING` depending on persisted validation evidence |
| `validated` / `ready` | `QUEUED` (or `AWAITING_APPROVAL` if approval required) |
| `awaiting_approval` | `AWAITING_APPROVAL` |
| `running` | `RUNNING` (subject to stale-lease recovery) |
| `blocked` | `REJECTED` or `PAUSED_FOR_USER` based on reason code |
| `completed` | `COMPLETED` |
| `failed` | `FAILED` or `RETRY_WAIT` if retry budget remains and error class retryable |
| `cancelled` | `CANCELLED` |

Migration must be additive and reversible at data level (no destructive rewrite of existing rows).
