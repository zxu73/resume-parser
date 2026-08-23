#!/usr/bin/env bash
#
# Deploy BetterCV to Azure App Service for Containers.
#
# Builds the image inside Azure Container Registry (`az acr build`), so Docker is
# not needed locally — only the Azure CLI.
#
#   ./deploy/azure-deploy.sh
#
# Re-running is safe: every resource step is create-if-absent, and the final steps
# rebuild the image and restart the app. Use it for updates as well as first deploy.
#
# Override any of these before running:
#   APP_NAME=my-bettercv LOCATION=westeurope ./deploy/azure-deploy.sh

set -euo pipefail

# ── Configuration ────────────────────────────────────────────────────────────
# App Service and ACR names are part of public DNS, so they must be globally
# unique. The random suffix keeps a first run from colliding with someone else's;
# pin APP_NAME once you have a name you want to keep, or the next run builds a
# whole second deployment instead of updating this one.
# `od -N3` reads a fixed 3 bytes and exits on its own. Piping /dev/urandom into
# `head -c6` instead would SIGPIPE the writer, and under `set -e` + `pipefail`
# that kills this script before it prints anything at all.
SUFFIX="${SUFFIX:-$(od -An -tx1 -N3 /dev/urandom | tr -d ' \n')}"
APP_NAME="${APP_NAME:-bettercv-$SUFFIX}"
RESOURCE_GROUP="${RESOURCE_GROUP:-${APP_NAME}-rg}"
# Student and other restricted subscriptions carry an "Allowed resource deployment
# regions" policy, and eastus is often not on it — the deploy then dies with
# RequestDisallowedByAzure. Check the allowed set with:
#   az policy assignment list --query "[0].parameters.listOfAllowedLocations.value"
LOCATION="${LOCATION:-westus3}"
# ACR names allow letters and digits only — no hyphens.
ACR_NAME="${ACR_NAME:-$(echo "${APP_NAME}acr" | tr -cd 'a-zA-Z0-9')}"
PLAN_NAME="${PLAN_NAME:-${APP_NAME}-plan}"
# B1 is the cheapest tier with always-on and persistent /home. F1 (free) cannot
# run custom containers.
PLAN_SKU="${PLAN_SKU:-B1}"
IMAGE_NAME="${IMAGE_NAME:-bettercv}"
IMAGE_TAG="${IMAGE_TAG:-$(date +%Y%m%d%H%M%S)}"

# Where uploaded resumes live inside the container. Must sit under /home: that is
# the only path App Service backs with shared storage that survives a restart and
# is visible to every instance. Anywhere else and /download-modified-docx starts
# returning "Document not found" after a restart or a scale-out.
STORE_DIR="${STORE_DIR:-/home/data/resume_parser_files}"
STORE_TTL_HOURS="${STORE_TTL_HOURS:-24}"
REASONING_MODEL="${REASONING_MODEL:-gpt-4o-mini}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

# ── Preflight ────────────────────────────────────────────────────────────────
command -v az >/dev/null || die "Azure CLI not found. Install it with: brew install azure-cli"
az account show >/dev/null 2>&1 || die "Not signed in. Run: az login"

# The key is a secret: take it from the environment, or read it out of the local
# .env, but never bake it into the image and never print it.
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

[[ -f "$REPO_ROOT/.dockerignore" ]] || die ".dockerignore is missing — without it the build would copy backend/.env into the image"

# A brand-new subscription has no resource providers registered, and the failure
# is an opaque "MissingSubscriptionRegistration" halfway through. Register up
# front; already-registered namespaces return immediately.
say "Resource providers"
for ns in Microsoft.ContainerRegistry Microsoft.Web Microsoft.Storage Microsoft.Insights; do
  state="$(az provider show --namespace "$ns" --query registrationState -o tsv 2>/dev/null || echo NotRegistered)"
  if [[ "$state" != "Registered" ]]; then
    echo "    registering $ns ..."
    az provider register --namespace "$ns" --wait
  fi
done

SUBSCRIPTION="$(az account show --query name -o tsv)"
say "Subscription : $SUBSCRIPTION"
echo "    App        : $APP_NAME"
echo "    Group      : $RESOURCE_GROUP  ($LOCATION)"
echo "    Registry   : $ACR_NAME"
echo "    Image tag  : $IMAGE_TAG"

# ── Resources ────────────────────────────────────────────────────────────────
say "Resource group"
az group create --name "$RESOURCE_GROUP" --location "$LOCATION" --output none

say "Container registry"
az acr show --name "$ACR_NAME" --output none 2>/dev/null || \
  az acr create --resource-group "$RESOURCE_GROUP" --name "$ACR_NAME" \
    --sku Basic --admin-enabled true --output none

say "App Service plan ($PLAN_SKU, Linux)"
az appservice plan show --name "$PLAN_NAME" --resource-group "$RESOURCE_GROUP" --output none 2>/dev/null || \
  az appservice plan create --name "$PLAN_NAME" --resource-group "$RESOURCE_GROUP" \
    --is-linux --sku "$PLAN_SKU" --output none

# ── Build in the cloud ───────────────────────────────────────────────────────
# az acr build uploads the build context (minus .dockerignore) and builds on ACR
# build agents, so no local Docker daemon is involved.
say "Building image in ACR (this takes a few minutes)"
az acr build \
  --registry "$ACR_NAME" \
  --image "$IMAGE_NAME:$IMAGE_TAG" \
  --image "$IMAGE_NAME:latest" \
  --file "$REPO_ROOT/Dockerfile" \
  "$REPO_ROOT"

ACR_SERVER="$(az acr show --name "$ACR_NAME" --query loginServer -o tsv)"
FULL_IMAGE="$ACR_SERVER/$IMAGE_NAME:$IMAGE_TAG"

# ── Web app ──────────────────────────────────────────────────────────────────
say "Web app"
if ! az webapp show --name "$APP_NAME" --resource-group "$RESOURCE_GROUP" --output none 2>/dev/null; then
  az webapp create --resource-group "$RESOURCE_GROUP" --plan "$PLAN_NAME" \
    --name "$APP_NAME" --deployment-container-image-name "$FULL_IMAGE" --output none
fi

say "Application settings"
# WEBSITES_ENABLE_APP_SERVICE_STORAGE is what actually mounts the persistent
# /home share into a custom container. It is off by default, and without it
# STORE_DIR is just container-local disk again.
az webapp config appsettings set \
  --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" --output none \
  --settings \
    OPENAI_API_KEY="$OPENAI_API_KEY" \
    REASONING_MODEL="$REASONING_MODEL" \
    RESUME_STORE_DIR="$STORE_DIR" \
    RESUME_STORE_TTL_HOURS="$STORE_TTL_HOURS" \
    WEBSITES_ENABLE_APP_SERVICE_STORAGE=true \
    WEBSITES_PORT=8000 \
    WEBSITES_CONTAINER_START_TIME_LIMIT=600

say "Pointing the app at the new image"
ACR_USER="$(az acr credential show --name "$ACR_NAME" --query username -o tsv)"
ACR_PASS="$(az acr credential show --name "$ACR_NAME" --query 'passwords[0].value' -o tsv)"
az webapp config container set \
  --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" --output none \
  --container-image-name "$FULL_IMAGE" \
  --container-registry-url "https://$ACR_SERVER" \
  --container-registry-user "$ACR_USER" \
  --container-registry-password "$ACR_PASS"

# Keep the app warm. Without this a B1 app unloads when idle and the next visitor
# waits out a cold container start.
az webapp config set --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" \
  --always-on true --output none

say "Restarting"
az webapp restart --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" --output none

URL="https://$(az webapp show --name "$APP_NAME" --resource-group "$RESOURCE_GROUP" --query defaultHostName -o tsv)"
say "Deployed"
echo "    $URL"
echo
echo "  First start pulls the image and can take a couple of minutes. Follow it with:"
echo "    az webapp log tail --name $APP_NAME --resource-group $RESOURCE_GROUP"
echo
echo "  Redeploy after a code change (reuse the same names so it updates in place):"
echo "    APP_NAME=$APP_NAME RESOURCE_GROUP=$RESOURCE_GROUP ACR_NAME=$ACR_NAME ./deploy/azure-deploy.sh"
echo
echo "  Tear everything down:"
echo "    az group delete --name $RESOURCE_GROUP --yes --no-wait"
