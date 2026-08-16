#!/usr/bin/env bash

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${ROTO_RENDER_QUEUE_VENV:-${PROJECT_ROOT}/.venv}"
PYTHON_BIN="${ROTO_RENDER_QUEUE_PYTHON:-${VENV_DIR}/bin/python}"
REQUIREMENTS_FILE="${PROJECT_ROOT}/requirements.txt"

system_python() {
  if [[ -n "${ROTO_RENDER_QUEUE_SYSTEM_PYTHON:-}" ]]; then
    printf '%s\n' "${ROTO_RENDER_QUEUE_SYSTEM_PYTHON}"
    return
  fi
  command -v python3 || command -v python
}

selected_python() {
  if [[ -x "${PYTHON_BIN}" ]]; then
    printf '%s\n' "${PYTHON_BIN}"
  else
    system_python
  fi
}

check_dependencies() {
  local python_path
  python_path="$(selected_python)"
  printf 'Python: %s\n' "${python_path}"
  "${python_path}" - <<'PY'
import cv2
import numpy
import requests
import yaml

print(f"opencv={cv2.__version__}")
print(f"numpy={numpy.__version__}")
print(f"requests={requests.__version__}")
print(f"PyYAML={yaml.__version__}")
print("dependencies: OK")
PY
}

configure_environment() {
  local python_path
  python_path="$(system_python)"
  mkdir -p "$(dirname -- "${VENV_DIR}")"
  "${python_path}" -m venv "${VENV_DIR}"
  printf 'Configured virtual environment: %s\n' "${VENV_DIR}"
  printf 'Use: %s --install\n' "$0"
}

install_dependencies() {
  local python_path
  if [[ ! -x "${PYTHON_BIN}" ]]; then
    configure_environment
  fi
  python_path="$(selected_python)"
  "${python_path}" -m pip install --upgrade pip
  "${python_path}" -m pip install -r "${REQUIREMENTS_FILE}"
  printf 'Installed dependencies with: %s\n' "${python_path}"
}

interactive() {
  printf '%s\n' \
    '1) Check dependencies' \
    '2) Configure virtual environment' \
    '3) Install dependencies' \
    'q) Quit'
  read -r -p 'Select an option: ' choice
  case "${choice}" in
    1) check_dependencies ;;
    2) configure_environment ;;
    3) install_dependencies ;;
    q|Q) return 0 ;;
    *) printf 'Unknown option: %s\n' "${choice}" >&2; return 2 ;;
  esac
}

case "${1:-}" in
  --check) check_dependencies ;;
  --configure) configure_environment ;;
  --install) install_dependencies ;;
  '') interactive ;;
  *) printf 'Usage: %s [--check|--configure|--install]\n' "$0" >&2; exit 2 ;;
esac
