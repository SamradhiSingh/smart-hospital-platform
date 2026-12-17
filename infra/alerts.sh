#!/usr/bin/env bash
# Azure Monitor action group + alert rules (section 7.7) for the Container Apps / Service Bus / App Insights resources.
set -euo pipefail
RG=${1:-rg-smarthospital-dev}
az monitor action-group create -g $RG -n ag-smarthospital --short-name shalerts --action email oncall oncall@yourcompany.example -o none
AG=$(az monitor action-group show -g $RG -n ag-smarthospital --query id -o tsv)
for app in appointment lab emr gateway; do
  az monitor metrics alert create -g $RG -n alert-restarts-$app --scopes $(az containerapp show -g $RG -n $app --query id -o tsv) \
    --condition "total RestartCount > 3" --window-size 15m --evaluation-frequency 5m --severity 2 --action $AG -o none || true
done
SB=$(az servicebus namespace list -g $RG --query [0].id -o tsv)
az monitor metrics alert create -g $RG -n alert-deadletter --scopes $SB --condition "max DeadletteredMessages > 0" --window-size 15m --severity 2 --action $AG -o none || true
APPI=$(az monitor app-insights component show -g $RG -a appi-smarthospital --query id -o tsv)
az monitor scheduled-query create -g $RG -n alert-high-failure-rate --scopes $APPI --severity 2 --action-groups $AG --evaluation-frequency 5m --window-size 5m \
  --condition "count 'Failed' > 0" --condition-query Failed="AppRequests | summarize f=countif(Success==false), t=count() by AppRoleName | where t>20 and todouble(f)/t > 0.05" -o none || true
az monitor scheduled-query create -g $RG -n alert-suspicious-access --scopes $APPI --severity 2 --action-groups $AG --evaluation-frequency 5m --window-size 5m \
  --condition "count 'Denied' > 10" --condition-query Denied="AppTraces | where Message has 'access.denied'" -o none || true
echo "Alerts created. The remaining rules map 1:1 from monitoring/prometheus/alerts.yml (KQL equivalents in monitoring/queries/queries.kql)."
