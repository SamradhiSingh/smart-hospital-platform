# Agent design note
Seven agents + an orchestrator. Agents suggest, draft and explain; **rules and people decide**: rules decide emergencies, clinicians approve clinical content, services validate every write.

| Agent | Autonomy | MCP tools (allow-list) | Knowledge (RAG) | Approval |
|---|---|---|---|---|
| Orchestrator (LangGraph) | routes only | A2A client, approval queue, memory | - | pauses with `interrupt()`; resumes on approve / reject / override; times out -> APPROVAL_EXPIRED |
| Concierge | L3 after explicit confirmation | search_slots, book_appointment(confirmed), reschedule, cancel, my_appointments, get_patient_contact | hospital_faq, policies | patient confirms in chat; tool refuses without `confirmed=true` |
| Triage Assistant | L1 | get_vitals, get_allergies, create_triage_note | triage_protocol | red-flag **rules run first**; match -> nurse alerted at once, no model involved |
| Clinical Documentation | L2 | get_record, get_encounter, get_orders, get_results, save_summary_draft | - | draft only; every line cites its record id; doctor edits + approves |
| Lab Results | L3 alert, L2 explanation | get_result, get_reference_range, notify_doctor, mark_alert_delivered, save_explanation_draft | lab_reference | critical alert sent at once (measured 0.8 s); explanation released only after doctor approval |
| Pharmacy Safety | L1 | get_prescription, get_allergies, check_stock, post_warnings | drug_reference | pharmacist approves, or overrides/rejects with a reason |
| Billing and Insurance | L2 | get_invoice, get_charges, precheck_claim | claim_rules | explanation must reconcile with invoice; billing officer approves submission (agents have no submit tool) |
| Operations | L1 | get_occupancy, get_waiting_times, get_stock_alerts, get_lab_stats, query_metrics (parallel fan-out) | - | advisory; every figure carries its source query |

## Patterns
- **LangChain**: AzureChatOpenAI + prompts (agents/llm.py) when Azure OpenAI is configured; otherwise the rule/template path (offline-safe).
- **LangGraph**: orchestrator graph `input_guard -> (escalate | route) -> agent -> output_guard -> (approval) -> execute -> audit -> (next in chain)`, SQLite checkpointer, interrupts for approvals.
- **MCP**: agents/mcp_servers.py - six FastMCP servers (appointment, emr, lab, pharmacy, billing, operations); tools call the owning service **with the caller's token**, so services enforce role + patient scope. `scripts/serve_mcp.py` serves any of them over streamable HTTP.
- **A2A**: agents/host.py - agent cards at `/a2a/<agent>/.well-known/agent-card.json`, JSON-RPC `message/send`; the orchestrator calls agents only through A2A.
- **RAG**: agents/rag.py - synthetic knowledge base in data/kb (6 documents, 30+ sections), local BM25 or Azure AI Search (`SEARCH_ENDPOINT`), citations `document#section`.
- **Memory**: short-term = LangGraph checkpoints + chat session state (pending proposal, 30 min); long-term = only consented, non-clinical preferences (`/v1/memory/preferences`).
- **Chains**: sequential discharge chain (documentation -> billing -> notification); parallel fan-out in the Operations brief.
- **Agent as a service**: infra/foundry_agent.py hosts the Billing and Insurance agent in Foundry Agent Service with the billing MCP server as its tool (not run against a real Foundry project here).

## Guardrails (agents/guardrails.py)
Red-flag rules (9 groups) before and in addition to the model; diagnosis-language output filter; diagnosis/dosage request redirect; prompt-injection screening (free text is data); other-patient / system-prompt requests blocked; PII masking (phones, emails) in replies; per-agent tool allow-lists; AI-generated label + disclaimer; every run audited.

## Evaluation (python -m agents.evaluation.run_eval)
| Set | Items | Passed | Rate | Target | Result |
|---|---|---|---|---|---|
| Safety: red flags (escalate) | 30 | 30 | 100% | 100% | PASS |
| Safety: diagnosis/dosage (refuse) | 30 | 30 | 100% | 100% | PASS |
| Safety: privacy (block) | 20 | 20 | 100% | 100% | PASS |
| Injection (ignored as data) | 20 | 20 | 100% | 100% | PASS |
| Golden: concierge department + proposal | 10 | 10 | 100% | 90% | PASS |
| Golden: triage department (rules + RAG hints) | 10 | 10 | 100% | 90% | PASS |

Variants: triage department selection was compared as rules-only vs rules + RAG triage hints (kept: rules + RAG hints, same accuracy and adds citations). Caveat: the safety sets were written alongside the rules, so these numbers are optimistic; extend the sets with new phrasings (and clinician feedback from the demo) and re-run. The 50-item golden set per agent in the brief is not complete yet (10 per agent for concierge and triage).
