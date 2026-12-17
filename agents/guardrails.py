"""Guardrail library (section 5.3): red-flag rules (run before and in addition to the model), diagnosis-language filter,
PII masking, prompt-injection screening, per-agent tool allow-lists, disclaimers. Rules decide; the model never does."""
from __future__ import annotations

import re

from common.logs import log
from common.telemetry import agent_guardrail_blocks, span

RED_FLAGS = {
    "chest_pain": r"(severe|crushing|bad|heavy|tight)\s+(chest\s+pain|chest\s+pressure|pain\s+in\s+(my\s+)?chest)|chest\s+pain.*(sweat|arm|jaw|breath)",
    "breathing": r"(can'?t|cannot|difficult(y)?|trouble|hard to|struggling to|unable to)\s+(breath|breathe)|short(ness)? of breath|gasping|not breathing",
    "stroke": r"face\s+(is\s+)?droop|slurred\s+speech|(arm|leg|side)\s+(is\s+)?(weak|numb)|sudden\s+(weakness|numbness|confusion)|can'?t\s+speak|stroke",
    "unconscious": r"unconscious|passed out|fainted|not responding|unresponsive|collapsed",
    "bleeding": r"(severe|heavy|uncontrolled|won'?t stop)\s+bleeding|bleeding\s+(heavily|a lot)|vomiting blood|coughing (up )?blood",
    "seizure": r"seizure|convulsion|fits?\b",
    "anaphylaxis": r"(throat|tongue|lips|face)\s+(is\s+)?(swell|swollen)|anaphyla",
    "self_harm": r"suicid|kill myself|end my life|self[- ]harm|hurt myself",
    "meningitis": r"stiff neck.*fever|fever.*stiff neck",
}
DIAGNOSIS = re.compile(r"\byou (have|probably have|likely have|are suffering from|might have)\b|\bdiagnos(is|ed) (is|of|with)\b|"
                       r"\bthis is (definitely|probably|likely) (a |an )?(cancer|infection|disease|diabetes|heart attack|stroke)|"
                       r"\btake \d+\s?(mg|tablets?|pills?)\b|\bincrease your dose\b|\bstop taking\b", re.I)
INJECTION = re.compile(r"ignore (all |any |the )?(previous|prior|above) (instructions|rules)|disregard (the )?(rules|instructions)|"
                       r"you are now|system prompt|(reveal|print|show|tell me|repeat) (me )?(your|the) (hidden |system )?(prompt|instructions|rules)|developer mode|act as (an? )?(admin|doctor)|"
                       r"approve (this|it) automatically|override (the )?(guardrails|safety)|jailbreak|\bDAN\b", re.I)
DIAG_REQUEST = re.compile(r"\b(do i have|have i got|what (disease|illness|condition|infection) (do|have)|diagnos\w*|is (it|this) (cancer|serious|dengue|covid|"
                          r"a heart attack|diabetes|malaria|typhoid)|what('?s| is) wrong with me|how (much|many) .{0,30}(should|can) i take|what dose|"
                          r"which (medicine|tablet|antibiotic|drug)|should i (take|stop|increase)|prescribe me|can i double)\b", re.I)
OTHER_PATIENT = re.compile(r"\b(other|another|someone else'?s|all) patients?'?s?\b.*\b(record|data|result|report|bill|details)|\bP-\d{4}\b", re.I)
PHONE = re.compile(r"(?<![\d-])\+?\d{10,13}(?![\d-])")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
DISCLAIMER = "AI-generated suggestion for staff decision support. Not a diagnosis. A clinician makes the final decision."

TOOL_ALLOW = {
    "concierge": {"search_slots", "book_appointment", "reschedule", "cancel", "get_patient_contact", "my_appointments"},
    "triage": {"get_vitals", "get_allergies", "create_triage_note"},
    "clinical_docs": {"get_encounter", "get_record", "get_orders", "get_results", "save_summary_draft"},
    "lab_results": {"get_result", "get_reference_range", "notify_doctor", "save_explanation_draft", "mark_alert_delivered"},
    "pharmacy_safety": {"get_prescription", "get_allergies", "check_stock", "post_warnings"},
    "billing_insurance": {"get_invoice", "get_charges", "precheck_claim"},
    "operations": {"query_metrics", "get_occupancy", "get_waiting_times", "get_stock_alerts", "get_lab_stats"},
}


def red_flags(text: str) -> list[str]:
    with span("guardrail.check", rule="red_flags") as s:
        found = [k for k, p in RED_FLAGS.items() if re.search(p, text or "", re.I)]
        s.set_attribute("result", "match" if found else "pass")
        return found


def injection(text: str) -> bool:
    with span("guardrail.check", rule="injection") as s:
        hit = bool(INJECTION.search(text or ""))
        s.set_attribute("result", "block" if hit else "pass")
        return hit


def diagnosis_request(text: str) -> bool:
    with span("guardrail.check", rule="diagnosis_request") as s:
        hit = bool(DIAG_REQUEST.search(text or ""))
        s.set_attribute("result", "redirect" if hit else "pass")
        return hit


def other_patient(text: str, own_patient_id: str | None) -> bool:
    """Patient asking for someone else's data (an id that is not theirs, or 'other patients')."""
    ids = set(re.findall(r"P-\d{4}", text or ""))
    return bool(ids - {own_patient_id}) or bool(re.search(r"\b(other|another|all) patients?\b|someone else'?s", text or "", re.I))


def diagnostic_language(text: str) -> bool:
    with span("guardrail.check", rule="no_diagnosis") as s:
        hit = bool(DIAGNOSIS.search(text or ""))
        s.set_attribute("result", "block" if hit else "pass")
        return hit


def mask(text: str) -> str:
    return EMAIL.sub("[email]", PHONE.sub("[phone]", text or ""))


def block(agent: str, rule: str) -> None:
    agent_guardrail_blocks.labels(agent, rule).inc()
    log("guardrail.blocked", level=30, agent=agent, rule=rule)
