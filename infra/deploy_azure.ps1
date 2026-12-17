# Smart Hospital on Azure - the deployment that was actually run (17 Dec 2026), as one repeatable script.
# Single Container App ("one server"): all 13 services run inside one container (run_local.py), each still its own process
# with its own database. Monitoring: Application Insights + Log Analytics, 6 Azure Workbooks, Azure Monitor alerts.
# Safe to re-run: existing resources are reused, a new image tag gives a new revision.
#
#   az login
#   .\infra\deploy_azure.ps1 -ResourceGroup Clahan -Location swedencentral -Tag v5
#
# Needs only Contributor rights inside an existing resource group (no resource-group creation).
param(
    [string]$ResourceGroup = "Clahan",
    [string]$Location = "swedencentral",
    [string]$Registry = "",                 # empty: reuse the first ACR in the group, or create acrsmarthosp<random>
    [string]$Tag = "v" + (Get-Date -Format "yyyyMMddHHmm"),
    [string]$AppName = "smart-hospital",
    [string]$EnvName = "cae-smarthospital",
    [string]$AppInsightsName = "appi-smarthospital"
)
$ErrorActionPreference = "Stop"
function Step($t) { Write-Host "`n== $t" -ForegroundColor Cyan }

Step "Azure CLI extensions"
az extension add -n containerapp --upgrade --yes --only-show-errors
az extension add -n application-insights --yes --only-show-errors
az extension add -n scheduled-query --yes --only-show-errors

Step "Container registry"
if (-not $Registry) { $Registry = az acr list -g $ResourceGroup --query "[0].name" -o tsv }
if (-not $Registry) {
    $Registry = "acrsmarthosp" + (Get-Random -Maximum 99999)
    az acr create -g $ResourceGroup -n $Registry --sku Basic --admin-enabled true -o none
}
Write-Host "registry: $Registry"

Step "Build the image in Azure (ACR Tasks) - .dockerignore keeps .env and .venv out"
az acr build -r $Registry -t "smart-hospital:$Tag" . --only-show-errors

Step "Container Apps environment (creates a Log Analytics workspace the first time)"
$envId = az containerapp env list -g $ResourceGroup --query "[?name=='$EnvName'].id" -o tsv
if (-not $envId) { az containerapp env create -g $ResourceGroup -n $EnvName -l $Location -o none }
$lawCustomerId = az containerapp env show -g $ResourceGroup -n $EnvName --query properties.appLogsConfiguration.logAnalyticsConfiguration.customerId -o tsv
$lawId = az monitor log-analytics workspace list -g $ResourceGroup --query "[?customerId=='$lawCustomerId'].id | [0]" -o tsv

Step "Application Insights (workspace-based)"
$appiId = az monitor app-insights component show -g $ResourceGroup -a $AppInsightsName --query id -o tsv 2>$null
if (-not $appiId) { az monitor app-insights component create -g $ResourceGroup -a $AppInsightsName -l $Location --workspace $lawId -o none }
$appiConn = az monitor app-insights component show -g $ResourceGroup -a $AppInsightsName --query connectionString -o tsv
$appiId = az monitor app-insights component show -g $ResourceGroup -a $AppInsightsName --query id -o tsv

Step "Container App"
$image = "$Registry.azurecr.io/smart-hospital:$Tag"
$exists = az containerapp list -g $ResourceGroup --query "[?name=='$AppName'].name" -o tsv
if (-not $exists) {
    $pw = az acr credential show -n $Registry --query "passwords[0].value" -o tsv
    $jwt = [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
    az containerapp create -g $ResourceGroup -n $AppName --environment $EnvName --image $image `
        --registry-server "$Registry.azurecr.io" --registry-username $Registry --registry-password $pw `
        --command "python" --args "run_local.py" `
        --secrets "jwt=$jwt" "appi=$appiConn" `
        --env-vars BIND_HOST=0.0.0.0 DATA_DIR=/data LOG_TO_STDOUT=1 JWT_SECRET=secretref:jwt APPLICATIONINSIGHTS_CONNECTION_STRING=secretref:appi `
        --ingress external --target-port 8080 --cpu 2 --memory 4Gi --min-replicas 1 --max-replicas 1 -o none
} else {
    az containerapp secret set -g $ResourceGroup -n $AppName --secrets "appi=$appiConn" -o none
    az containerapp update -g $ResourceGroup -n $AppName --image $image `
        --set-env-vars LOG_TO_STDOUT=1 APPLICATIONINSIGHTS_CONNECTION_STRING=secretref:appi -o none
}
$fqdn = az containerapp show -g $ResourceGroup -n $AppName --query properties.configuration.ingress.fqdn -o tsv

Step "Six Azure Workbooks (section 7.6)"
python scripts/make_workbooks.py
az deployment group create -g $ResourceGroup --template-file infra/workbooks.json --parameters appInsightsName=$AppInsightsName -o none

Step "Azure Monitor alerts (section 7.7)"
$agName = "ag-smarthospital"
if (-not (az monitor action-group list -g $ResourceGroup --query "[?name=='$agName'].id" -o tsv)) {
    az monitor action-group create -g $ResourceGroup -n $agName --short-name shalerts -o none
}
$ag = az monitor action-group show -g $ResourceGroup -n $agName --query id -o tsv
$appId = az containerapp show -g $ResourceGroup -n $AppName --query id -o tsv
$rules = @(
    @{ n = "SuspiciousAccess";     sev = 2; win = "5m";  cond = "count 'Q' > 10"; q = "traces | where message == 'access.denied'" },
    @{ n = "HighFailureRate";      sev = 2; win = "5m";  cond = "count 'Q' > 5";  q = "requests | where toint(resultCode) >= 500" },
    @{ n = "CriticalLabAlertLate"; sev = 1; win = "15m"; cond = "count 'Q' > 0";  q = "traces | where message == 'lab.critical_late'" },
    @{ n = "GuardrailSpike";       sev = 3; win = "15m"; cond = "count 'Q' > 20"; q = "traces | where message == 'guardrail.blocked'" }
)
foreach ($r in $rules) {
    az monitor scheduled-query create -g $ResourceGroup -n $r.n --scopes $appiId --severity $r.sev --action-groups $ag `
        --evaluation-frequency 5m --window-size $r.win --condition $r.cond --condition-query "Q=$($r.q)" -o none
}
az monitor metrics alert create -g $ResourceGroup -n "ContainerRestarts" --scopes $appId --condition "total RestartCount > 3" `
    --window-size 15m --evaluation-frequency 5m --severity 2 --action $ag -o none

Step "Done"
Write-Host "App:      https://$fqdn"
Write-Host "Image:    $image"
Write-Host "Smoke test: `$env:GATEWAY_URL = 'https://$fqdn'; python scripts/run_scenarios.py"
