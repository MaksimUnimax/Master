# Terminal outcomes and active catalogue — v70

- Deployed 2026-12-06 on Workshop / Alisa.
- Base: `be74e81b0109c4eb8ece38771f37718c1cf12d3b`.
- Release: `4ca76d6753501c17471a9e03deddec8a7511d7d9`.
- A terminal chat receipt preserves the actual failure category and HTTP status. Financial denials after an admitted step remain HTTP 402, including same-ID replay and history. A verified provider balance refusal remains HTTP 503. An unadmitted request remains retryable without a paid attempt. Published native replies take precedence. No automatic paid replay or financial settlement.
- The interface renders the terminal refusal in chat with an explicit balance/retry action instead of retaining a blocked request ID. Active catalogue and current-state counts exclude archived records; historical accounting and explicit restoration remain available.
- Acceptance: 12 distinct server tests passed across the initial and addressed runs. One initial fixture error (`input_token_method`) was resolved by enabling the existing native token encoder; three affected tests passed in the targeted rerun. Four Chromium cases passed. Both real financial refusal records and archived catalogue state were verified on an isolated production database copy; finance and business records were identical before and after.
- Production: 14 route checks, 6 served asset matches, 8 database integrity checks. Financial orders, attempts, usage, catalogue, recipes, workers, drafts, costs, source links and mutations exactly preserved. Other services unchanged. Temporary 502 responses during restart cleared.
- The previously unresolved provider attempt and financial hold remain intact pending verified reconciliation. Archived names are not freed for new objects; restoration requires the existing explicit operation. No live paid generation, Opera run or full project regression was performed.
- Backup: `/opt/podmasterye/backups/terminal-outcomes-active-catalog-v70-20261206-BFuh8e`.
- Patch SHA-256: `9f046b15f0d39763ddea84bf870b3eb3cca6e206c8da81784c04a6169d00814e`.
