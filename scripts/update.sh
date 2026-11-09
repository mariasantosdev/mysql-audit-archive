#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if (( EUID == 0 )); then
    echo 'Execute como o usuário que clonou o projeto, sem sudo.' >&2
    exit 1
fi
if [[ -n "$(git status --porcelain)" ]]; then
    echo 'Há alterações locais. Resolva-as antes de atualizar.' >&2
    exit 1
fi
git rev-parse --abbrev-ref '@{upstream}' >/dev/null
sudo systemctl stop mysql-audit-archive.timer mysql-audit-archive.service
trap 'echo "Atualização interrompida; rotina pausada. Corrija o erro e rode bash scripts/install.sh para reativar." >&2' ERR
git pull --ff-only
bash scripts/install.sh
