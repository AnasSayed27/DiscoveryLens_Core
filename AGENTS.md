# Project Rules
- Stack: Python 3.12, FastAPI (SSE), Pydantic v2, google-genai, Tavily, yfinance, Pytest
- Critical Paths (Vault Gear): core/ (schemas.py, ledger.py, tools.py, llm.py, pipeline.py, app.py)
- Verify Command: `make check`

## Workflow (S → L → B → C) — STRICT PHASE GATES
- **Default on any new slice = Phase L (Lock ONLY):** Output Plan/Assumptions/Top 3 Risks (≤6 bullets), then write **ONLY** `<SCHEMAS_PATH>` and positive+negative tests in `tests/`. **HARD STOP — do NOT write implementation code or edit other files until I run `make lock` and reply `LOCKED — BUILD`.**
- **Phase B (Build — ONLY after I reply `LOCKED — BUILD`):** Implement cleanly until `make check` passes without editing locked paths or dependencies.
- **Fast Gear (ONLY if I start my message with `[FAST]`):** Implement directly, run `make check`, and stop for diff review.

## Hard Rules
1. Never edit `tests/`, `schemas/`, or `Makefile` after `lock-slice` is set without asking.
2. Never add or change dependencies without explicit approval (`ALLOW_DEP_CHANGE=1`).
3. Keep each slice ≤250 changed lines; ask before splitting larger tasks.
4. Never use silent try/catch swallowing, hardcoded secrets, unvalidated input, or floats
for money.
5. Never weaken tests or security checks to make a build pass.
6. If requirements are unclear, STOP and ask—never guess.

## Output Style
- Before major edits: Plan, Assumptions, and Top 3 Risks in ≤6 bullets. No filler.