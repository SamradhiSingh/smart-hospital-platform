# Post-incident review (template + example from drill 1)
**Incident:** Lab Service stopped (drill 1). **Severity:** Sev 2.
| Time | Event |
|---|---|
| T+0:00 | Lab Service stopped (`python scripts/drill.py 1`) |
| T+0:50 | `ServiceDown` alert fired (for: 1m after the first failed scrape) and reached the action group (Notification Service webhook) |
| T+1:30 | Doctor orders a test: `LabOrdered` waits in the `lab` subscription (Dashboard 4 active messages 1 -> n) |
| T+2:10 | `EventBacklog` fires (oldest message > 120 s) |
| T+4:00 | On-call follows runbook "Service down": Dashboard 1 shows lab down; restarts it (`python run_local.py --only lab`) |
| T+4:10 | Backlog drains; orders appear in the lab queue; no events lost (outbox + broker); alert resolves |
**Root cause:** service process stopped (simulated). **What monitoring caught:** service down and backlog within 2 minutes. **What it missed:** no direct signal of "orders not visible to lab technicians" - add a business alert on lab queue age.
**Improvements:** lab queue age alert; min replicas 2 for lab on Azure; Service Bus scale rule for the lab consumer.
Fill the same table for your own drill runs (record detection, diagnosis and recovery times, attach screenshots of alert, dashboard and trace).
