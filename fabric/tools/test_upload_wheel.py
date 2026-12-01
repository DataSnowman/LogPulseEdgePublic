import io
import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.core.pipeline.transport import HttpResponse, HttpTransport
from azure.storage.filedatalake import FileSystemClient
from requests.structures import CaseInsensitiveDict

import upload_wheel as files
from deployment_state import CheckpointStore


WORKSPACE = "11111111-1111-4111-8111-111111111111"
LAKEHOUSE = "22222222-2222-4222-8222-222222222222"
STORAGE = (
    "--account-name", "onelake",
    "--blob-endpoint", "https://onelake.dfs.fabric.microsoft.com",
    "--auth-mode", "login", "--file-system", WORKSPACE,
)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.sdk = patch("azure.storage.filedatalake.FileSystemClient").start()
        self.cli = patch.object(files, "run_az", side_effect=AssertionError("Unexpected CLI launch")).start()
        patch.object(files, "_STORAGE_CLIENTS", threading.local()).start()
        self.addCleanup(patch.stopall)
        self.filesystem = self.sdk.return_value
        self.remote = self.filesystem.get_file_client.return_value
        self.remote.get_file_properties.return_value = {"etag": '"verified"', "size": len(b"existing pilot bytes")}
        self.stderr = io.StringIO()
        self.log = redirect_stderr(self.stderr)
        self.log.__enter__()
        self.addCleanup(self.log.__exit__, None, None, None)

    def test_copy_uploads_without_overwrite_and_checks_remote_bytes(self):
        content = b"existing pilot bytes"
        self.remote.exists.return_value = False
        self.filesystem.get_directory_client.return_value.exists.return_value = False
        self.remote.upload_data.side_effect = lambda stream, **kwargs: self.assertEqual(stream.read(), content)
        self.remote.download_file.return_value.readinto.side_effect = lambda stream: stream.write(content)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "pilot.parquet"
            source.write_bytes(content)
            result = files.copy_file(list(STORAGE), LAKEHOUSE, source, "Files/pilot.parquet")
        self.assertEqual(result["state"], "uploaded")
        self.assertTrue(result["readback_verified"])
        self.remote.create_file.assert_called_once_with(if_none_match="*")
        self.remote.flush_data.assert_called_once_with(
            len(content), if_match=self.remote.create_file.return_value["etag"])
        self.filesystem.get_directory_client.return_value.create_directory.assert_called_once()
        self.sdk.assert_called_once()
        self.cli.assert_not_called()
        self.assertIn("Timing OneLake file upload:", self.stderr.getvalue())

    def test_reused_file_is_not_uploaded_and_mismatched_bytes_fail(self):
        self.remote.exists.return_value = True
        self.remote.download_file.return_value.readinto.side_effect = lambda stream: stream.write(b"different")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "pilot.parquet"
            source.write_bytes(b"approved")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                files.copy_file(list(STORAGE), LAKEHOUSE, source, "Files/pilot.parquet")
        self.remote.upload_data.assert_not_called()
        self.filesystem.get_directory_client.assert_not_called()

    def test_checkpointed_file_uses_metadata_instead_of_repeating_transfer(self):
        content = b"existing pilot bytes"
        self.remote.exists.return_value = False
        self.remote.download_file.return_value.readinto.side_effect = lambda stream: stream.write(content)
        checkpoint = CheckpointStore(None, {})
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "pilot.parquet"
            source.write_bytes(content)
            files.copy_file(list(STORAGE), LAKEHOUSE, source, "Files/pilot.parquet", checkpoint=checkpoint)
            self.remote.exists.return_value = True
            self.remote.download_file.reset_mock()
            self.remote.upload_data.reset_mock()
            result = files.copy_file(list(STORAGE), LAKEHOUSE, source, "Files/pilot.parquet", checkpoint=checkpoint)
            self.assertEqual(result["state"], "checkpoint-reused")
            self.remote.download_file.assert_not_called()
            self.remote.upload_data.assert_not_called()

            self.remote.get_file_properties.return_value = {"etag": '"operator-change"', "size": len(content)}
            self.remote.download_file.return_value.readinto.side_effect = lambda stream: stream.write(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                files.copy_file(list(STORAGE), LAKEHOUSE, source, "Files/pilot.parquet", checkpoint=checkpoint)
            self.remote.upload_data.assert_not_called()

    def test_lists_all_pages_and_retains_missing_path_error_code(self):
        self.filesystem.get_paths.return_value = iter([
            SimpleNamespace(name=f"{LAKEHOUSE}/Tables/dbo/LogRecords/_delta_log/000.json"),
            SimpleNamespace(name=f"{LAKEHOUSE}/Tables/dbo/LogRecords/_delta_log/001.json"),
        ])
        result = files.az("storage", "fs", "file", "list", *STORAGE, "--path", "delta", "--recursive", "false")
        self.assertEqual(len(result), 2)
        self.assertTrue(result[1]["name"].endswith("001.json"))
        self.filesystem.get_paths.assert_called_once_with(path="delta", recursive=False)

        def missing_page():
            raise ResourceNotFoundError(message="PathNotFound", error_code="PathNotFound")
            yield

        self.filesystem.get_paths.return_value = missing_page()
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            files.az("storage", "fs", "file", "list", *STORAGE, "--path", "delta", "--recursive", "false")
        self.assertIn("PathNotFound", caught.exception.stderr)

    def test_permission_error_is_not_treated_as_missing(self):
        self.remote.exists.side_effect = HttpResponseError(message="AuthorizationPermissionMismatch")
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            files.az("storage", "fs", "file", "exists", *STORAGE, "--path", "file")
        self.assertIn("AuthorizationPermissionMismatch", caught.exception.stderr)

    def test_overwrite_and_untrusted_endpoints_are_rejected_before_client_creation(self):
        for endpoint in (
            "http://onelake.dfs.fabric.microsoft.com",
            "https://onelake.dfs.fabric.microsoft.com.attacker.invalid",
            "https://onelake.dfs.fabric.microsoft.com?secret=value",
            "https://user@onelake.dfs.fabric.microsoft.com",
        ):
            options = list(STORAGE)
            options[3] = endpoint
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(ValueError, "endpoint"):
                files.az("storage", "fs", "file", "exists", *options, "--path", "file")
        with self.assertRaisesRegex(ValueError, "must not overwrite"):
            files.az(
                "storage", "fs", "file", "upload", *STORAGE,
                "--path", "file", "--source", "unused", "--overwrite", "true",
            )
        self.sdk.assert_not_called()

    def test_regional_endpoint_is_preserved(self):
        options = list(STORAGE)
        options[3] = "https://westus-onelake.dfs.fabric.microsoft.com"
        files.az("storage", "fs", "directory", "exists", *options, "--name", "Files")
        self.assertEqual(self.sdk.call_args.kwargs["account_url"], options[3])


class TokenTests(unittest.TestCase):
    def test_workers_share_one_token_and_refresh_before_expiry(self):
        credential = files.StorageCredential()
        responses = [
            SimpleNamespace(stdout=json.dumps({"accessToken": "first", "expires_on": 5000})),
            SimpleNamespace(stdout=json.dumps({"accessToken": "second", "expires_on": 9000})),
        ]
        with patch.object(files, "run_az", side_effect=responses) as cli, patch.object(files.time, "time", return_value=1000) as clock:
            with ThreadPoolExecutor(max_workers=10) as pool:
                tokens = list(pool.map(
                    lambda _: credential.get_token("https://storage.azure.com/.default"), range(30),
                ))
            self.assertTrue(all(token.token == "first" and token.expires_on == 5000 for token in tokens))
            self.assertEqual(cli.call_count, 1)
            clock.return_value = 4900
            self.assertEqual(credential.get_token("https://storage.azure.com/.default").token, "second")
            self.assertEqual(cli.call_count, 2)
        with self.assertRaisesRegex(ValueError, "scope"):
            credential.get_token("https://untrusted.invalid/.default")

    def test_cli_timing_logs_failure_without_logging_token_arguments(self):
        with patch.object(files, "_az_command", return_value=["az"]), patch.object(
            files.subprocess, "run", side_effect=subprocess.TimeoutExpired("az", 60),
        ), redirect_stderr(io.StringIO()) as log:
            with self.assertRaises(subprocess.TimeoutExpired):
                files.run_az("account", "get-access-token", "--resource", "private-resource")
        self.assertIn("Timing Azure CLI account get-access-token:", log.getvalue())
        self.assertNotIn("private-resource", log.getvalue())


class EmptyResponse(HttpResponse):
    def __init__(self, request):
        super().__init__(request, None)
        self.status_code = 201 if request.method == "PUT" else 200 if "action=flush" in request.url else 202
        self.headers = CaseInsensitiveDict({
            "ETag": '"version"', "Last-Modified": "Tue, 24 Nov 2026 12:00:00 GMT",
        })

    def body(self):
        return b""


class RecordingTransport(HttpTransport):
    def __init__(self, *, create_conflict=False):
        self.requests = []
        self.create_conflict = create_conflict

    def open(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def send(self, request, **kwargs):
        self.requests.append(SimpleNamespace(
            method=request.method, url=request.url, headers=dict(request.headers),
        ))
        response = EmptyResponse(request)
        if self.create_conflict and request.method == "PUT":
            response.status_code = 409
            response.headers["x-ms-error-code"] = "PathAlreadyExists"
        return response


class SdkContractTests(unittest.TestCase):
    def test_real_sdk_upload_uses_onelake_and_conditional_create_without_cli(self):
        transport = RecordingTransport()
        credential = files.StorageCredential()
        credential.tokens._tokens["https://storage.azure.com/"] = ("test-token", 9999999999)

        def client(**kwargs):
            return FileSystemClient(**kwargs, transport=transport)

        with patch.object(files, "_STORAGE_CLIENTS", threading.local()), patch.object(
            files, "_STORAGE_CREDENTIAL", credential,
        ), patch("azure.storage.filedatalake.FileSystemClient", side_effect=client), patch.object(
            files, "run_az", side_effect=AssertionError("Unexpected CLI launch"),
        ), tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            source = Path(directory) / "file"
            source.write_bytes(b"pilot")
            files.az(
                "storage", "fs", "file", "upload", *STORAGE,
                "--path", f"{LAKEHOUSE}/Files/pilot.txt", "--source", str(source), "--overwrite", "false",
            )
        create = transport.requests[0]
        self.assertEqual(create.method, "PUT")
        self.assertEqual(create.headers["If-None-Match"], "*")
        self.assertIn(f"https://onelake.dfs.fabric.microsoft.com/{WORKSPACE}/{LAKEHOUSE}/Files/pilot.txt", create.url)
        self.assertTrue(any("action=append" in request.url for request in transport.requests))
        self.assertTrue(any("action=flush" in request.url for request in transport.requests))
        flush = transport.requests[-1]
        self.assertEqual(flush.headers["If-Match"], '"version"')

    def test_existing_remote_file_prevents_append_and_flush(self):
        transport = RecordingTransport(create_conflict=True)
        credential = files.StorageCredential()
        credential.tokens._tokens["https://storage.azure.com/"] = ("test-token", 9999999999)

        def client(**kwargs):
            return FileSystemClient(**kwargs, transport=transport)

        with patch.object(files, "_STORAGE_CLIENTS", threading.local()), patch.object(
            files, "_STORAGE_CREDENTIAL", credential,
        ), patch("azure.storage.filedatalake.FileSystemClient", side_effect=client), tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "file"
            source.write_bytes(b"pilot")
            with self.assertRaises(subprocess.CalledProcessError) as caught, redirect_stderr(io.StringIO()):
                files.az(
                    "storage", "fs", "file", "upload", *STORAGE,
                    "--path", f"{LAKEHOUSE}/Files/pilot.txt", "--source", str(source), "--overwrite", "false",
                )
        self.assertIn("PathAlreadyExists", caught.exception.stderr)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0].method, "PUT")


if __name__ == "__main__":
    unittest.main()
