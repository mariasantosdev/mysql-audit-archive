#!/usr/bin/env python3
"""Uma execução: retoma pendente, consulta MySQL, arquiva e encerra."""
import base64
import datetime as dt
from decimal import Decimal
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time

import oci
import pymysql


class Stop(Exception):
    """Erro conhecido cuja mensagem pode aparecer no log sem expor credenciais."""


def check(condition, message):
    if not condition:
        raise Stop(message)


def validate_config(cfg, check_ca=True):
    """Fail before OCI or MySQL calls when local configuration is incomplete."""
    required = ("MYSQL_HOST", "MYSQL_SSL_CA", "OCI_NAMESPACE", "OCI_BUCKET")
    local = bool(cfg.get("MYSQL_USER") or cfg.get("MYSQL_PASSWORD"))
    remote = bool(cfg.get("MYSQL_USER_SECRET_OCID") or cfg.get("MYSQL_PASSWORD_SECRET_OCID"))
    check(not (local and remote), "Use credenciais locais OU OCIDs do Vault, sem misturar")
    required += (("MYSQL_USER", "MYSQL_PASSWORD") if local else
                 ("MYSQL_USER_SECRET_OCID", "MYSQL_PASSWORD_SECRET_OCID"))
    for key in required:
        check(bool(cfg.get(key, "").strip()) and not cfg[key].startswith("SUBSTITUA_"),
              f"Configuração ausente ou não preenchida: {key}")
    if check_ca:
        check(Path(cfg["MYSQL_SSL_CA"]).is_file(), "Arquivo MYSQL_SSL_CA não encontrado")
    try:
        port = int(cfg["MYSQL_PORT"])
        batches = int(cfg["MAX_BATCHES_PER_CYCLE"])
        batch_size = int(cfg["MAX_EVENTS_PER_BATCH"])
        buffer_size = int(cfg["AUDIT_READ_BUFFER_SIZE"])
    except (KeyError, ValueError):
        raise Stop("Configuração numérica inválida") from None
    check(1 <= port <= 65535, "MYSQL_PORT fora do intervalo")
    check(batches > 0 and 1 <= batch_size <= 50000 and buffer_size > 0,
          "Limites de coleta inválidos")
    try:
        dt.datetime.strptime(cfg["AUDIT_START_TIMESTAMP"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, ValueError):
        raise Stop("AUDIT_START_TIMESTAMP deve usar YYYY-MM-DD HH:MM:SS em UTC") from None


def save(path, body):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as file:
        file.write(body)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def position(event):
    check(isinstance(event, dict), "Evento de auditoria inválido")
    stamp, ident = event.get("timestamp"), event.get("id")
    check(isinstance(stamp, str) and type(ident) is int and ident >= 0, "Posição inválida")
    check(dt.datetime.fromisoformat(stamp).tzinfo is None, "Timestamp deve estar em UTC sem offset")
    return {"timestamp": stamp, "id": ident}


def order(pos):
    return dt.datetime.fromisoformat(pos["timestamp"]), pos["id"]


def read_batch(cursor, argument):
    cursor.execute("SELECT audit_log_read(%s)", (json.dumps(argument),))
    raw = cursor.fetchone()[0]
    cursor.execute("SHOW WARNINGS LIMIT 1")
    check(cursor.fetchone() is None, "MySQL retornou warning; checkpoint não avançou")
    raw = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    rows = json.loads(raw, parse_float=Decimal)
    check(isinstance(rows, list), "audit_log_read não retornou um array JSON")
    ended = bool(rows) and rows[-1] is None
    events = rows[:-1] if ended else rows
    positions = [position(event) for event in events]
    check(all(order(a) < order(b) for a, b in zip(positions, positions[1:])), "Eventos fora de ordem")
    return raw, events, ended


def secret(client, ocid):
    content = client.get_secret_bundle(ocid).data.secret_bundle_content
    check(content is not None and content.content_type == "BASE64", "Formato de secret inválido")
    value = base64.b64decode(content.content, validate=True).decode("utf-8")
    check(bool(value), "Secret vazio")
    return value  # Não remove espaços ou caracteres da senha.


def upload(root, target, storage):
    pending = root / "pending.json.gz"
    body = pending.read_bytes()
    document = json.loads(gzip.decompress(body), parse_float=Decimal)
    after = document["checkpoint"]
    before = json.loads((root / "checkpoint.json").read_text())
    check(after["target"] == before["target"] == target, "Destino difere do checkpoint")
    check(after["source"] == before["source"], "Origem difere do checkpoint")
    check(before["last"] in (document["previous"], after["last"]), "Pendente não corresponde ao checkpoint")
    events = [event for event in document["events"] if event is not None]
    check(events and position(events[-1]) == after["last"], "Posição final do pendente inválida")
    digest = hashlib.sha256(body).hexdigest()
    day = after["last"]["timestamp"][:10].replace("-", "/")
    name = f"audit/{after['source']}/{day}/{digest}.json.gz"
    md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
    namespace, bucket, _region = target
    try:
        response = storage.head_object(namespace, bucket, name)
    except Exception as error:
        if getattr(error, "status", None) != 404:
            raise
        try:
            storage.put_object(namespace, bucket, name, io.BytesIO(body),
                content_length=len(body), content_md5=md5, if_none_match="*",
                storage_tier="Archive", content_type="application/gzip")
        except Exception as error:
            if getattr(error, "status", None) != 412:
                raise
        response = storage.head_object(namespace, bucket, name)
    headers = {k.lower(): str(v) for k, v in response.headers.items()}
    check(headers.get("content-length") == str(len(body)) and headers.get("content-md5") == md5
          and headers.get("storage-tier") == "Archive", "Objeto remoto diverge; pendente preservado")
    save(root / "checkpoint.json", json.dumps(after).encode())
    pending.unlink()
    print(json.dumps({"event": "uploaded", "object": name, "last": after["last"]}), flush=True)
    return after


def collect(cfg, storage, vault=None, connect=pymysql.connect):
    started = time.monotonic()
    batches = event_count = 0
    pending_recovered = False
    reason = "no_more_events"
    cfg = {"MAX_BATCHES_PER_CYCLE": "20", "MAX_EVENTS_PER_BATCH": "500",
           "AUDIT_READ_BUFFER_SIZE": "4194304", "MYSQL_PORT": "3306",
           "AUDIT_START_TIMESTAMP": "", **cfg}
    validate_config(cfg, check_ca=False)
    root = Path(cfg["STATE_DIR"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = [cfg["OCI_NAMESPACE"], cfg["OCI_BUCKET"], cfg["OCI_REGION"]]
    with (root / "collector.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checkpoint_file = root / "checkpoint.json"
        checkpoint = json.loads(checkpoint_file.read_text()) if checkpoint_file.exists() else None
        if checkpoint is not None:
            check(checkpoint["target"] == target, "Destino difere do checkpoint")
        if (root / "pending.json.gz").exists():
            checkpoint = upload(root, target, storage)
            pending_recovered = True
        if cfg.get("MYSQL_USER"):
            user, password = cfg["MYSQL_USER"], cfg["MYSQL_PASSWORD"]
        else:
            user = secret(vault, cfg["MYSQL_USER_SECRET_OCID"])
            password = secret(vault, cfg["MYSQL_PASSWORD_SECRET_OCID"])
        with connect(host=cfg["MYSQL_HOST"], port=int(cfg["MYSQL_PORT"]), user=user, password=password,
                ssl_ca=cfg["MYSQL_SSL_CA"], ssl_verify_cert=True, ssl_verify_identity=True,
                charset="utf8mb4", autocommit=True, connect_timeout=10,
                read_timeout=60, write_timeout=30) as db:
            with db.cursor() as cursor:
                cursor.execute("SELECT @@server_uuid")
                source = str(cursor.fetchone()[0])
                if checkpoint is None:
                    dt.datetime.strptime(cfg["AUDIT_START_TIMESTAMP"], "%Y-%m-%d %H:%M:%S")
                    checkpoint = {"source": source, "target": target, "last": None,
                                  "start": cfg["AUDIT_START_TIMESTAMP"]}
                    save(checkpoint_file, json.dumps(checkpoint).encode())
                check(checkpoint["source"] == source, "UUID do MySQL mudou; investigue antes de continuar")
                cursor.execute(f"SET SESSION audit_log_read_buffer_size = {int(cfg['AUDIT_READ_BUFFER_SIZE'])}")
                cursor.execute("SHOW WARNINGS LIMIT 1")
                check(cursor.fetchone() is None, "Não foi possível configurar o buffer da sessão")
                ended = False
                if checkpoint["last"]:
                    _, anchor, ended = read_batch(cursor, {**checkpoint["last"], "max_array_length": 1})
                    check(len(anchor) == 1 and position(anchor[0]) == checkpoint["last"],
                          "Checkpoint não encontrado na origem; possível remoção de logs")
                    argument = {"max_array_length": int(cfg["MAX_EVENTS_PER_BATCH"])}
                else:
                    argument = {"start": {"timestamp": checkpoint["start"]}, "max_array_length": int(cfg["MAX_EVENTS_PER_BATCH"])}
                limit = int(cfg["MAX_BATCHES_PER_CYCLE"])
                check(limit > 0, "MAX_BATCHES_PER_CYCLE deve ser positivo")
                for _ in range(limit):
                    if ended:
                        break
                    raw, events, ended = read_batch(cursor, argument)
                    if not events:
                        break
                    if checkpoint["last"]:
                        check(order(position(events[0])) > order(checkpoint["last"]), "Leitura não avançou")
                    after = {**checkpoint, "last": position(events[-1])}
                    header = json.dumps({"checkpoint": after, "previous": checkpoint["last"]})
                    payload = header[:-1] + ',"events":' + raw + "}"
                    save(root / "pending.json.gz", gzip.compress(payload.encode("utf-8"), compresslevel=1, mtime=0))
                    checkpoint = upload(root, target, storage)
                    batches += 1
                    event_count += len(events)
                    if ended:
                        break
                    argument = {"max_array_length": int(cfg["MAX_EVENTS_PER_BATCH"])}
                else:
                    reason = "batch_limit"
    print(json.dumps({"event": "finished", "last": checkpoint["last"],
                      "events": event_count, "batches": batches,
                      "pending_recovered": pending_recovered, "reason": reason,
                      "duration_seconds": round(time.monotonic() - started, 3)}), flush=True)


def main():
    os.umask(0o077)
    cfg = {key: os.getenv(key, "") for key in ("MYSQL_HOST", "MYSQL_SSL_CA", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_USER_SECRET_OCID",
           "MYSQL_PASSWORD_SECRET_OCID", "OCI_NAMESPACE", "OCI_BUCKET")}
    for key, default in {"MYSQL_PORT": "3306", "OCI_REGION": "",
            "STATE_DIR": "/var/lib/mysql-audit-archive", "AUDIT_START_TIMESTAMP": "",
            "MAX_BATCHES_PER_CYCLE": "20", "MAX_EVENTS_PER_BATCH": "500",
            "AUDIT_READ_BUFFER_SIZE": "4194304"}.items():
        cfg[key] = os.getenv(key, default)
    validate_config(cfg)
    signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
    options = {"signer": signer, "timeout": (10, 60), "retry_strategy": oci.retry.NoneRetryStrategy()}
    storage = oci.object_storage.ObjectStorageClient({"region": cfg["OCI_REGION"]}, **options)
    vault = None
    if not cfg["MYSQL_USER"]:
        vault = oci.secrets.SecretsClient({"region": os.getenv("OCI_VAULT_REGION", cfg["OCI_REGION"])}, **options)
    collect(cfg, storage, vault)


def cli():
    """Mesmo tratamento de erros para execução por arquivo ou por módulo."""
    try:
        main()
    except Exception as error:
        # Mensagens de SDK/driver podem conter dados sensíveis: não as imprima.
        message = str(error) if isinstance(error, Stop) else type(error).__name__
        print(json.dumps({"event": "error", "reason": message, "status": getattr(error, "status", None)}), flush=True)
        sys.exit(1)


if __name__ == "__main__":
    cli()
