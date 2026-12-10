# Night Watch: real-time fraud rule engine

## Architecture
`main.py` validation, idempotency, per-night ordering with gap timeout
`compiler.py` English rule -> JSON via LLM; compiled on arrival, cached, number/quote self-check, backup provider
`engine.py` deterministic ledger, holds, freezes, features, rule evaluation (no LLM in the money path)

All state changes run synchronously on one event loop, so concurrent requests cannot double-spend.

## Environment
    LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
    LLM_API_KEY=...
    LLM_MODEL=gemini-3.8-flash
    REASONING_EFFORT=low
    LLM2_BASE_URL, LLM2_API_KEY, LLM2_MODEL   (optional backup)

## Run
    pip install -r requirements.txt
    uvicorn main:app --port 8000 --workers 1
    python test_night0.py Night_Watch_Night_0.json          # real LLM
    python test_night0.py Night_Watch_Night_0.json --stub   # engine only

## Assumption
When several rules match, the strictest decision wins (DECLINE > HOLD > APPROVE) and reason codes come
from the winning rules (set REASONS=all to include every matched rule's reason).
State is in memory: run a single instance and do not restart it during evaluation.
