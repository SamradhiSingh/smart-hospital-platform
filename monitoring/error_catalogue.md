# Error catalogue (section 7.9)
Every error response is `{"error": {"code", "message", "correlation_id"}}`; the code is also set on the active span (`error_code`) and in the log line.

| Code | HTTP | Example cause | Retry? | Alert? |
|---|---|---|---|---|
| DEP_TIMEOUT / DEP_UNAVAILABLE | 504 / 503 | downstream slow or down; circuit open | yes, backoff (idempotent calls), circuit breaker | HighFailureRate if sustained |
| DB_ERROR / DB_CONFLICT | 500 / 409 | connection failure; same slot booked concurrently | connection yes; conflict no (409) | DatabasePressure if sustained |
| EVENT_PUBLISH_FAILED / EVENT_DEAD_LETTER | - | broker unavailable; poison message | yes, then dead-letter | DeadLetterMessages |
| AUTH_INVALID / AUTH_FORBIDDEN | 401 / 403 | bad/expired token; role lacks permission | no | SuspiciousAccess on spike |
| VALIDATION_ERROR | 422 | invalid input | no | no |
| LLM_RATE_LIMIT / LLM_TIMEOUT | - | Azure OpenAI 429 / slow | yes, backoff (client) then rule fallback | LLMThrottling |
| GUARDRAIL_BLOCKED | 422 | safety rule stopped an output or action | no | GuardrailSpike |
| APPROVAL_EXPIRED | 410 | human did not approve in time | escalate | (failed_work) |
| CONFIG_ERROR | 500 | missing setting or secret | no | yes (critical) |
| Domain codes | 409 | DUPLICATE_PATIENT, SLOT_UNAVAILABLE, INVALID_STATE, NO_BED, OUT_OF_STOCK | no | no |
