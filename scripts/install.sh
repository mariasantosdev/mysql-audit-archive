#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
ROOT=$(pwd -P)
if (( EUID == 0 )); then
    echo 'Execute como o usuário da VM, sem sudo (o script pedirá sudo quando necessário).' >&2
    exit 1
fi
# Evita ambiguidades na sintaxe dos arquivos de unidade do systemd.
if [[ ! "$ROOT" =~ ^/[a-zA-Z0-9_./-]+$ ]]; then
    echo 'Clone o projeto em um caminho sem espaços ou caracteres especiais.' >&2
    exit 1
fi
python3 -c 'import sys; assert sys.version_info >= (3, 10), "É necessário Python 3.10+"'
sudo -v
if sudo systemctl cat mysql-audit-archive.service >/dev/null 2>&1; then
    sudo systemctl stop mysql-audit-archive.timer mysql-audit-archive.service
fi
trap 'echo "Instalação interrompida. Corrija o erro e execute scripts/install.sh novamente para ativar a rotina." >&2' ERR
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
if ! sudo test -f /etc/mysql-audit-archive.env; then
    sudo install -m 600 scripts/config.env.example /etc/mysql-audit-archive.env
fi
UNIT=$(mktemp)
trap 'rm -f "$UNIT"' EXIT
cat > "$UNIT" <<UNIT
[Unit]
Description=Coleta de auditoria MySQL para OCI Object Storage
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=$(id -un)
Group=$(id -gn)
WorkingDirectory=$ROOT
EnvironmentFile=/etc/mysql-audit-archive.env
Environment=PYTHONPATH=$ROOT/src
Environment=PYTHONUNBUFFERED=1
ExecStart=$ROOT/.venv/bin/python -m mysql_audit_archive
StateDirectory=mysql-audit-archive
StateDirectoryMode=0700
UMask=0077
TimeoutStartSec=infinity
UNIT
sudo install -m 644 "$UNIT" /etc/systemd/system/mysql-audit-archive.service
sudo install -m 644 scripts/mysql-audit-archive.timer /etc/systemd/system/mysql-audit-archive.timer
sudo systemctl daemon-reload
sudo systemctl enable --now mysql-audit-archive.timer
echo 'Rotina instalada: a cada 10 minutos. Edite /etc/mysql-audit-archive.env com sudo antes da primeira coleta.'
echo 'Teste: sudo systemctl start mysql-audit-archive.service'
echo 'Logs: sudo journalctl -u mysql-audit-archive.service -n 50 --no-pager'
