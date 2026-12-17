#!/usr/bin/env bash
# Smart Hospital on Azure, end to end (Phase 2 + Phase 10). Re-runnable; creates everything in a new resource group.
#   az login && bash infra/deploy.sh
# NOT run against a real subscription while building this project: expect to fix small things the first time.
set -euo pipefail
RG=${RG:-rg-smarthospital-dev}; LOC=${LOC:-centralindia}; SUF=${SUF:-$RANDOM}; TAG=${TAG:-$(git rev-parse --short HEAD 2>/dev/null || echo latest)}
ACR=acrsmarthosp$SUF; SB=sb-smarthosp$SUF; KV=kv-smarthosp$SUF; PG=pg-smarthosp$SUF; ST=stsmarthosp$SUF; ENVN=cae-smarthospital
SERVICES="identity patient doctor_staff appointment emr lab pharmacy billing bed_ward notification orchestrator"
AGENTS="concierge triage clinical_docs lab_results pharmacy_safety billing_insurance operations"

az group create -n $RG -l $LOC -o none
az acr create -g $RG -n $ACR --sku Basic -o none
az monitor log-analytics workspace create -g $RG -n law-smarthospital -o none
LAW_ID=$(az monitor log-analytics workspace show -g $RG -n law-smarthospital --query customerId -o tsv)
LAW_KEY=$(az monitor log-analytics workspace get-shared-keys -g $RG -n law-smarthospital --query primarySharedKey -o tsv)
az monitor app-insights component create -g $RG -a appi-smarthospital -l $LOC --workspace "$(az monitor log-analytics workspace show -g $RG -n law-smarthospital --query id -o tsv)" -o none
APPI=$(az monitor app-insights component show -g $RG -a appi-smarthospital --query connectionString -o tsv)
az containerapp env create -g $RG -n $ENVN -l $LOC --logs-workspace-id $LAW_ID --logs-workspace-key $LAW_KEY -o none
az servicebus namespace create -g $RG -n $SB --sku Standard -l $LOC -o none
# topics + one subscription per consuming service, filtered by event_type, max delivery 5 -> dead-letter
python3 - "$RG" "$SB" <<'PY'
import subprocess, sys
sys.path.insert(0, ".")
from events.catalog import EVENTS
rg, sb = sys.argv[1], sys.argv[2]
run = lambda c: subprocess.run(c, shell=True, check=False)
subs = {}
for et, (topic, prod, cons, _) in EVENTS.items():
    for c in cons:
        subs.setdefault((topic, c), []).append(et)
for topic in sorted({t for t, _ in subs}):
    run(f"az servicebus topic create -g {rg} --namespace-name {sb} -n {topic} -o none")
for (topic, c), ets in subs.items():
    run(f"az servicebus topic subscription create -g {rg} --namespace-name {sb} --topic-name {topic} -n {c} --max-delivery-count 5 --enable-dead-lettering-on-message-expiration true -o none")
    run(f"az servicebus topic subscription rule delete -g {rg} --namespace-name {sb} --topic-name {topic} --subscription-name {c} -n '$Default' -o none")
    flt = " OR ".join(f"event_type = '{e}'" for e in ets)
    run(f"az servicebus topic subscription rule create -g {rg} --namespace-name {sb} --topic-name {topic} --subscription-name {c} -n by-type --filter-sql-expression \"{flt}\" -o none")
PY
az keyvault create -g $RG -n $KV --enable-rbac-authorization true -o none
az storage account create -g $RG -n $ST --sku Standard_LRS -o none
PG_PASSWORD=$(openssl rand -base64 24)
az postgres flexible-server create -g $RG -n $PG -l $LOC --tier Burstable --sku-name Standard_B1ms --version 16 --admin-user pgadmin --admin-password "$PG_PASSWORD" --public-access None -o none || true
for s in $SERVICES; do az postgres flexible-server db create -g $RG -s $PG -d $s -o none || true; done
az keyvault secret set --vault-name $KV -n pg-password --value "$PG_PASSWORD" -o none
az keyvault secret set --vault-name $KV -n jwt-secret --value "$(openssl rand -hex 32)" -o none
az keyvault secret set --vault-name $KV -n patient-ref-key --value "$(openssl rand -hex 32)" -o none
az keyvault secret set --vault-name $KV -n appinsights-cs --value "$APPI" -o none
# identity: one user-assigned identity per app (least privilege); shown here for the shared roles
az identity create -g $RG -n id-smarthospital -o none
ID=$(az identity show -g $RG -n id-smarthospital --query id -o tsv); PRINCIPAL=$(az identity show -g $RG -n id-smarthospital --query principalId -o tsv)
az role assignment create --assignee $PRINCIPAL --role AcrPull --scope $(az acr show -n $ACR --query id -o tsv) -o none
az role assignment create --assignee $PRINCIPAL --role "Key Vault Secrets User" --scope $(az keyvault show -n $KV --query id -o tsv) -o none
az role assignment create --assignee $PRINCIPAL --role "Azure Service Bus Data Owner" --scope $(az servicebus namespace show -g $RG -n $SB --query id -o tsv) -o none
az role assignment create --assignee $PRINCIPAL --role "Storage Blob Data Contributor" --scope $(az storage account show -g $RG -n $ST --query id -o tsv) -o none

az acr build -r $ACR -t smarthospital:$TAG . -o none
KVURI=https://$KV.vault.azure.net/secrets
COMMON="SERVICEBUS_NAMESPACE=$SB DATA_DIR=/data JWT_SECRET=secretref:jwt PATIENT_REF_HMAC_KEY=secretref:pref APPLICATIONINSIGHTS_CONNECTION_STRING=secretref:appi"
SECRETS="jwt=keyvaultref:$KVURI/jwt-secret,identityref:$ID pref=keyvaultref:$KVURI/patient-ref-key,identityref:$ID appi=keyvaultref:$KVURI/appinsights-cs,identityref:$ID"
URLS=""; for s in $SERVICES agents; do URLS="$URLS ${s^^}_URL=http://${s//_/-}"; done
deploy() { # name app ingress minR maxR extra
  az containerapp create -g $RG -n $1 --environment $ENVN --image $ACR.azurecr.io/smarthospital:$TAG --registry-server $ACR.azurecr.io \
    --registry-identity $ID --user-assigned $ID --target-port 8000 --ingress $3 --min-replicas $4 --max-replicas $5 --cpu 0.5 --memory 1Gi \
    --secrets $SECRETS --env-vars APP=$2 SERVICE_NAME=$1 OTEL_SERVICE_NAME=$1 $COMMON $URLS $6 \
    --scale-rule-name http --scale-rule-type http --scale-rule-http-concurrency 30 -o none
}
for s in $SERVICES; do
  app="services.$s.app:app"; [ $s = orchestrator ] && app="agents.orchestrator:app"
  deploy ${s//_/-} $app internal 1 5 ""
done
for a in $AGENTS; do deploy agent-${a//_/-} agents.host:app internal 0 3 "AGENTS=$a"; done
deploy agents agents.host:app internal 1 3 "AGENTS=concierge,triage,clinical_docs,lab_results,pharmacy_safety,billing_insurance,operations"
deploy gateway services.gateway.app:app external 1 5 ""
GW=$(az containerapp show -g $RG -n gateway --query properties.configuration.ingress.fqdn -o tsv)
echo "Gateway: https://$GW  (put Azure API Management in front: infra/apim-policy.xml)"
bash infra/alerts.sh "$RG"
curl -fsS https://$GW/health && echo " smoke test OK"
