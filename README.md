# MySQL → OCI Object Storage

Um script Python na VM existente: lê a auditoria do MySQL, compacta em JSON/gzip,
envia para o bucket e salva a posição para a próxima execução. Cada chamada
executa um ciclo de coleta e encerra.

O caminho padrão usa usuário/senha MySQL em arquivo local protegido e a identidade
da VM (**instance principal**) para acessar a OCI. Dependências: Python 3.10+,
`PyMySQL` e SDK `oci`, em Linux.

## 1. Pré-requisitos

- VM alcançando o endpoint MySQL e os serviços OCI auth/Object Storage por HTTPS.
- Auditoria já habilitada, em JSON, com filtros definidos e `audit_log_read()`
  disponível. No HeatWave, o plugin existe, mas os filtros precisam ser configurados.
- Conta MySQL para coleta com `AUDIT_ADMIN` e acesso pela origem da VM.
- Bucket existente e dynamic group incluindo a VM.
- CA confiável do MySQL e hostname correspondente ao certificado.

O script coleta os eventos existentes; não cria contas, filtros ou recursos OCI.
Veja [auditoria no HeatWave](https://docs.oracle.com/en-us/iaas/mysql-database/doc/mysql-enterprise-audit-plugin.html).

Para o dynamic group `mysql-log-exporters`, use estas policies, ajustando o
compartimento e o bucket ao seu ambiente:

```text
Allow dynamic-group mysql-log-exporters to manage objects in compartment id <OCID_DO_COMPARTIMENTO_DO_BUCKET> where all {target.bucket.name='mysql-audit-archive', target.object.name='audit/*', request.permission='OBJECT_CREATE', request.operation='PutObject'}
Allow dynamic-group mysql-log-exporters to inspect objects in compartment id <OCID_DO_COMPARTIMENTO_DO_BUCKET> where all {target.bucket.name='mysql-audit-archive', target.object.name='audit/*', request.operation='HeadObject'}
```

Para recursos no compartimento raiz, use `in tenancy`. Qualifique o dynamic group
com o identity domain quando necessário. O coletor cria e confere objetos; não
precisa de permissões para baixar, sobrescrever ou excluir.
[Referência IAM](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/objectstoragepolicyreference.htm).

## 2. Instalar na VM (uma vez)

Use uma VM Linux com systemd, Git, Python 3.10+ com `venv`/pip e um usuário
com sudo. Não é uma aplicação web: não há servidor HTTP, interface ou cadastro
de usuários. O systemd apenas dispara o script Python e guarda seus logs.

Clone como o usuário normal que vai manter a rotina, em um caminho sem espaços.
Depois que esta branch estiver publicada no GitHub:

```bash
git clone --branch feat/instalacao-vm-agendamento <URL_DO_REPOSITORIO> ~/mysql-audit-archive
cd ~/mysql-audit-archive
bash scripts/install.sh
sudo nano /etc/mysql-audit-archive.env
```

Preencha os valores do arquivo, incluindo usuário/senha MySQL, namespace, bucket,
host e data inicial em UTC. Copie a CA do banco para o caminho `MYSQL_SSL_CA`;
o usuário que clonou o repositório deve conseguir ler esse arquivo. A identidade
da VM autentica na OCI. O arquivo de configuração fica fora do Git, com modo 600.
Use aspas em valores com espaços. Esse arquivo usa a sintaxe `EnvironmentFile`
do systemd, sem `export`, expansão de variáveis ou comandos de shell.

O instalador cria o ambiente Python e ativa o timer. Enquanto a configuração
não for preenchida, as tentativas falham sem avançar o checkpoint. Para validar:

```bash
sudo systemctl start mysql-audit-archive.service
sudo journalctl -u mysql-audit-archive.service -n 50 --no-pager
systemctl list-timers mysql-audit-archive.timer
```

A rotina roda nos minutos 00, 10, 20, 30, 40 e 50 e volta automaticamente após
reiniciar a VM. Se a VM ficar desligada, o timer dispara uma coleta ao retornar.
Se uma coleta ainda estiver rodando, o systemd não inicia outra em paralelo.
O processo usa o usuário que executou o instalador; mantenha o clone no mesmo
caminho. Estado e pendências ficam em `/var/lib/mysql-audit-archive`.

## 3. Atualizar a partir do GitHub

Envie suas mudanças para a branch acompanhada pela VM. Na VM, com o mesmo usuário:

```bash
cd ~/mysql-audit-archive
bash scripts/update.sh
```

O comando interrompe o agendamento e a coleta atual, executa `git pull --ff-only`,
instala as dependências e reativa o timer. A próxima coleta retoma o estado salvo.
Configuração, CA e checkpoint são preservados. Alterações locais ou histórico
divergente impedem a atualização; não há reset automático. Se houver falha após
pausar a rotina, corrija o erro e rode `bash scripts/install.sh` para reativá-la.
O acesso ao GitHub usa a autenticação Git já configurada na VM.

Para pausar a rotina ou acompanhar os logs:

```bash
sudo systemctl disable --now mysql-audit-archive.timer
sudo systemctl stop mysql-audit-archive.service
sudo journalctl -u mysql-audit-archive.service -f
# Reativar:
sudo systemctl enable --now mysql-audit-archive.timer
```

Cada ciclo coleta até 20 lotes de 500 eventos, com buffer de 4 MiB. Ajuste
`MAX_BATCHES_PER_CYCLE`, `MAX_EVENTS_PER_BATCH` e `AUDIT_READ_BUFFER_SIZE` no
arquivo de configuração se necessário. Mudanças nesse arquivo valem na próxima
execução. Para executar manualmente, use `systemctl start` como acima.

## Estado e manutenção

O diretório `STATE_DIR` contém `checkpoint.json` (última posição confirmada) e
`pending.json.gz` (lote aguardando envio ou confirmação).

Os objetos ficam em `audit/<UUID do MySQL>/AAAA/MM/DD/<hash>.json.gz`. O arquivo
contém `events` com o JSON original do MySQL, mais `checkpoint` e `previous`.
O marcador `null` de fim da leitura pode aparecer ao final de `events`.

Mantida a classe **Archive** usada pelo projeto: para baixar, é necessário
restaurar o objeto; há cobrança mínima de armazenamento de 90 dias.
[Documentação do Archive](https://docs.oracle.com/en-us/iaas/Content/Archive/Concepts/archivestorageoverview.htm).

O checkpoint só avança após confirmar o tamanho e o checksum do objeto. Um envio
interrompido mantém o lote local e é retomado antes de ler novos eventos. Existe
uma trava para impedir duas execuções simultâneas no mesmo diretório de estado.
Se mudar o banco/destino ou o evento do checkpoint sumir do MySQL, a coleta para
com erro para investigação. Não apague o checkpoint para contornar esses erros.

Antes de atualizar o projeto ou copiar o estado, encerre as execuções do coletor.
Preserve a configuração, a CA e todo o diretório de estado ao trocar de VM.
Acompanhe falhas e atraso do checkpoint: se o MySQL remover logs antes da coleta,
eles não poderão ser recuperados por este script.

## Credenciais pelo Vault (opcional)

Configurações anteriores com Vault continuam funcionando. Para usá-lo, **remova**
`MYSQL_USER` e `MYSQL_PASSWORD` e configure:

```ini
MYSQL_USER_SECRET_OCID=ocid1.vaultsecret...
MYSQL_PASSWORD_SECRET_OCID=ocid1.vaultsecret...
OCI_VAULT_REGION=sa-vinhedo-1
```

Cada secret deve conter somente o usuário ou a senha em texto UTF-8. A identidade
da VM precisa ler os dois secrets; adicione uma policy para cada OCID:

```text
Allow dynamic-group mysql-log-exporters to read secret-bundles in compartment id <OCID_DO_COMPARTIMENTO_DOS_SECRETS> where all {target.secret.id='<OCID_DO_SECRET>', request.permission='SECRET_BUNDLE_READ', request.operation='GetSecretBundle'}
```

O cliente Vault só é criado quando essa opção é usada. Os valores são buscados
a cada execução, sem alterar a senha no MySQL. Não misture os dois modos.

## Testes locais

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

Os testes simulam MySQL, Vault e OCI; o envio real deve ser validado na VM.
# mysql-audit-archive
