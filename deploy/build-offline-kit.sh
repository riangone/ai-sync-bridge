#!/usr/bin/env bash
# =============================================================================
# AI-Sync Bridge — Offline Delivery Kit Builder (Run on Connected Prep Host)
# =============================================================================
# Packages ai-api-server, packages/aisb-core, deploy templates, FDE docs,
# and optionally Python wheels + Docker image into a self-contained tarball
# with SHA256SUMS for air-gapped customer delivery.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

OUTPUT_DIR="${REPO_ROOT}/dist"
VERSION="$(date +%Y%m%d)"
if git -C "${REPO_ROOT}" rev-parse --short HEAD >/dev/null 2>&1; then
  VERSION="${VERSION}-$(git -C "${REPO_ROOT}" rev-parse --short HEAD)"
fi
WITH_WHEELS=0
WITH_DOCKER_IMAGE=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: build-offline-kit.sh [OPTIONS]

Options:
  --with-wheels         Download all Python wheels into wheels/ for offline install
  --with-docker-image   Build Dockerfile.bridge and save image tarball into images/
  --output <dir>        Output directory (default: <repo>/dist)
  --version <ver>       Package version suffix (default: YYYYMMDD-<gitsha>)
  --dry-run             Print manifest and planned commands without downloading/building
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-wheels)
      WITH_WHEELS=1
      shift
      ;;
    --with-docker-image)
      WITH_DOCKER_IMAGE=1
      shift
      ;;
    --output)
      OUTPUT_DIR="${2:?missing --output value}"
      shift 2
      ;;
    --version)
      VERSION="${2:?missing --version value}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

KIT_NAME="aisb-offline-kit-${VERSION}"
TARBALL_PATH="${OUTPUT_DIR}/${KIT_NAME}.tar.gz"

echo "====================================================================="
echo " AI-Sync Bridge Offline Kit Builder"
echo " Repo Root   : ${REPO_ROOT}"
echo " Output Dir  : ${OUTPUT_DIR}"
echo " Kit Name    : ${KIT_NAME}"
echo " With Wheels : ${WITH_WHEELS}"
echo " With Docker : ${WITH_DOCKER_IMAGE}"
echo " Dry Run     : ${DRY_RUN}"
echo "====================================================================="

# Verify required source paths exist
REQUIRED_PATHS=(
  "${REPO_ROOT}/ai-api-server/requirements.txt"
  "${REPO_ROOT}/ai-api-server/app/main.py"
  "${REPO_ROOT}/packages/aisb-core/pyproject.toml"
  "${REPO_ROOT}/deploy/Dockerfile.bridge"
  "${REPO_ROOT}/deploy/docker-compose.customer.yml"
  "${REPO_ROOT}/deploy/.env.example"
  "${REPO_ROOT}/deploy/.dockerignore"
  "${REPO_ROOT}/deploy/install-offline.sh"
  "${REPO_ROOT}/deploy/verify-deployment.sh"
  "${REPO_ROOT}/docs/FDE_DEPLOYMENT_GUIDE.md"
)

for p in "${REQUIRED_PATHS[@]}"; do
  if [[ ! -e "$p" ]]; then
    echo "[ERROR] Missing required path: $p" >&2
    exit 1
  fi
done

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[DRY-RUN] Manifest of files to include in ${TARBALL_PATH}:"
  echo "  - ai-api-server/ (excluding .venv, venv, data/*.db*, data/, __pycache__, .pytest_cache, *.pyc, .env*)"
  echo "  - packages/aisb-core/ (excluding .venv, __pycache__, .pytest_cache, *.egg-info, *.pyc)"
  echo "  - deploy/ (Dockerfile.bridge, docker-compose.customer.yml, .env.example, .dockerignore, *.sh)"
  echo "  - install-offline.sh (kit root convenience copy)"
  echo "  - verify-deployment.sh (kit root convenience copy)"
  echo "  - docs/FDE_DEPLOYMENT_GUIDE.md"
  if [[ "${WITH_WHEELS}" -eq 1 ]]; then
    echo "  - wheels/ (pip download -r ai-api-server/requirements.txt + packages/aisb-core + setuptools + wheel)"
  fi
  if [[ "${WITH_DOCKER_IMAGE}" -eq 1 ]]; then
    echo "  - images/aisb-bridge-${VERSION}.tar.gz (docker build + docker save | gzip)"
  fi
  echo "  - SHA256SUMS (inside kit) + ${KIT_NAME}.tar.gz.sha256"
  echo "[DRY-RUN] All required source paths verified. No artifacts written."
  exit 0
fi

mkdir -p "${OUTPUT_DIR}"
STAGE_BASE="$(mktemp -d)"
trap 'rm -rf "${STAGE_BASE}"' EXIT
STAGE_DIR="${STAGE_BASE}/${KIT_NAME}"
mkdir -p "${STAGE_DIR}/deploy" "${STAGE_DIR}/docs" "${STAGE_DIR}/packages"

echo "[1/5] Staging source trees (excluding runtime DBs, secrets, caches)..."
tar -C "${REPO_ROOT}" \
  --exclude='ai-api-server/.venv' \
  --exclude='ai-api-server/venv' \
  --exclude='ai-api-server/data' \
  --exclude='ai-api-server/data/*.db*' \
  --exclude='*.db' \
  --exclude='*.db-*' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  --exclude='.env' \
  --exclude='.env.*' \
  -cf - ai-api-server | tar -C "${STAGE_DIR}" -xf -

tar -C "${REPO_ROOT}" \
  --exclude='packages/aisb-core/.venv' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  --exclude='*.egg-info' \
  --exclude='*.pyc' \
  -cf - packages/aisb-core | tar -C "${STAGE_DIR}" -xf -

cp -a "${REPO_ROOT}/deploy/Dockerfile.bridge" \
      "${REPO_ROOT}/deploy/docker-compose.customer.yml" \
      "${REPO_ROOT}/deploy/.env.example" \
      "${REPO_ROOT}/deploy/.dockerignore" \
      "${REPO_ROOT}/deploy/build-offline-kit.sh" \
      "${REPO_ROOT}/deploy/install-offline.sh" \
      "${REPO_ROOT}/deploy/verify-deployment.sh" \
      "${STAGE_DIR}/deploy/"

# Top-level entrypoints for immediate execution after tar -xzf
cp -a "${REPO_ROOT}/deploy/install-offline.sh" "${STAGE_DIR}/install-offline.sh"
cp -a "${REPO_ROOT}/deploy/verify-deployment.sh" "${STAGE_DIR}/verify-deployment.sh"
chmod +x "${STAGE_DIR}/install-offline.sh" "${STAGE_DIR}/verify-deployment.sh" \
         "${STAGE_DIR}/deploy/install-offline.sh" "${STAGE_DIR}/deploy/verify-deployment.sh" \
         "${STAGE_DIR}/deploy/build-offline-kit.sh"

cp -a "${REPO_ROOT}/docs/FDE_DEPLOYMENT_GUIDE.md" "${STAGE_DIR}/docs/"
cp -a "${STAGE_DIR}/deploy/.dockerignore" "${STAGE_DIR}/.dockerignore"

if [[ "${WITH_WHEELS}" -eq 1 ]]; then
  echo "[2/5] Downloading Python wheels for offline installation..."
  mkdir -p "${STAGE_DIR}/wheels"
  PIP_BIN="pip3"
  if [[ -x "${REPO_ROOT}/ai-api-server/.venv/bin/pip" ]]; then
    PIP_BIN="${REPO_ROOT}/ai-api-server/.venv/bin/pip"
  fi
  "${PIP_BIN}" download \
    --dest "${STAGE_DIR}/wheels" \
    -r "${REPO_ROOT}/ai-api-server/requirements.txt" \
    "${REPO_ROOT}/packages/aisb-core" \
    setuptools wheel
else
  echo "[2/5] Skipping wheels download (--with-wheels not set)."
fi

if [[ "${WITH_DOCKER_IMAGE}" -eq 1 ]]; then
  echo "[3/5] Building & exporting Docker image..."
  mkdir -p "${STAGE_DIR}/images"
  IMAGE_TAG="aisb-bridge:${VERSION}"
  BUILD_ARGS=()
  if [[ -d "${STAGE_DIR}/wheels" ]]; then
    BUILD_ARGS+=(--build-arg "OFFLINE_WHEELS_DIR=wheels")
  fi
  docker build -f "${STAGE_DIR}/deploy/Dockerfile.bridge" \
    "${BUILD_ARGS[@]}" \
    -t "${IMAGE_TAG}" \
    -t "aisb-bridge:latest" \
    "${STAGE_DIR}"
  docker save "${IMAGE_TAG}" "aisb-bridge:latest" | gzip -c > "${STAGE_DIR}/images/aisb-bridge-${VERSION}.tar.gz"
else
  echo "[3/5] Skipping Docker image export (--with-docker-image not set)."
fi

echo "[4/5] Generating SHA256SUMS inside offline kit..."
(
  cd "${STAGE_DIR}"
  find . -type f ! -name 'SHA256SUMS' | sort | sed 's|^\./||' | xargs sha256sum > SHA256SUMS
)

echo "[5/5] Creating tarball ${TARBALL_PATH}..."
tar -C "${STAGE_BASE}" -czf "${TARBALL_PATH}" "${KIT_NAME}"
(
  cd "${OUTPUT_DIR}"
  sha256sum "${KIT_NAME}.tar.gz" > "${KIT_NAME}.tar.gz.sha256"
)

echo "====================================================================="
echo " Offline kit ready:"
echo "   Tarball  : ${TARBALL_PATH}"
echo "   Checksum : ${TARBALL_PATH}.sha256"
echo "====================================================================="
