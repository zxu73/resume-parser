#!/usr/bin/env bash
#
# Deploy BetterCV to Azure App Service as a Python app (no container, no registry).
#
#   ./deploy/azure-deploy-code.sh
#
# Why not the container path: `az acr build` needs ACR Tasks, which Azure blocks on
# free and student subscriptions ("TasksOperationsNotAllowed"), and building
# locally would mean a Docker install plus a cross-architecture build on Apple
# Silicon. Deploying source sidesteps both, and drops the registry cost as well.
#
# Re-running redeploys in place. Override any of these:
#   APP_NAME=... RESOURCE_GROUP=... LOCATION=... ./deploy/azure-deploy-code.sh

set -euo pipefail

APP_NAME="${APP_NAME:-bettercv-2a86}"
RESOURCE_GROUP="${RESOURCE_GROUP:-${APP_NAME}-rg}"
# Student subscriptions carry an "Allowed resource deployment regions" policy and
# eastus is usually not on it. Check yours with:
#   az policy assignment list --query "[0].parameters.listOfAllowedLocations.value"
LOCATION="${LOCATION:-westus3}"
PLAN_NAME="${PLAN_NAME:-${APP_NAME}-plan}"
# B1 is the cheapest tier offering Always On. The free F1 tier unloads the app
# after ~20 minutes idle, so the next visitor pays a cold start.
PLAN_SKU="${PLAN_SKU:-B1}"
PYTHON_VERSION="${PYTHON_VERSION:-3.11}"

# Uploads live under /home, the only App Service path that is persistent and
# shared across instances. /upload-resume and /download-modified-docx are separate
# requests, so anywhere else means "Document not found" after a restart.
STORE_DIR="${STORE_DIR:-/home/data/resume_parser_files}"
STORE_TTL_HOURS="${STORE_TTL_HOURS:-24}"
REASONING_MODEL="${REASONING_MODEL:-gpt-4o-mini}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

command -v az >/dev/null || die "Azure CLI not found"
az account show >/dev/null 2>&1 || die "Not signed in. Run: az login"
command -v npm >/dev/null || die "npm not found — needed to build the frontend"

if [[ -z "${OPENAI_API_KEY:-}" && -f "$REPO_ROOT/backend/.env" ]]; then
  # Parse the way python-dotenv does. A naive `cut -d= -f2-` also swallows any
  # trailing `# comment`, which then travels to Azure as part of the key and
  # fails far away as an ascii-encode error on the Authorization header.
  OPENAI_API_KEY="$(python3 - "$REPO_ROOT/backend/.env" <<'PYEOF'
import re, sys
for line in open(sys.argv[1], encoding="utf-8"):
    line = line.strip()
    if not line.startswith("OPENAI_API_KEY="):
        continue
    val = line.split("=", 1)[1].strip()
    if val[:1] in ("'", '"') and val[-1:] == val[:1]:
        val = val[1:-1]
    else:
        val = re.split(r"\s+#", val)[0].strip()
    print(val)
    break
PYEOF
)"
fi
[[ -n "${OPENAI_API_KEY:-}" ]] || die "OPENAI_API_KEY is not set (export it, or put it in backend/.env)"
# The key rides in an HTTP header, which must be ascii. A stray character here
# surfaces only at request time, deep inside the OpenAI client.
LC_ALL=C grep -q '[^[:print:]]\|[^ -~]' <<<"$OPENAI_API_KEY" && \
  die "OPENAI_API_KEY contains a non-ASCII character — check backend/.env for a smart quote or dash"

say "Subscription : $(az account show --query name -o tsv)"
echo "    App        : $APP_NAME"
echo "    Group      : $RESOURCE_GROUP  ($LOCATION)"

say "Resource providers"
for ns in Microsoft.Web Microsoft.Storage Microsoft.Insights; do
  state="$(az provider show --namespace "$ns" --query registrationState -o tsv 2>/dev/null || echo NotRegistered)"
  [[ "$state" == "Registered" ]] || { echo "    registering $ns ..."; az provider register --namespace "$ns" --wait; }
done

say "Building frontend"
( cd "$REPO_ROOT/frontend" && npm run build )
[[ -f "$REPO_ROOT/frontend/dist/index.html" ]] || die "frontend build produced no dist/index.html"

say "Assembling deployment package"
# Oryx installs from requirements.txt at the package root; the rest of the layout
# has to match the repo so app.py finds frontend/dist four levels up from itself.
mkdir -p "$BUILD_DIR/backend" "$BUILD_DIR/frontend"
cp "$REPO_ROOT/requirements.txt" "$BUILD_DIR/requirements.txt"
cp -R "$REPO_ROOT/frontend/dist" "$BUILD_DIR/frontend/dist"
# Copy source only — never .env, .venv or caches.
cp -R "$REPO_ROOT/backend/src" "$BUILD_DIR/backend/src"
find "$BUILD_DIR" \( -name '__pycache__' -o -name '*.pyc' -o -name '.DS_Store' \
     -o -name '*.egg-info' -o -name '.env' \) -exec rm -rf {} + 2>/dev/null || true
[[ ! -e "$BUILD_DIR/backend/.env" ]] || die "refusing to deploy: .env leaked into the package"

( cd "$BUILD_DIR" && zip -qr package.zip . )
echo "    $(du -h "$BUILD_DIR/package.zip" | cut -f1) package"
# Oryx looks for requirements.txt at the package root, and app.py resolves the
# frontend four levels up from itself — so all of these must be exactly here.
# The listing is captured once rather than piped into `grep -q`: -q exits at the
# first match, which SIGPIPEs unzip, and under `pipefail` that reads as failure
# even though the match succeeded.
LISTING="$(unzip -l "$BUILD_DIR/package.zip")"
for required in requirements.txt frontend/dist/index.html backend/src/agent/app.py; do
  grep -Eq "[[:space:]]${required//./\\.}\$" <<<"$LISTING" || die "$required missing from the package"
done

say "Resource group"
az group create --name "$RESOURCE_GROUP" --location "$LOCATION" --output none

say "App Service plan ($PLAN_SKU, Linux)"
az appservice plan show --name "$PLAN_NAME" --resource-group "$RESOURCE_GROUP" --output none 2>/dev/null || \
  az appservice plan create --name "$PLAN_NAME" --resource-group "$RESOURCE_GROUP" \
    --is-linux --sku "$PLAN_SKU" --output none

say "Web app"
if ! az webapp show --name "$APP_NAME" --resource-group "$RESOURCE_GROUP" --output none 2>/dev/null; then
  az webapp create --resource-group "$RESOURCE_GROUP" --plan "$PLAN_NAME" \
    --name "$APP_NAME" --runtime "PYTHON:$PYTHON_VERSION" --output none
  # `webapp create` returns before the resource is readable by other ARM calls,
  # so the very next `config appsettings set` can fail with ResourceNotFound.
  echo -n "    waiting for the app to become visible"
  for _ in $(seq 1 30); do
    az webapp show --name "$APP_NAME" --resource-group "$RESOURCE_GROUP" --output none 2>/dev/null && break
    echo -n "."; sleep 5
  done
  echo
  az webapp show --name "$APP_NAME" --resource-group "$RESOURCE_GROUP" --output none 2>/dev/null \
    || die "app was created but never became readable"
fi

say "Application settings"
# SCM_DO_BUILD_DURING_DEPLOYMENT is what makes Oryx run pip install on the
# uploaded package; without it the app starts with no dependencies and dies.
# PYTHONPATH lets the startup command import `agent.app` without a wrapper
# script — the package is a namespace under backend/src, not the wwwroot root.
az webapp config appsettings set \
  --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" --output none \
  --settings \
    OPENAI_API_KEY="$OPENAI_API_KEY" \
    REASONING_MODEL="$REASONING_MODEL" \
    RESUME_STORE_DIR="$STORE_DIR" \
    RESUME_STORE_TTL_HOURS="$STORE_TTL_HOURS" \
    PYTHONPATH=/home/site/wwwroot/backend/src \
    SCM_DO_BUILD_DURING_DEPLOYMENT=true \
    ENABLE_ORYX_BUILD=true \
    WEBSITES_CONTAINER_START_TIME_LIMIT=1800

# Deploy BEFORE touching the startup command. Pointing the app at code that is
# not there yet puts it in a crash loop, and a crash-looping site takes Kudu
# down with it — the deployment then fails with an opaque 502.
say "Uploading and building (several minutes — Oryx installs every dependency)"
az webapp deploy --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" \
  --src-path "$BUILD_DIR/package.zip" --type zip --async true --output none
echo -n "    building"
for _ in $(seq 1 120); do
  complete="$(az rest --method get --output tsv \
    --uri "https://management.azure.com$(az webapp show -n "$APP_NAME" -g "$RESOURCE_GROUP" --query id -o tsv)/deployments?api-version=2022-03-01" \
    --query "value[0].properties.complete" 2>/dev/null || echo false)"
  [[ "$complete" == "True" || "$complete" == "true" ]] && break
  echo -n "."; sleep 15
done
echo

say "Startup command"
# Oryx compresses the build output and extracts it to a fresh /tmp directory on
# every start, so the app root is not /home/site/wwwroot and its path is not
# knowable in advance — $(pwd) at start-up is the only reliable handle on it.
# The `export` has to happen inside an `sh -c`: an inline `PYTHONPATH=... python`
# prefix does not survive the wrapper script Oryx generates around this command,
# and the app then dies with ModuleNotFoundError: No module named 'agent'.
az webapp config set --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" --output none \
  --startup-file 'sh -c "export PYTHONPATH=\$(pwd)/backend/src; exec python -m uvicorn agent.app:app --host 0.0.0.0 --port 8000"' \
  --always-on true
az webapp restart --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" --output none

URL="https://$(az webapp show --name "$APP_NAME" --resource-group "$RESOURCE_GROUP" --query defaultHostName -o tsv)"
say "Deployed"
echo "    $URL"
echo
echo "  Logs:     az webapp log tail --name $APP_NAME --resource-group $RESOURCE_GROUP"
echo "  Redeploy: APP_NAME=$APP_NAME ./deploy/azure-deploy-code.sh"
echo "  Teardown: az group delete --name $RESOURCE_GROUP --yes --no-wait"
