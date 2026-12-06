# Autonomous Task Threat Model & Governance (Proposed)

Status: **Proposed design** (documentation only). No runtime/policy-code changes in this WP.

## 1. Assets

- Source repositories/worktrees (DEV/allowed only)
- Task definitions, approvals, audit logs, checkpoints, results
- OpenCode local session/control plane
- Controller DB (`opencode_bridge.db`) and logs
- Credentials/tokens/secrets (`.env`, MCP tokens, OpenCode passwords) — must never be exposed
- Public MCP surface (currently read-only canary)

## 2. Trust boundaries

```mermaid
flowchart LR
    U[User] -->|approves/initiates| C[Controller]
    CG[ChatGPT] -->|plans/reviews; no direct privileged exec| C
    C -->|validated local requests| O[OpenCode local API]
    O -->|edits/tests in allowed workspace| R[Allowed DEV repo/worktree]
    X[Public internet / ChatGPT MCP caller] -->|HTTPS+auth| P[Public-read-only MCP]
    P -. denies .-> E[Execution components]
    C -. must not .-> PROD[F&O PROD / unallowed repos]
```

## 3. Existing controls (implemented evidence)

| Control | Evidence |
|---|---|
| Loopback-only MCP/API bind | `mcp_server.py` `MCPServerHTTP.__init__` rejects non-loopback; `controller_api.py` `create_server` same. |
| MCP auth fail-closed for `/mcp` | `MCPServer._auth_ok()` returns false when token missing; handler returns 401. |
| Public mode isolation | `public_mcp_cli.py` requires `PUBLIC_MCP_AUTH_TOKEN`, sets `OPENCODE_SKIP_DOTENV=1` unconditionally, builds server with `orchestrator=None` and no execution components; `MCPServer` rejects public mode with execution components or non-public allowlist. |
| Public allowlist exactness | `PUBLIC_TOOL_DEFINITIONS` only `public_health`, `public_echo_message`; allowlist enforced in `tools/list` and `tools/call`. |
| Public `/health` auth + rate limit + body bound | `mcp_server.py` HTTP handler. |
| Governance/policy checks | `orchestrator.evaluate_governance()` blocks repo/branch mismatch, destructive/credential/production patterns, reuses safety keyword checks. |
| Safety validators | `safety.py` workspace/branch/task checks; `config.py` `SENSITIVE_KEYWORDS`, `DEV_WORKSPACE`, `EXPECTED_BRANCH`. |
| No commit/push in task executor prompt | `TaskController._build_prompt()` instructs no commit/push; governance blocks commit/push patterns by approval. |
| Tests | `tests/test_public_mcp_mode.py` includes allowlist, auth, dotenv isolation, e2e subprocess isolation. |

## 4. Threats and required mitigations

| Threat | Impact | Current mitigation | Required design rule |
|---|---|---|---|
| Prompt injection / ChatGPT text treated as authority | Unauthorized execution | `evaluate_governance()`; approval gate; no direct shell in MCP | Task text is untrusted data; only controller policy + explicit human approval can authorize sensitive actions. |
| Public caller invokes execution tool | Remote code/workspace actions | Public allowlist + no components | Keep exactly 2 public tools; deny-by-default in code and proxy. No public task submission. |
| Token confusion (local vs public) | Privilege bypass | Separate `PUBLIC_MCP_AUTH_TOKEN`; public entrypoint fails closed | Never accept local MCP token in public mode; separate secrets/ports/processes. |
| `.env`/secret leakage | Credential compromise | dotenv skip in public entrypoint; no secret logging | Never log/return tokens/bodies/env values; redact errors; keep `.env` out of task context. |
| Duplicate side effects after retry/crash | Double commit/push/execution | unique execution/delivery constraints; reconcile uncertain submits | Deterministic command IDs/outbox; reconcile-before-resubmit; non-idempotent steps require pause. |
| Stale RUNNING task after crash | Lost or duplicated work | mission recovery exists | Lease/heartbeat + stale recovery decision table. |
| Repo/worktree escape | Wrong repo modified | allowlist + branch checks | Enforce canonical repo/worktree allowlist; deny unknown paths; treat allowlist as guardrail, not sandbox. |
| Destructive git ops | Data loss | governance blocks patterns | Hard deny `reset --hard`, `clean -fd`, force push, delete branch, etc. without explicit human approval boundary. |
| F&O/live system impact | Safety-critical harm | config/safety deny PROD patterns; no F&O integration in controller | Explicit denylist for F&O/prod repos and live-trading actions; never route autonomous tasks there. |
| Quota exhaustion loop | Cost/rate-limit spiral | cooldown/retry primitives | Bounded retries, persisted cooldown, pause-for-user on exhaustion. |
| Log/telemetry leak | Secret exposure | safe logging in MCP/API | Structured redaction; never persist raw auth headers or full secret-bearing payloads. |

## 5. Governance boundaries (policy)

### Always denied (autonomous)
- Public MCP task submission/execution/approval/control.
- F&O PROD or non-allowlisted repositories/worktrees.
- Credential/`.env` reads/exfiltration, secret printing.
- Destructive git operations (`reset --hard`, `clean -fd`, force push, branch delete) unless explicit human-approved emergency path.
- Deployment, release, merge to protected branch, production config changes.
- Firewall/router/DNS/port exposure/tunnel changes.

### Requires explicit human approval
- Any git commit or push.
- PR creation/merge.
- Dependency upgrades with supply-chain risk.
- Actions touching external services or network-exposed surfaces.
- Policy-ambiguous tasks, repo scope expansion, or safety-critical files.

### May be delegated (local-only, allowlisted repo)
- Read-only inspection, tests, lint, local mock/dry-run execution.
- File edits within approved workspace/branch when task is approved by policy.
- Non-destructive local commands needed for verification.

## 6. Public-read-only MCP invariants (must remain)

- Bind loopback only.
- Dedicated `PUBLIC_MCP_AUTH_TOKEN`; fail closed.
- Exactly two tools: `public_health`, `public_echo_message`.
- No orchestrator, no OpenCode adapter, no TaskController, no research executor, no browser/project reader, no observer, no DB.
- No `.env` loading in public entrypoint.
- No task submission/approval/execution/control endpoints.
- Rate limit + body bound + safe logging.

## 7. Audit and evidence requirements (proposed)

For every task transition/command:
- timestamp, actor, task_id, correlation_id, from/to state, reason code
- policy decision and approval reference (if any)
- command idempotency key and result/uncertainty marker
- redacted error class (no secrets)

## 8. Residual risks

- Local allowlist is not an OS sandbox; OpenCode runs with user permissions.
- Prompt injection remains possible; controller must treat model output as untrusted.
- Real execution integration (future) can cause side effects unless outbox/idempotency is complete.
- Public exposure still requires external TLS/proxy/source controls outside app scope.
