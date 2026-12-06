# Terminal turn lifecycle — v69

- Deployed 2026-12-06 on Workshop / Alisa.
- Base source commit: `2d56042f6d0d7e3af16acdcbdeb8aa5a63b04bf0`.
- Deployed source commit: `be74e81b0109c4eb8ece38771f37718c1cf12d3b`.
- Incident evidence: admitted provider attempt finished with `transport_unknown`, no HTTP status, response ID or terminal usage, elapsed 34.36 seconds. Native dispatch released with no published batch. No live grant. Exact network error was not retained by the existing transport journal.
- Root lifecycle defect: an uncertain financial outcome left the conversation request permanently unconfirmed; the composer retained its request identifier and could not intentionally resend the same text as a new turn. The new terminal projection requires matching owned operation, released dispatch, no native publication, actual attempted call and no live grant. Existing published responses take precedence. No automatic paid retry or financial settlement. Explicit retry restores the original message text and obtains a new ID only on user submission. The original terminal result is durable and idempotent. History does not wait for an ongoing chat turn.
- Acceptance: seven distinct targeted server cases passed; two affected cases rerun after final concurrency refinement and passed. Three Chromium UI cases passed. Actual failed turn closed successfully on an isolated database copy; financial and business rows remained identical, the existing pending 17-entry proposal survived. No paid provider call or real business mutation was performed. Opera and full project regression were not run.
- Production verification: 14 routes, 6 served asset matches, 8 database integrity checks. All financial and relevant business rows exactly preserved. The single unresolved attempt and its reserve are retained for evidence-based reconciliation. Other services unchanged. Temporary 502 responses during service restart cleared. Deployment PASS.
- Backup: `/opt/podmasterye/backups/turn-terminal-lifecycle-v69-20261206-BhpV1a`.
- Patch SHA-256: `10c7692c1749ae545d87263b3f58704cbca6b291ddce2347f93eb6bb7efd9c9e`.
