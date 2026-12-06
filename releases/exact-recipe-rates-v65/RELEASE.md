# Exact recipe rates — v65

- Deployment: 2026-12-06, Alisa / Workshop.
- Previous source commit: `937dc148e9385c8f3e200b29711787e557c5b9b7`.
- Deployed source commit: `c9f14970808f9661f330a647928c6ba9defcf29b`.
- Separate physical procurement units and exact rational consumption rates. Integer legacy recipes retain denominator 1. No permanent prompt additions.
- Display decimal amounts to at most two places; preserve exact ratios where rounding would obscure consumption. Exact internal accounting and integer kopeck valuation are retained.
- Five new dedicated regression tests passed. Four browser cases passed. Two initial seasonal forecast failures were corrected; four addressed regression cases passed. Full matrix was not repeated; Opera was not independently rerun.
- Production: 14 route checks, 4 asset matches, 8 SQLite integrity checks, 4 scoped catalogue normalizations, 17 historical recipe versions preserved, incorrect pending proposal blocked. Material, recipe, chat and financial ledger row counts preserved. Other services unchanged.
- A transient 502 during service startup cleared before the route checks. Final deployment status: PASS.
- Backup: `/opt/podmasterye/backups/exact-recipe-rates-v65-20261206-kkFgP3`.
- Full tested source and patch are retained in the restricted server candidate directory. The patch SHA-256 is `6fa1034427c9ab8d7085c092e1fe23a1b8e1eaea20fd0c3c9e4ebd75af1771f8`. Private accounting data, repair scripts, and customer-derived fixtures are not published in this public release record.
