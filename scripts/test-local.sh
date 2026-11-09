#!/usr/bin/env bash
# Carregue apenas um local.env de sua confiança: este arquivo usa sintaxe Bash.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
umask 077
mkdir -p state/local-test
LOG="state/local-test/run-$(date -u +%Y%m%dT%H%M%S)-$$.log"
exec > >(tee "$LOG") 2>&1
printf 'Inicio UTC: %s\n' "$(date -u --iso-8601=seconds)"
printf 'Diretorio: %s\n' "$PWD"
printf 'Log: %s\n' "$LOG"
.venv/bin/python --version
set -a
source ./local.env
set +a
set +e
PYTHONPATH=src .venv/bin/python -m mysql_audit_archive
result=$?
set -e
printf 'Fim UTC: %s\nCodigo de saida: %s\n' "$(date -u --iso-8601=seconds)" "$result"
exit "$result"
