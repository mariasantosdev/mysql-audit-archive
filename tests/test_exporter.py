"""Testes locais: arquivos reais; MySQL, Vault e Object Storage simulados."""
import base64
import contextlib
import fcntl
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mysql_audit_archive import exporter as app


def event(ident):
    return {"timestamp": "2026-10-28 19:00:00", "id": ident, "class": "general", "query": "SELECT 1"}


class NotFound(Exception):
    status = 404


class Vault:
    def __init__(self):
        self.values = {"user-secret": "audit_exporter", "pass-secret": "test-password"}
        self.calls = []
        self.fail = False

    def get_secret_bundle(self, ocid, **kwargs):
        self.calls.append((ocid, kwargs))
        if self.fail:
            raise ConnectionError("Vault unavailable")
        content = SimpleNamespace(content_type="BASE64", content=base64.b64encode(self.values[ocid].encode()).decode())
        return SimpleNamespace(data=SimpleNamespace(secret_bundle_content=content))


class Storage:
    def __init__(self):
        self.objects = {}
        self.fail_before = self.fail_after = self.wrong_md5 = False
        self.puts = 0

    def head_object(self, namespace, bucket, name):
        if name not in self.objects:
            raise NotFound()
        body = self.objects[name]
        md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
        return SimpleNamespace(headers={"content-length": str(len(body)),
            "content-md5": "wrong" if self.wrong_md5 else md5, "storage-tier": "Archive"})

    def put_object(self, namespace, bucket, name, stream, **kwargs):
        self.puts += 1
        if self.fail_before:
            raise ConnectionError("upload unavailable")
        assert name not in self.objects, "Não sobrescrever objetos em uma retomada"
        assert kwargs["if_none_match"] == "*" and kwargs["storage_tier"] == "Archive"
        body = stream.read()
        assert kwargs["content_md5"] == base64.b64encode(hashlib.md5(body).digest()).decode()
        self.objects[name] = body
        if self.fail_after:
            raise TimeoutError("response lost")


class Cursor:
    def __init__(self, chunks, source, warning):
        self.chunks = iter(chunks)
        self.source, self.warning = source, warning
        self.result = None
        self.after_read = False
        self.reads = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql, args=None):
        if sql == "SELECT @@server_uuid":
            self.result = (self.source,)
        elif sql.startswith("SET SESSION"):
            self.result = None
        elif sql.startswith("SHOW WARNINGS"):
            self.result = ("Warning",) if self.warning and self.after_read else None
        elif sql.startswith("SELECT audit_log_read"):
            self.reads.append(json.loads(args[0]))
            chunk = next(self.chunks)
            self.result = (chunk if isinstance(chunk, str) else json.dumps(chunk),)
            self.after_read = True
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.result


class Database:
    def __init__(self, chunks, source, warning):
        self.cur = Cursor(chunks, source, warning)
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def cursor(self):
        return self.cur


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = {"STATE_DIR": str(self.root), "MYSQL_HOST": "db.test", "MYSQL_PORT": "3306",
            "MYSQL_SSL_CA": "/fake-ca", "MYSQL_USER_SECRET_OCID": "user-secret",
            "MYSQL_PASSWORD_SECRET_OCID": "pass-secret", "OCI_NAMESPACE": "ns", "OCI_BUCKET": "bucket",
            "OCI_REGION": "example-region-1", "AUDIT_START_TIMESTAMP": "2026-10-28 19:00:00",
            "MAX_BATCHES_PER_CYCLE": "20"}
        self.target = ["ns", "bucket", "example-region-1"]
        self.storage, self.vault = Storage(), Vault()
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def collect(self, chunks, source="uuid-1", warning=False):
        self.db = Database(chunks, source, warning)
        self.connect = Mock(return_value=self.db)
        app.collect(self.cfg, self.storage, self.vault, self.connect)

    def checkpoint(self):
        return json.loads((self.root / "checkpoint.json").read_text())

    def pending(self):
        return self.root / "pending.json.gz"

    def summary(self):
        return json.loads(self.output.getvalue().splitlines()[-1])

    def seed_pending(self):
        self.storage.fail_before = True
        with self.assertRaises(ConnectionError):
            self.collect([[event(0), event(1), None]])
        self.storage.fail_before = False

    def test_original_json_and_numeric_precision_are_preserved(self):
        raw = '[\n{"timestamp":"2026-10-28 19:00:00","id":0,"amount":1.234567890123456789,"unknown":{"keep":true}},null]'
        self.collect([raw])
        text = gzip.decompress(next(iter(self.storage.objects.values()))).decode()
        self.assertIn(raw, text)
        self.assertEqual(json.loads(text)["events"][0]["unknown"], {"keep": True})
        self.assertEqual(self.checkpoint()["last"]["id"], 0)
        self.assertFalse(self.pending().exists())
        self.assertTrue(self.db.closed)

    def test_upload_failure_leaves_one_durable_pending_without_advancing(self):
        self.seed_pending()
        self.assertTrue(self.pending().is_file())
        self.assertEqual(json.loads(gzip.decompress(self.pending().read_bytes()))["checkpoint"]["last"]["id"], 1)
        self.assertIsNone(self.checkpoint()["last"])
        self.assertTrue(self.db.closed)
        self.assertEqual(len(self.db.cur.reads), 1)

    def test_pending_is_sent_before_vault_access_even_if_vault_is_down(self):
        self.seed_pending()
        self.vault.fail = True
        with self.assertRaises(ConnectionError):
            self.collect([])
        self.connect.assert_not_called()
        self.assertEqual(self.checkpoint()["last"]["id"], 1)
        self.assertFalse(self.pending().exists())
        self.assertEqual(len(self.storage.objects), 1)

    def test_lost_upload_response_recovers_using_head_without_overwrite(self):
        self.storage.fail_after = True
        with self.assertRaises(TimeoutError):
            self.collect([[event(0), None]])
        self.assertIsNone(self.checkpoint()["last"])
        self.collect([[event(0), None]])
        self.assertEqual(self.storage.puts, 1)
        self.assertEqual(self.checkpoint()["last"]["id"], 0)
        self.assertFalse(self.pending().exists())
        self.assertEqual(self.summary()["events"], 0)
        self.assertEqual(self.summary()["batches"], 0)
        self.assertTrue(self.summary()["pending_recovered"])
        self.assertEqual(self.summary()["reason"], "no_more_events")

    def test_crash_before_checkpoint_write_preserves_pending(self):
        self.seed_pending()
        with patch.object(app, "save", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                app.upload(self.root, self.target, self.storage)
        self.assertIsNone(self.checkpoint()["last"])
        self.assertTrue(self.pending().exists())
        app.upload(self.root, self.target, self.storage)
        self.assertEqual(self.checkpoint()["last"]["id"], 1)
        self.assertEqual(len(self.storage.objects), 1)

    def test_crash_after_checkpoint_write_before_unlink_is_recoverable(self):
        self.seed_pending()
        with patch.object(Path, "unlink", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                app.upload(self.root, self.target, self.storage)
        self.assertEqual(self.checkpoint()["last"]["id"], 1)
        self.assertTrue(self.pending().exists())
        count = self.storage.puts
        app.upload(self.root, self.target, self.storage)
        self.assertEqual(self.storage.puts, count)
        self.assertFalse(self.pending().exists())

    def test_failed_pending_publication_is_rebuilt_from_unchanged_checkpoint(self):
        replace = app.os.replace
        def fail_pending(src, dst):
            if Path(dst).name == "pending.json.gz":
                raise OSError("crash")
            return replace(src, dst)
        with patch.object(app.os, "replace", side_effect=fail_pending):
            with self.assertRaises(OSError):
                self.collect([[event(0), None]])
        self.assertIsNone(self.checkpoint()["last"])
        self.assertFalse(self.pending().exists())
        self.collect([[event(0), None]])
        self.assertEqual(self.checkpoint()["last"]["id"], 0)

    def test_checkpoint_replace_failure_keeps_previous_json(self):
        self.seed_pending()
        original = (self.root / "checkpoint.json").read_bytes()
        replace = app.os.replace
        def fail_checkpoint(src, dst):
            if Path(dst).name == "checkpoint.json":
                raise OSError("crash")
            return replace(src, dst)
        with patch.object(app.os, "replace", side_effect=fail_checkpoint):
            with self.assertRaises(OSError):
                app.upload(self.root, self.target, self.storage)
        self.assertEqual((self.root / "checkpoint.json").read_bytes(), original)
        self.assertTrue(self.pending().exists())

    def test_remote_checksum_mismatch_does_not_confirm(self):
        self.seed_pending()
        self.storage.wrong_md5 = True
        with self.assertRaises(app.Stop):
            app.upload(self.root, self.target, self.storage)
        self.assertIsNone(self.checkpoint()["last"])
        self.assertTrue(self.pending().exists())

    def test_corrupt_local_pending_is_rejected(self):
        self.seed_pending()
        self.pending().write_bytes(b"not gzip")
        with self.assertRaises(gzip.BadGzipFile):
            app.upload(self.root, self.target, self.storage)
        self.assertIsNone(self.checkpoint()["last"])

    def test_sql_warning_does_not_save_or_confirm_batch(self):
        with self.assertRaises(app.Stop):
            self.collect([[event(0), None]], warning=True)
        self.assertIsNone(self.checkpoint()["last"])
        self.assertFalse(self.pending().exists())
        self.assertTrue(self.db.closed)

    def test_resume_consumes_anchor_then_continues_in_same_session(self):
        self.collect([[event(0), None]])
        self.collect([[event(0)], [event(1), None]])
        self.assertEqual(self.db.cur.reads, [{**app.position(event(0)), "max_array_length": 1}, {"max_array_length": 500}])
        self.assertEqual(self.checkpoint()["last"]["id"], 1)

    def test_end_marker_on_anchor_finishes_without_another_read(self):
        self.collect([[event(0), None]])
        self.output.seek(0)
        self.output.truncate()
        self.collect([[event(0), None]])
        self.assertEqual(len(self.db.cur.reads), 1)
        self.assertTrue(self.db.closed)
        self.assertEqual(self.checkpoint()["last"]["id"], 0)
        self.assertEqual(self.summary()["event"], "finished")
        self.assertEqual(self.summary()["events"], 0)
        self.assertEqual(self.summary()["batches"], 0)
        self.assertEqual(self.summary()["reason"], "no_more_events")

    def test_summary_counts_confirmed_batches_and_reports_duration(self):
        with patch.object(app.time, "monotonic", side_effect=[100.0, 102.5]):
            self.collect([[event(0)], [event(1), event(2), None]])
        self.assertEqual(self.summary(), {"event": "finished", "last": app.position(event(2)),
            "events": 3, "batches": 2, "pending_recovered": False,
            "reason": "no_more_events", "duration_seconds": 2.5})

    def test_empty_read_and_end_marker_at_limit_report_no_more_events(self):
        self.collect([[]])
        self.assertEqual(self.summary()["events"], 0)
        self.assertEqual(self.summary()["batches"], 0)
        self.assertEqual(self.summary()["reason"], "no_more_events")
        self.cfg["MAX_BATCHES_PER_CYCLE"] = "1"
        self.collect([[event(0), None]])
        self.assertEqual(self.summary()["events"], 1)
        self.assertEqual(self.summary()["reason"], "no_more_events")

    def test_both_entrypoints_report_missing_configuration_without_traceback(self):
        source = Path(app.__file__).resolve().parents[1]
        for args in ([str(Path(app.__file__).resolve())], ["-m", "mysql_audit_archive"]):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, *args],
                    env={"PYTHONPATH": str(source)}, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), {"event": "error",
                    "reason": "Configuração ausente ou não preenchida: MYSQL_HOST", "status": None})

    def test_cli_hides_driver_error_details(self):
        with patch.object(app, "main", side_effect=RuntimeError("sensitive password or query")):
            with self.assertRaises(SystemExit) as raised:
                app.cli()
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(self.summary(), {"event": "error", "reason": "RuntimeError", "status": None})
        self.assertNotIn("sensitive", self.output.getvalue())

    def test_invalid_or_unordered_sql_result_does_not_advance(self):
        for raw in ('{"not":"an array"}', '[null,{}]', json.dumps([event(1), event(0)])):
            with self.subTest(raw=raw), self.assertRaises(app.Stop):
                self.collect([raw])
            self.assertIsNone(self.checkpoint()["last"])
            self.assertFalse(self.pending().exists())

    def test_missing_anchor_and_changed_source_do_not_reset_checkpoint(self):
        self.collect([[event(0), None]])
        for source, chunks in (("uuid-1", [[event(2)]]), ("another-uuid", [])):
            with self.subTest(source=source), self.assertRaises(app.Stop):
                self.collect(chunks, source=source)
            self.assertEqual(self.checkpoint()["last"]["id"], 0)

    def test_changed_target_is_rejected_before_fetching_secrets(self):
        self.collect([[event(0), None]])
        count = len(self.vault.calls)
        self.cfg["OCI_BUCKET"] = "another-bucket"
        with self.assertRaises(app.Stop):
            self.collect([])
        self.assertEqual(len(self.vault.calls), count)
        self.connect.assert_not_called()

    def test_credentials_are_loaded_by_ocid_and_password_is_unchanged(self):
        self.collect([[]])
        password = "  p@ss\\word$'á\n "
        self.vault.values["pass-secret"] = password
        self.collect([[event(0), None]])
        self.assertEqual(self.connect.call_args.kwargs["password"], password)
        self.assertTrue(self.connect.call_args.kwargs["ssl_verify_cert"])
        self.assertTrue(self.connect.call_args.kwargs["ssl_verify_identity"])
        self.assertEqual(self.vault.calls, [("user-secret", {}), ("pass-secret", {})] * 2)
        self.assertNotIn(password, self.output.getvalue())
        self.assertNotIn("test-password", (self.root / "checkpoint.json").read_text())

    def local_credentials(self):
        self.cfg.pop("MYSQL_USER_SECRET_OCID")
        self.cfg.pop("MYSQL_PASSWORD_SECRET_OCID")
        self.cfg.update(MYSQL_USER="audit_exporter", MYSQL_PASSWORD="  p@ss\\word$'á\n ")

    def test_local_credentials_collect_and_recover_without_vault(self):
        self.local_credentials()
        self.vault = None
        self.storage.fail_after = True
        with self.assertRaises(TimeoutError):
            self.collect([[event(0), None]])
        self.collect([[event(0), None]])
        self.assertEqual(self.storage.puts, 1)
        self.assertFalse(self.pending().exists())
        self.assertEqual(self.checkpoint()["last"]["id"], 0)
        self.assertEqual(self.connect.call_args.kwargs["password"], self.cfg["MYSQL_PASSWORD"])
        self.assertTrue(self.connect.call_args.kwargs["ssl_verify_identity"])
        self.assertNotIn("p@ss", self.output.getvalue())
        self.assertNotIn("p@ss", (self.root / "checkpoint.json").read_text())
        self.assertNotIn("p@ss", gzip.decompress(next(iter(self.storage.objects.values()))).decode())

    def test_incomplete_or_mixed_credentials_fail_before_external_calls(self):
        self.local_credentials()
        for overrides in ({"MYSQL_PASSWORD": ""}, {"MYSQL_USER": ""},
                          {"MYSQL_PASSWORD": "SUBSTITUA_PELA_SENHA"},
                          {"MYSQL_USER_SECRET_OCID": "user-secret"},
                          {"MYSQL_PASSWORD_SECRET_OCID": "pass-secret"}):
            with self.subTest(overrides=overrides), patch.dict(self.cfg, overrides):
                with self.assertRaises(app.Stop):
                    self.collect([])
                self.connect.assert_not_called()
                self.assertFalse((self.root / "checkpoint.json").exists())
        self.assertEqual(self.vault.calls, [])

    def test_main_creates_vault_client_only_for_secret_configuration(self):
        ca = self.root / "ca.pem"
        ca.touch()
        self.cfg["MYSQL_SSL_CA"] = str(ca)
        for local in (False, True):
            if local:
                self.local_credentials()
            with self.subTest(local=local), patch.dict(app.os.environ, self.cfg, clear=True), \
                    patch.object(app.os, "umask"), \
                    patch.object(app.oci.auth.signers, "InstancePrincipalsSecurityTokenSigner"), \
                    patch.object(app.oci.object_storage, "ObjectStorageClient") as storage, \
                    patch.object(app.oci.secrets, "SecretsClient") as vault, \
                    patch.object(app, "collect") as collect:
                app.main()
                storage.assert_called_once()
                if local:
                    vault.assert_not_called()
                    self.assertIsNone(collect.call_args.args[2])
                else:
                    vault.assert_called_once()
                    self.assertIs(collect.call_args.args[2], vault.return_value)

    def test_vault_failure_or_empty_secret_prevents_mysql_connection(self):
        self.vault.fail = True
        with self.assertRaises(ConnectionError):
            self.collect([])
        self.connect.assert_not_called()
        self.assertFalse((self.root / "checkpoint.json").exists())
        self.vault.fail = False
        self.vault.values["pass-secret"] = ""
        with self.assertRaises(app.Stop):
            self.collect([])
        self.connect.assert_not_called()

    def test_limit_and_exclusive_lock(self):
        self.cfg["MAX_BATCHES_PER_CYCLE"] = "1"
        self.collect([[event(0)], [event(1)]])
        self.assertEqual(len(self.db.cur.reads), 1)
        self.assertEqual(self.checkpoint()["last"]["id"], 0)
        self.assertEqual(self.summary()["events"], 1)
        self.assertEqual(self.summary()["batches"], 1)
        self.assertEqual(self.summary()["reason"], "batch_limit")
        with (self.root / "collector.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.collect([])

    def test_real_sdk_adapter_uses_create_only_put_and_secret_by_ocid(self):
        import oci
        self.seed_pending()
        signer = object.__new__(oci.auth.signers.InstancePrincipalsSecurityTokenSigner)
        storage = oci.object_storage.ObjectStorageClient({"region": "example-region-1"}, signer=signer)
        body = self.pending().read_bytes()
        calls = []
        def call_api(*args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise NotFound()
            return SimpleNamespace(headers={"content-length": str(len(body)), "storage-tier": "Archive",
                "content-md5": base64.b64encode(hashlib.md5(body).digest()).decode()})
        storage.base_client.call_api = call_api
        app.upload(self.root, self.target, storage)
        self.assertEqual([x["method"] for x in calls], ["HEAD", "PUT", "HEAD"])
        self.assertEqual(calls[1]["header_params"]["if-none-match"], "*")
        self.assertEqual(calls[1]["header_params"]["storage-tier"], "Archive")
        secrets = oci.secrets.SecretsClient({"region": "example-region-1"}, signer=signer,
                                          retry_strategy=oci.retry.NoneRetryStrategy())
        get_bundle = Mock(return_value=SimpleNamespace(data=oci.secrets.models.SecretBundle(
            secret_bundle_content=oci.secrets.models.Base64SecretBundleContentDetails(
                content=base64.b64encode(b"audit_exporter").decode()))))
        secrets.base_client.call_api = get_bundle
        self.assertEqual(app.secret(secrets, "user-secret"), "audit_exporter")
        self.assertIsNone(get_bundle.call_args.kwargs["query_params"].get("stage"))
        self.assertIsNone(get_bundle.call_args.kwargs["query_params"].get("versionNumber"))
        self.assertIsNone(get_bundle.call_args.kwargs["query_params"].get("secretVersionName"))


if __name__ == "__main__":
    unittest.main()
