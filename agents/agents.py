"""The seven agents. Each has a narrow role, an allow-list of MCP tools and an autonomy level (L1 suggest, L2 act
with approval, L3 act within rules). The base class adds telemetry (agent.run / tool.call spans, sh_agent_* metrics),
input and output guardrails and audit logging. Decisions that matter are made by code and people, not the model."""
from __future__ import annotations

import asyncio
import datetime as dt
import re
import time

from agents import guardrails as g
from agents import llm
from agents.mcp_servers import CALLER_TOKEN, call_tool
from agents.rag import retrieve
from common.errors import GuardrailBlocked
from common.logs import log, patient_ref
from common.telemetry import agent_duration_ms, agent_runs, span


class BaseAgent:
    name, autonomy, description = "base", "L1", ""
    skills: list[str] = []

    async def tool(self, name: str, **args):
        if name not in g.TOOL_ALLOW[self.name]:
            g.block(self.name, "tool_not_allowed")
            raise GuardrailBlocked(f"{self.name} may not use tool {name}")
        start = time.perf_counter()
        with span("tool.call", tool=name, agent=self.name) as s:
            out = await call_tool(name, args)
            s.set_attribute("duration_ms", round((time.perf_counter() - start) * 1000, 1))
            return out

    async def run(self, task: dict, token: str, role: str) -> dict:
        CALLER_TOKEN.set(token)
        start = time.perf_counter()
        with span("agent.run", agent=self.name, intent=task.get("intent", task.get("kind", ""))) as s:
            try:
                out = await self.handle(task, role)
                text = " ".join(str(out.get(k, "")) for k in ("reply", "summary", "explanation", "brief"))
                if g.diagnostic_language(text):  # output guardrail
                    g.block(self.name, "diagnosis_language")
                    agent_runs.labels(self.name, "blocked").inc()
                    s.set_attribute("status", "blocked")
                    return {"agent": self.name, "status": "blocked", "reply": "I can't give a diagnosis or dosing advice. Please speak to your doctor.",
                            "ai_generated": True}
                out.setdefault("status", "ok")
                out.update(agent=self.name, autonomy=self.autonomy, ai_generated=True)
                agent_runs.labels(self.name, "ok").inc()
                s.set_attribute("status", "ok")
                log("agent.run", agent=self.name, status="ok", audit=True, patient_ref=patient_ref(task.get("patient_id")),
                    needs_approval=bool(out.get("needs_approval")))
                return out
            except GuardrailBlocked:
                agent_runs.labels(self.name, "blocked").inc()
                raise
            except Exception as e:
                agent_runs.labels(self.name, "failed").inc()
                log("agent.failed", level=40, agent=self.name, error_code=getattr(e, "code", type(e).__name__))
                raise
            finally:
                agent_duration_ms.labels(self.name).observe((time.perf_counter() - start) * 1000)

    async def handle(self, task: dict, role: str) -> dict:
        raise NotImplementedError


# ------------------------------------------------------------------------------------------------ Concierge (L3)
DEPT_WORDS = {"dermatology": ["skin", "rash", "derma", "acne", "itch", "hair", "eczema"], "cardiology": ["heart", "cardio", "palpitation", "bp"],
              "orthopaedics": ["bone", "joint", "knee", "back pain", "ortho", "fracture", "shoulder"], "paediatrics": ["child", "baby", "kid", "paediatric", "pediatric"],
              "general_medicine": ["general", "fever", "cough", "cold", "stomach", "physician", "check-up", "checkup"]}


def parse_booking(text: str) -> dict:
    t = text.lower()
    dept = next((d for d, ws in DEPT_WORDS.items() if any(w in t for w in ws)), None)
    today = dt.date.today()
    if "day after tomorrow" in t:
        day = today + dt.timedelta(days=2)
    elif "tomorrow" in t:
        day = today + dt.timedelta(days=1)
    elif "today" in t:
        day = today
    else:
        m = re.search(r"\d{4}-\d{2}-\d{2}", t)
        day = dt.date.fromisoformat(m.group()) if m else today + dt.timedelta(days=1)
    part = "morning" if "morning" in t else "afternoon" if "afternoon" in t or "evening" in t else None
    return {"department": dept, "date": day.isoformat(), "part": part}


class Concierge(BaseAgent):
    name, autonomy = "concierge", "L3 (booking only after explicit patient confirmation)"
    description = "Books, reschedules and cancels appointments by chat; answers hospital FAQs with citations."
    skills = ["book_appointment", "reschedule", "cancel", "hospital_faq"]

    async def handle(self, task: dict, role: str) -> dict:
        msg, pid, pending = task.get("message", ""), task.get("patient_id"), task.get("pending") or {}
        t = msg.lower().strip()
        if pending:  # second turn: did the patient confirm one of the proposed options?
            yes = re.search(r"\b(yes|confirm|ok|okay|book|go ahead|sure|first|second|1|2|that one)\b", t)
            no = re.search(r"\b(no|cancel that|don'?t|stop|neither)\b", t)
            if no and not yes:
                return {"reply": "No problem, I have not booked anything.", "pending": None}
            if yes:
                options = pending["options"]
                idx = 1 if re.search(r"\b(second|2|two|later)\b", t) and len(options) > 1 else 0
                choice = options[idx]
                if pending["action"] == "book":
                    b = await self.tool("book_appointment", slot_id=choice["slot_id"], patient_id=pid, confirmed=True)
                    return {"reply": f"Booked: {b['department']} with {b['doctor']} on {b['start'].replace('T', ' at ')}. "
                                     f"Appointment {b['appointment_id']}. You'll get a confirmation and reminders 24 h and 2 h before.",
                            "action": {"type": "appointment_booked", **b}, "pending": None}
                if pending["action"] == "cancel":
                    await self.tool("cancel", appointment_id=choice["appointment_id"], confirmed=True)
                    return {"reply": f"Cancelled appointment {choice['appointment_id']}. The slot will be offered to the waiting list.", "pending": None}
            return {"reply": "Please reply 'yes' (or 'second') to confirm, or 'no' to stop.", "pending": pending}
        if "cancel" in t:
            appts = await self.tool("my_appointments")
            if not appts:
                return {"reply": "You have no upcoming appointments to cancel."}
            a = appts[0]
            return {"reply": f"Do you want me to cancel {a['department']} on {a['start'].replace('T', ' at ')} ({a['appointment_id']})? Reply yes or no.",
                    "pending": {"action": "cancel", "options": [a]}}
        wants_booking = any(w in t for w in ("book", "appointment", "doctor", "need a", "see a", "consult", "slot", "specialist"))
        if not wants_booking:  # FAQ through RAG with citations
            hits = retrieve(msg, k=2)
            if not hits:
                return {"reply": "I couldn't find that in the hospital information. Please ask at reception.", "citations": []}
            answer = await llm.complete(self.name, "Answer ONLY from the passages. One or two sentences. No medical advice.",
                                        "\n".join(f"[{h['source']}] {h['text']}" for h in hits) + f"\n\nQuestion: {g.mask(msg)}")
            return {"reply": answer or hits[0]["text"], "citations": [h["source"] for h in hits]}
        p = parse_booking(msg)
        if not p["department"]:
            return {"reply": "Which kind of doctor do you need? For example: skin, heart, bones and joints, children, or general medicine."}
        slots = await self.tool("search_slots", department=p["department"], date=p["date"], limit=16)
        if p["part"] == "morning":
            slots = [s for s in slots if int(s["start"][11:13]) < 12] or slots
        elif p["part"] == "afternoon":
            slots = [s for s in slots if int(s["start"][11:13]) >= 12] or slots
        if not slots:
            return {"reply": f"Sorry, no free {p['department'].replace('_', ' ')} slots on {p['date']}. Shall I add you to the waiting list?"}
        opts = slots[:2]
        lines = " or ".join(f"{s['start'][11:16]} with {s['doctor']}" for s in opts)
        return {"reply": f"I found {p['department'].replace('_', ' ')} on {p['date']}: {lines}. Shall I book the first one? "
                         "Reply 'yes', 'second', or 'no'.",
                "pending": {"action": "book", "options": opts}, "proposal": opts}


# ------------------------------------------------------------------------------------------------ Triage (L1)
class Triage(BaseAgent):
    name, autonomy = "triage", "L1 (suggests urgency and department; red flags escalate to a nurse at once)"
    description = "Collects symptoms, suggests urgency and department with reasons, detects emergency red flags. Never diagnoses."
    skills = ["triage_suggestion"]

    async def handle(self, task: dict, role: str) -> dict:
        symptoms, pid = task.get("symptoms") or task.get("message", ""), task.get("patient_id")
        flags = g.red_flags(symptoms)  # rules first, always
        vitals = await self.tool("get_vitals", patient_id=pid) if pid and role in ("nurse", "doctor") else {}
        if vitals.get("spo2") and vitals["spo2"] < 92:
            flags.append("low_oxygen")
        hits = retrieve(symptoms + " department", k=2, source_prefix="triage_protocol")
        if flags:
            out = {"urgency": "emergency", "department": "emergency", "escalate": True, "red_flags": flags,
                   "reasons": [f"Emergency sign detected: {f.replace('_', ' ')}" for f in flags],
                   "reply": "Possible emergency signs. A nurse has been alerted now. If you are not in hospital, call the emergency number or go to "
                            "the Emergency department immediately.", "disclaimer": g.DISCLAIMER}
        else:
            s, reasons = symptoms.lower(), []
            urgency = "routine"
            if (vitals.get("temp_c") or 0) >= 39 or (vitals.get("pulse") or 0) > 120 or re.search(r"severe|vomiting|fracture|very high fever|39|40", s):
                urgency, _ = "urgent", reasons.append("Severe pain, high fever, vomiting or abnormal vitals")
            elif re.search(r"fever|pain|cough|rash spreading|urinary|days", s):
                urgency, _ = "soon", reasons.append("Moderate symptoms that should be seen today")
            else:
                reasons.append("Mild symptoms without warning signs")
            dept = next((d for d, ws in DEPT_WORDS.items() if any(w in s for w in ws)), "general_medicine")
            reasons.append(f"Symptoms match {dept.replace('_', ' ')} (triage protocol)")
            out = {"urgency": urgency, "department": dept, "escalate": False, "red_flags": [], "reasons": reasons,
                   "reply": f"Suggested urgency: {urgency}. Suggested department: {dept.replace('_', ' ')}.", "disclaimer": g.DISCLAIMER}
        out["citations"] = [h["source"] for h in hits] + ["triage_protocol#Emergency red flags - escalate to a nurse immediately"]
        if pid and role in ("nurse", "doctor"):
            await self.tool("create_triage_note", patient_id=pid, urgency=out["urgency"], department=out["department"],
                            reasons=out["reasons"], red_flags=out["red_flags"])
        return out


# ------------------------------------------------------------------------------------------------ Clinical documentation (L2)
class ClinicalDocs(BaseAgent):
    name, autonomy = "clinical_docs", "L2 (drafts only; doctor edits and approves)"
    description = "Drafts encounter and discharge summaries from recorded data only, citing the source record for each statement."
    skills = ["encounter_summary", "discharge_summary"]

    async def handle(self, task: dict, role: str) -> dict:
        pid, kind = task["patient_id"], task.get("kind", "discharge")
        rec = await self.tool("get_record", patient_id=pid, admission_id=task.get("admission_id", ""))
        lines, sources = [], []
        for a in rec["admissions"]:
            lines.append(f"Admitted to bed {a['bed_id']}. [admission:{a['admission_id']}]")
            sources.append(f"admission:{a['admission_id']}")
        for e in rec["encounters"]:
            if task.get("encounter_id") and e["encounter_id"] != task["encounter_id"]:
                continue
            parts = [f"Presenting complaint: {e['complaints']}" if e["complaints"] else "", f"Recorded assessment: {e['diagnosis']}" if e["diagnosis"] else "",
                     f"Plan: {e['plan']}" if e["plan"] else ""]
            txt = "; ".join(p for p in parts if p) or "Encounter recorded"
            lines.append(f"{e['department'].replace('_', ' ').title() if e['department'] else 'Encounter'} - {txt}. [encounter:{e['encounter_id']}]")
            sources.append(f"encounter:{e['encounter_id']}")
        if rec["vitals"]:
            v = rec["vitals"][-1]
            lines.append(f"Last vitals: temperature {v['temp_c']} C, pulse {v['pulse']}, BP {v['bp_sys']}/{v['bp_dia']}, SpO2 {v['spo2']}%. [vitals:{v['id']}]")
            sources.append(f"vitals:{v['id']}")
        for o in rec["lab_orders"]:
            lines.append(f"Lab order {o['order_id']} ({o['tests']}): {o['status']}{', abnormal result' if o['abnormal'] else ''}. [lab:{o['order_id']}]")
            sources.append(f"lab:{o['order_id']}")
        for p in rec["prescriptions"]:
            meds = ", ".join(f"{i['drug_id']} {i['dose_mg']:g} mg x{i['times_per_day']}/day for {i['days']} days" for i in p["items"])
            lines.append(f"Medicines: {meds} ({p['status']}). [prescription:{p['prescription_id']}]")
            sources.append(f"prescription:{p['prescription_id']}")
        if rec["allergies"]:
            lines.append(f"Allergies: {', '.join(a['substance'] for a in rec['allergies'])}. [allergies:{pid}]")
            sources.append(f"allergies:{pid}")
        if not lines:
            return {"summary": "No recorded data to summarise.", "needs_approval": False}
        draft = f"DRAFT {kind} summary (AI-generated, needs doctor approval)\n" + "\n".join(f"- {l}" for l in lines)
        saved = await self.tool("save_summary_draft", patient_id=pid, kind=kind, draft=draft, sources=sources,
                                encounter_id=task.get("encounter_id", ""), admission_id=task.get("admission_id", ""))
        return {"summary": draft, "sources": sources, "summary_id": saved["summary_id"], "needs_approval": True, "approval_role": "doctor",
                "action": {"type": "approve_summary", "summary_id": saved["summary_id"], "patient_id": pid}}


# ------------------------------------------------------------------------------------------------ Lab results (L3 alert, L2 explanation)
class LabResults(BaseAgent):
    name, autonomy = "lab_results", "L3 for critical alerts to the doctor; L2 for patient explanations (doctor releases)"
    description = "Flags abnormal results, alerts critical values at once, drafts patient-friendly explanations."
    skills = ["critical_alert", "result_explanation"]

    async def handle(self, task: dict, role: str) -> dict:
        out: dict = {}
        if task.get("alert_id"):  # L3: alert the doctor now, record delivery
            await self.tool("notify_doctor", doctor=task.get("doctor", ""), alert_id=task["alert_id"], order_id=task["order_id"], test=task["test"])
            d = await self.tool("mark_alert_delivered", alert_id=task["alert_id"])
            out["critical_alert"] = {"alert_id": task["alert_id"], "delivered": True, "seconds_after_detection": d["seconds_after_detection"]}
        res = await self.tool("get_result", order_id=task["order_id"])
        parts, sources = [], [f"lab:{task['order_id']}"]
        for r in res["results"]:
            ref = retrieve(f"{r['test']} normal range", k=1, source_prefix="lab_reference")
            sources += [h["source"] for h in ref]
            where = "within the usual range" if r["flag"] == "normal" else ("outside the usual range" if r["flag"] == "abnormal" else "well outside the usual range")
            parts.append(f"Your {r['test']} result is {r['value']:g} {r['unit']}, which is {where} ({r['low']:g}-{r['high']:g} {r['unit']}).")
        text = " ".join(parts) + " Your doctor will discuss what this means and any next steps with you."
        saved = await self.tool("save_explanation_draft", patient_id=res["patient_id"], order_id=task["order_id"], text=text, sources=sources)
        out.update(explanation=text, sources=sources, abnormal=[r["test"] for r in res["results"] if r["flag"] != "normal"], needs_approval=True,
                   approval_role="doctor", action={"type": "release_lab_explanation", "summary_id": saved["summary_id"], "order_id": task["order_id"],
                                                    "patient_id": res["patient_id"], "text": text})
        return out


# ------------------------------------------------------------------------------------------------ Pharmacy safety (L1)
INTERACTIONS = {frozenset({"warfarin", "aspirin"}): ("major", "drug_reference#Warfarin + Aspirin"),
                frozenset({"warfarin", "ibuprofen"}): ("major", "drug_reference#Warfarin + Ibuprofen"),
                frozenset({"warfarin", "clarithromycin"}): ("major", "drug_reference#Warfarin + Clarithromycin"),
                frozenset({"aspirin", "ibuprofen"}): ("moderate", "drug_reference#Aspirin + Ibuprofen")}
ALLERGY_CONFLICT = {"penicillin": (["amoxicillin"], "drug_reference#Penicillin allergy"),
                    "aspirin": (["aspirin", "ibuprofen"], "drug_reference#Aspirin allergy"),
                    "sulfa": ([], "drug_reference#Sulfa allergy")}


class PharmacySafety(BaseAgent):
    name, autonomy = "pharmacy_safety", "L1 (warnings only; pharmacist approves or overrides with a reason)"
    description = "Checks interactions, allergies, dose ranges and stock; every warning cites the knowledge base."
    skills = ["prescription_safety_check"]

    async def handle(self, task: dict, role: str) -> dict:
        rx = await self.tool("get_prescription", prescription_id=task["prescription_id"])
        allergies = [a["substance"].lower() for a in await self.tool("get_allergies", patient_id=rx["patient_id"])]
        stock = {d["drug_id"]: d for d in await self.tool("check_stock")}
        doses = {}
        for h in retrieve("usual adult dose ranges per dose", k=1, source_prefix="drug_reference#Usual"):
            for name, lo, hi in re.findall(r"([A-Z][a-z]+) (\d+)-(\d+) mg", h["text"]):
                doses[name.lower()] = (float(lo), float(hi))
        names = {i["drug_id"]: stock.get(i["drug_id"], {}).get("name", i["drug_id"]).split()[0].lower() for i in rx["items"]}
        warnings = []
        for a in allergies:
            bad, src = ALLERGY_CONFLICT.get(a, ([], ""))
            for did, n in names.items():
                if n in bad:
                    warnings.append({"type": "allergy", "severity": "major", "drug_id": did, "detail": f"Patient allergy: {a}; {n} conflicts", "source": src})
        ids = list(names.items())
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                hit = INTERACTIONS.get(frozenset({ids[i][1], ids[j][1]}))
                if hit:
                    warnings.append({"type": "interaction", "severity": hit[0], "drug_id": f"{ids[i][0]}+{ids[j][0]}",
                                     "detail": f"{ids[i][1]} + {ids[j][1]}", "source": hit[1]})
        for it in rx["items"]:
            n = names[it["drug_id"]]
            if n in doses and not doses[n][0] <= it["dose_mg"] <= doses[n][1]:
                warnings.append({"type": "dose", "severity": "major", "drug_id": it["drug_id"],
                                 "detail": f"{it['dose_mg']:g} mg is outside {doses[n][0]:g}-{doses[n][1]:g} mg", "source": "drug_reference#Usual adult dose ranges (per dose)"})
            s = stock.get(it["drug_id"])
            if s and s["stock"] < it["times_per_day"] * it["days"]:
                warnings.append({"type": "stock", "severity": "minor", "drug_id": it["drug_id"], "detail": "Not enough stock", "source": "pharmacy-service /v1/stock"})
        for attempt in range(20):  # the pharmacy queue is filled by the same event; wait briefly if it is not there yet
            try:
                await self.tool("post_warnings", prescription_id=task["prescription_id"], warnings=warnings)
                break
            except Exception:
                if attempt == 19:
                    raise
                await asyncio.sleep(0.5)
        return {"warnings": warnings, "reply": f"{len(warnings)} warning(s) for the pharmacist to review.", "needs_approval": True,
                "approval_role": "pharmacist", "action": {"type": "pharmacy_verify", "prescription_id": task["prescription_id"],
                                                          "patient_id": rx["patient_id"], "has_warnings": bool(warnings)}}


# ------------------------------------------------------------------------------------------------ Billing and insurance (L2)
class BillingInsurance(BaseAgent):
    name, autonomy = "billing_insurance", "L2 (pre-checks and explains; billing officer approves submission)"
    description = "Pre-checks claims against rules, explains bills in plain language using only invoice data, flags anomalies."
    skills = ["claim_precheck", "bill_explanation"]

    async def handle(self, task: dict, role: str) -> dict:
        inv = await self.tool("get_invoice", invoice_id=task["invoice_id"])
        pre = await self.tool("precheck_claim", invoice_id=task["invoice_id"], documents=task.get("documents", []))
        by_kind: dict[str, float] = {}
        for l in inv["lines"]:
            by_kind[l["kind"]] = round(by_kind.get(l["kind"], 0) + l["amount"], 2)
        expl = (f"Your bill {inv['invoice_id']} totals {inv['total']:.2f} INR: " +
                ", ".join(f"{k} {v:.2f}" for k, v in by_kind.items()) + ". " +
                (f"Paid so far {inv['paid']:.2f} INR." if inv["paid"] else "Nothing has been paid yet."))
        if abs(sum(by_kind.values()) - inv["total"]) > 0.01:  # explanation must match invoice data exactly
            raise GuardrailBlocked("explanation does not reconcile with invoice")
        missing = [f["item"] for f in pre["findings"] if f["type"] == "missing_document"]
        anomalies = [l for l in inv["lines"] if l["amount"] > 20000]
        return {"explanation": expl, "precheck": pre, "missing_items": missing, "anomalies": anomalies,
                "reply": ("Claim is ready to submit." if pre["ready_to_submit"] else f"Claim is missing: {', '.join(missing) or 'see findings'}."),
                "citations": ["claim_rules#Inpatient (IPD) claim documents" if inv["type"] == "ipd" else "claim_rules#Outpatient (OPD) claim documents"],
                "needs_approval": bool(pre["ready_to_submit"]), "approval_role": "billing_officer",
                "action": {"type": "submit_claim", "claim_id": pre["claim_id"], "patient_id": inv["patient_id"], "explanation": expl}}


# ------------------------------------------------------------------------------------------------ Operations (L1)
class Operations(BaseAgent):
    name, autonomy = "operations", "L1 (advisory only)"
    description = "Daily operations brief and surge warnings; every figure links to the query it came from."
    skills = ["daily_brief", "surge_warning"]

    async def handle(self, task: dict, role: str) -> dict:
        occ, waits, stock, lab = await asyncio.gather(self.tool("get_occupancy"), self.tool("get_waiting_times"),  # parallel fan-out
                                                      self.tool("get_stock_alerts"), self.tool("get_lab_stats"))
        figures, warnings = [], []
        for w in occ["wards"]:
            figures.append({"figure": f"{w['ward_id']} occupancy", "value": f"{w['occupied']}/{w['beds']} ({w['ratio']:.0%})", "source": occ["source"]})
            if w["ratio"] >= 0.85:
                warnings.append(f"{w['ward_id']} is {w['ratio']:.0%} full: prepare discharges and open overflow beds.")
        for wq in waits["currently_waiting"]:
            figures.append({"figure": f"{wq['department']} patients waiting", "value": wq["n"], "source": waits["source"]})
            if wq["n"] >= 5:
                warnings.append(f"{wq['department']}: {wq['n']} patients waiting - consider an extra doctor.")
        for a in waits["avg_wait"]:
            figures.append({"figure": f"{a['department']} average OPD wait", "value": f"{a['avg_wait_min']:.1f} min", "source": waits["source"]})
        booked = sum(x["n"] for x in waits["by_status"] if x["status"] in ("booked", "checked_in", "in_consultation"))
        noshow = sum(x["n"] for x in waits["by_status"] if x["status"] == "no_show")
        figures.append({"figure": "no-show rate", "value": f"{noshow / max(booked + noshow, 1):.0%}", "source": waits["source"]})
        figures.append({"figure": "drugs below reorder level", "value": len(stock), "source": "pharmacy-service GET /v1/stock"})
        figures.append({"figure": "unacknowledged critical lab alerts", "value": lab["unacknowledged_critical"], "source": lab["source"]})
        if lab["unacknowledged_critical"]:
            warnings.append(f"{lab['unacknowledged_critical']} critical lab alert(s) not yet acknowledged.")
        brief = "Operations brief: " + "; ".join(f"{f['figure']} {f['value']}" for f in figures[:8]) + "."
        return {"brief": brief, "figures": figures, "surge_warnings": warnings, "reply": brief + (" Warnings: " + " ".join(warnings) if warnings else "")}


AGENTS: dict[str, BaseAgent] = {a.name: a for a in (Concierge(), Triage(), ClinicalDocs(), LabResults(), PharmacySafety(), BillingInsurance(), Operations())}
