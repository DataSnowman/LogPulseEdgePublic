"""Local-only regression tests for durable notebook and framing jobs."""

import copy
import json
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

try:
    from . import deploy_notebooks as nb, frame_model as framing, run_notebooks as runner
    from .deployment_state import CheckpointStore, fingerprint
except ImportError:
    import deploy_notebooks as nb
    import frame_model as framing
    import run_notebooks as runner
    from deployment_state import CheckpointStore, fingerprint


WORKSPACE = "11111111-1111-4111-8111-111111111111"
LAKEHOUSE = "22222222-2222-4222-8222-222222222222"
MODEL = "33333333-3333-4333-8333-333333333333"
TARGETS = {
    "tenant_id": "44444444-4444-4444-8444-444444444444",
    "capacity": {"id": "55555555-5555-4555-8555-555555555555"},
    "ml_workspace": {"id": WORKSPACE}, "lakehouse": {"id": LAKEHOUSE},
    "items": {"analytics_model": {"id": MODEL, "definition_sha256": "a" * 64}},
}
ITEMS = [{"id": f"66666666-6666-4666-8666-{index:012d}", "displayName": name}
         for index, name in enumerate(runner.SEQUENCE)]


class Fixture(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).resolve().parent / (".checkpoint-test-" + uuid4().hex)
        self.directory.mkdir()
        self.addCleanup(shutil.rmtree, self.directory)
        self.path = self.directory / "state.json"
        self.addCleanup(patch.stopall)
        patch.object(nb.time, "sleep").start()

    def state(self, name):
        return json.loads(self.path.read_text(encoding="utf-8"))["records"][name]


class StoreTests(Fixture):
    def test_workspace_alias_without_id_falls_back_to_ml_workspace(self):
        CheckpointStore(self.path, TARGETS).put("stage", {}, "complete", {"id": "result"})
        for workspace in ({"displayName": "Workspace"}, {"id": None}, {"id": ""}, {"id": "  "}):
            with self.subTest(workspace=workspace):
                targets = {**TARGETS, "workspace": workspace}
                self.assertEqual(CheckpointStore(self.path, targets).get("stage", {})["result"]["id"], "result")
        targets = {**TARGETS, "workspace": {"id": f" {WORKSPACE.upper()} "}}
        self.assertIsNotNone(CheckpointStore(self.path, targets).get("stage", {}))

    def test_conflicting_workspace_aliases_rejected_without_changing_checkpoint(self):
        CheckpointStore(self.path, TARGETS).put("stage", {}, "running")
        original = self.path.read_text(encoding="utf-8")
        targets = {**TARGETS, "workspace": {"id": str(uuid4())}}
        for path in (None, self.path):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "Inconsistent target identity"):
                    CheckpointStore(path, targets)
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

    def test_roundtrip_fingerprints_and_target_binding(self):
        store = CheckpointStore(self.path, TARGETS)
        store.put("stage", {"b": 2, "a": 1}, "complete", {"id": "result"})
        targets = copy.deepcopy(TARGETS)
        targets["ml_workspace"]["id"] = WORKSPACE.upper()
        targets["ml_workspace"]["displayName"] = "renamed"
        targets["items"] = {"unrelated": "updated"}
        resumed = CheckpointStore(self.path, targets)
        self.assertEqual(resumed.get("stage", {"a": 1, "b": 2})["result"]["id"], "result")
        self.assertEqual(fingerprint({"a": 1, "b": 2}), fingerprint({"b": 2, "a": 1}))
        self.assertIsNone(resumed.get("stage", {"a": 2}))
        with self.assertRaisesRegex(ValueError, "inputs changed"):
            resumed.get("stage", {"a": 2}, strict=True)
        targets["capacity"]["id"] = str(uuid4())
        with self.assertRaisesRegex(ValueError, "target identity changed"):
            CheckpointStore(self.path, targets)

    def test_malformed_and_unsupported_state_are_not_overwritten(self):
        for value in ("not json", "[]", '{"version": 999}', '{"version":1,"target_identity":[],"records":{}}'):
            self.path.write_text(value, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Malformed checkpoint"):
                CheckpointStore(self.path, TARGETS)
            self.assertEqual(self.path.read_text(encoding="utf-8"), value)

    def test_parallel_callbacks_persist_all_results(self):
        store = CheckpointStore(self.path, TARGETS)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: store.put(str(i), {"i": i}, "complete", {"i": i}), range(20)))
        resumed = CheckpointStore(self.path, TARGETS)
        self.assertEqual([resumed.get(str(i), {"i": i})["result"]["i"] for i in range(20)], list(range(20)))

    def test_peek_and_get_return_details_without_exposing_mutable_state(self):
        store = CheckpointStore(None, TARGETS)
        store.put("stage", {"source": 1}, "running", remote_sha256="digest", pending={"id": "job"})
        record = store.peek("stage")
        self.assertEqual(record["remote_sha256"], "digest")
        self.assertEqual(record["result"], {})
        self.assertEqual(store.get("stage", {"source": 1})["remote_sha256"], "digest")
        record["pending"]["id"] = "changed"
        self.assertEqual(store.peek("stage")["pending"]["id"], "job")
        self.assertIsNone(store.peek("absent"))

    def test_failed_atomic_save_does_not_change_in_memory_record(self):
        store = CheckpointStore(self.path, TARGETS)
        store.put("stage", {}, "running")
        module = __import__(CheckpointStore.__module__, fromlist=["write_json_atomic"])
        with patch.object(module, "write_json_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.put("stage", {}, "complete", {})
        self.assertEqual(store.get("stage", {})["status"], "running")
        self.assertEqual(CheckpointStore(self.path, TARGETS).get("stage", {})["status"], "running")


class RunnerInventoryTests(Fixture):
    def setUp(self):
        super().setUp()
        patch.object(nb, "FabricClient", return_value=SimpleNamespace()).start()
        patch.object(nb, "_target_resources",
                     return_value=({}, {}, {"displayName": "Lakehouse"}, WORKSPACE, LAKEHOUSE)).start()
        self.config = patch.object(nb, "_read_remote_config", return_value={"config": "v1"}).start()
        self.run = patch.object(nb, "_run_notebook", return_value={"status": "Completed"}).start()

    def test_duplicate_requested_name_stops_before_any_job_or_config_read(self):
        duplicate = {**ITEMS[1], "id": str(uuid4())}
        with patch.object(nb, "_list_notebooks", return_value=[*ITEMS, duplicate]):
            with self.assertRaisesRegex(RuntimeError, "Multiple deployed notebooks"):
                runner.run_all(TARGETS, tuple(item["displayName"] for item in ITEMS), checkpoint=self.path)
        self.run.assert_not_called()
        self.config.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_duplicate_unrequested_names_do_not_block_unique_requested_notebook(self):
        duplicate = {**ITEMS[1], "id": str(uuid4())}
        with patch.object(nb, "_list_notebooks", return_value=[*ITEMS, duplicate]):
            result = runner.run_all(TARGETS, (ITEMS[0]["displayName"],), checkpoint=self.path)
        self.assertEqual(len(result["runs"]), 1)
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[3]["id"], ITEMS[0]["id"])


class NotebookClient:
    tokens = object()

    def __init__(self):
        self.jobs = {}
        self.posts = []
        self.gets = []
        self.fail_items = set()
        self.crash = False
        self.location_override = None
        self.poll_error = None
        self.initial_status = "Completed"

    validate_url = staticmethod(nb.FabricClient.validate_url)

    def list_jobs(self, client, workspace, item):
        return [dict(job) for job in self.jobs.values() if job["itemId"] == item]

    def request(self, method, url, payload):
        if method != "POST" or "jobType=RunNotebook" not in url:
            raise AssertionError(f"Unexpected request: {method}")
        item = url.split("/items/")[1].split("/")[0]
        self.posts.append(item)
        identifier = str(uuid4())
        self.jobs[identifier] = {
            "id": identifier, "jobType": "RunNotebook", "itemId": item, "workspaceId": WORKSPACE,
            "status": "Failed" if item in self.fail_items else self.initial_status,
        }
        if self.crash:
            raise RuntimeError("response lost after acceptance")
        location = url.split("?")[0] + "/" + identifier
        return SimpleNamespace(status=202, headers={"Location": self.location_override or location}, body=None)

    def get(self, url):
        self.gets.append(url)
        if self.poll_error:
            error, self.poll_error = self.poll_error, None
            raise error
        identifier = url.rsplit("/", 1)[-1]
        if identifier not in self.jobs:
            raise nb.FabricApiError(404, url, "missing")
        return SimpleNamespace(status=200, headers={}, body=dict(self.jobs[identifier]))


class NotebookTests(Fixture):
    def setUp(self):
        super().setUp()
        self.client = NotebookClient()
        self.definition = {"cells": [{"cell_type": "code", "source": ["print('hello')"], "metadata": {}}],
                           "metadata": {"dependencies": {"lakehouse": LAKEHOUSE}}}
        patch.object(nb, "_get_definition", side_effect=lambda *args: (copy.deepcopy(self.definition), [])).start()
        patch.object(nb, "_list_jobs", side_effect=self.client.list_jobs).start()

    def run_job(self, item=None, **kwargs):
        return nb._run_notebook(
            self.client, WORKSPACE, LAKEHOUSE, item or ITEMS[0], "Lakehouse",
            checkpoint=CheckpointStore(self.path, TARGETS), inputs=kwargs.pop("inputs", {"wheel": "v1"}), **kwargs,
        )

    def test_accepted_location_is_saved_before_validation(self):
        self.client.location_override = "https://untrusted.invalid/job"
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "Location is invalid"):
                self.run_job()
        self.assertEqual(len(self.client.posts), 1)
        record = self.state("notebook:" + ITEMS[0]["displayName"])
        self.assertEqual(record["status"], "running")
        self.assertEqual(record["location"], self.client.location_override)
        self.assertFalse(self.client.gets)

    def test_lost_response_reconciles_one_job_without_resubmitting(self):
        self.client.crash = True
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.run_job()
        self.assertEqual(self.state("notebook:" + ITEMS[0]["displayName"])["status"], "submitting")
        self.client.crash = False
        self.assertEqual(self.run_job()["status"], "Completed")
        self.assertEqual(len(self.client.posts), 1)

    def test_lost_response_zero_or_multiple_candidates_never_resubmits(self):
        self.client.crash = True
        with self.assertRaises(RuntimeError):
            self.run_job()
        identifier, job = next(iter(self.client.jobs.items()))
        self.client.jobs.clear()
        for count in (0, 2):
            if count:
                self.client.jobs[identifier] = job
                other = str(uuid4())
                self.client.jobs[other] = {**job, "id": other}
            with self.assertRaisesRegex(RuntimeError, f"found {count} candidates"):
                self.run_job(retry_failed=True)
        self.assertEqual(len(self.client.posts), 1)

    def test_resume_sequence_skips_successes_and_requires_explicit_failed_retry(self):
        patch.object(nb, "FabricClient", return_value=self.client).start()
        patch.object(nb, "_target_resources",
                     return_value=({}, {}, {"displayName": "Lakehouse"}, WORKSPACE, LAKEHOUSE)).start()
        patch.object(nb, "_list_notebooks", return_value=ITEMS).start()
        patch.object(nb, "_read_remote_config", return_value={"config": "v1"}).start()
        self.client.fail_items.add(ITEMS[2]["id"])
        names = tuple(item["displayName"] for item in ITEMS[:3])
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "retry-failed"):
                runner.run_all(TARGETS, names, checkpoint=self.path, inputs_fingerprint="wheel-data-v1")
        self.assertEqual(self.client.posts, [item["id"] for item in ITEMS[:3]])
        self.client.fail_items.clear()
        runner.run_all(TARGETS, names, checkpoint=self.path, retry_failed=True, inputs_fingerprint="wheel-data-v1")
        self.assertEqual(self.client.posts, [item["id"] for item in ITEMS[:3]] + [ITEMS[2]["id"]])

    def test_poll_failure_reconnects_to_same_job(self):
        self.client.poll_error = RuntimeError("temporary polling failure")
        with self.assertRaisesRegex(RuntimeError, "polling failure"):
            self.run_job()
        record = self.state("notebook:" + ITEMS[0]["displayName"])
        self.assertEqual(record["status"], "running")
        self.run_job()
        self.assertEqual(len(self.client.posts), 1)
        self.assertEqual(self.client.gets[-1], record["location"])

    def test_active_job_is_attached_and_checkpointed_without_post(self):
        identifier = str(uuid4())
        self.client.jobs[identifier] = {
            "id": identifier, "jobType": "RunNotebook", "status": "InProgress",
            "itemId": ITEMS[0]["id"], "workspaceId": WORKSPACE,
        }
        self.client.poll_error = RuntimeError("interrupt polling")
        with self.assertRaisesRegex(RuntimeError, "interrupt polling"):
            self.run_job()
        self.client.jobs[identifier]["status"] = "Completed"
        self.assertEqual(self.run_job()["id"], identifier)
        self.assertFalse(self.client.posts)

    def test_definition_or_external_input_changes_stop_even_with_retry(self):
        self.run_job()
        for changed in ("source", "metadata", "inputs"):
            with self.subTest(changed=changed):
                original = copy.deepcopy(self.definition)
                kwargs = {}
                if changed == "source":
                    self.definition["cells"][0]["source"] = ["changed()"]
                elif changed == "metadata":
                    self.definition["metadata"]["environment"] = "changed"
                else:
                    kwargs["inputs"] = {"wheel": "v2"}
                with self.assertRaisesRegex(ValueError, "inputs changed"):
                    self.run_job(retry_failed=True, **kwargs)
                self.definition = original
        self.assertEqual(len(self.client.posts), 1)

    def test_outputs_and_execution_counts_do_not_change_fingerprint(self):
        self.run_job()
        self.definition["cells"][0].update(outputs=[{"text": "runtime output"}], execution_count=9)
        self.definition["cells"][0]["metadata"]["execution"] = {"duration": 12}
        self.definition["cells"][0]["metadata"]["microsoft"] = {"executionInfo": {"lastRun": "now"}}
        self.definition["metadata"]["executionInfo"] = {"sessionId": "new-session"}
        self.definition["metadata"]["language_info"] = {"version": "runtime-discovered"}
        self.definition["cells"].insert(0, {"cell_type": "markdown", "source": ["Documentation change"]})
        self.run_job()
        self.assertEqual(len(self.client.posts), 1)

    def test_accepted_location_credentials_are_not_persisted_or_reported(self):
        self.client.location_override = "https://user:secret@api.fabric.microsoft.com/job?token=credential"
        with self.assertRaisesRegex(RuntimeError, "Location is invalid") as error:
            self.run_job()
        for secret in ("secret", "credential"):
            self.assertNotIn(secret, str(error.exception))
            self.assertNotIn(secret, self.path.read_text(encoding="utf-8"))

    def test_completed_job_must_still_exist_and_match_identity(self):
        self.run_job()
        identifier, job = next(iter(self.client.jobs.items()))
        job["itemId"] = str(uuid4())
        with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
            self.run_job()
        del self.client.jobs[identifier]
        with self.assertRaisesRegex(RuntimeError, "deleted or is missing"):
            self.run_job()
        self.assertEqual(len(self.client.posts), 1)


class RefreshAPI:
    def __init__(self):
        self.jobs = []
        self.posts = 0
        self.crash = False
        self.location_override = None
        self.initial_status = "Completed"
        self.service_exception = None
        self.poll_error = False

    def __call__(self, tokens, method, path, body=None, *, include_headers=False):
        if method == "GET":
            if self.poll_error:
                self.poll_error = False
                raise RuntimeError("refresh polling unavailable")
            return 200, {"value": copy.deepcopy(self.jobs)}
        if method != "POST":
            raise AssertionError("Unexpected method")
        self.posts += 1
        identifier = str(uuid4())
        job = {"requestId": identifier, "status": self.initial_status, "refreshType": "DirectLakeFraming"}
        if self.service_exception:
            job["serviceExceptionJson"] = json.dumps({"errorDescription": self.service_exception})
        self.jobs.insert(0, job)
        if self.crash:
            raise RuntimeError("refresh response lost")
        location = framing.POWERBI + path + "/" + identifier
        return 202, {}, {"Location": self.location_override or location}


class FramingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.api = RefreshAPI()
        self.targets = copy.deepcopy(TARGETS)
        patch.object(nb, "FabricClient", return_value=SimpleNamespace(tokens=object())).start()
        patch.object(nb, "_get_pages", return_value=[
            {"id": MODEL, "type": "SemanticModel", "displayName": framing.MODEL},
        ]).start()
        patch.object(framing, "pbi", side_effect=self.api).start()

    def frame(self):
        return framing.frame(self.targets, framing.MODEL, checkpoint=self.path)

    def test_completed_refresh_is_verified_by_exact_id_not_latest(self):
        first = self.frame()
        unrelated = {"requestId": str(uuid4()), "status": "Failed"}
        self.api.jobs.insert(0, unrelated)
        self.assertEqual(self.frame()["request_id"], first["request_id"])
        self.assertEqual(self.api.posts, 1)

    def test_lost_response_reconciles_and_never_resubmits(self):
        self.api.crash = True
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.frame()
        self.api.crash = False
        self.frame()
        self.assertEqual(self.api.posts, 1)

    def test_uncertain_refresh_with_zero_or_multiple_candidates_stops(self):
        self.api.crash = True
        with self.assertRaises(RuntimeError):
            self.frame()
        job = self.api.jobs.pop()
        with self.assertRaisesRegex(RuntimeError, "found 0 candidates"):
            self.frame()
        self.api.jobs = [job, {**job, "requestId": str(uuid4())}]
        with self.assertRaisesRegex(RuntimeError, "found 2 candidates"):
            self.frame()
        self.assertEqual(self.api.posts, 1)

    def test_invalid_accepted_location_is_saved_before_validation(self):
        self.api.location_override = "https://untrusted.invalid/refresh"
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "Location is invalid"):
                self.frame()
        self.assertEqual(self.state("direct-lake-framing")["location"], self.api.location_override)
        self.assertEqual(self.api.posts, 1)

    def test_accepted_refresh_location_credentials_are_redacted(self):
        self.api.location_override = "https://user:secret@api.powerbi.com/refresh?token=credential"
        with self.assertRaisesRegex(RuntimeError, "Location is invalid") as error:
            self.frame()
        for secret in ("secret", "credential"):
            self.assertNotIn(secret, str(error.exception))
            self.assertNotIn(secret, self.path.read_text(encoding="utf-8"))

    def test_inflight_resume_ignores_unrelated_latest_refresh(self):
        self.api.initial_status = "Unknown"
        original = self.api.__call__

        def interrupt_after_submit(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[1] == "POST":
                self.api.poll_error = True
            return result

        with patch.object(framing, "pbi", side_effect=interrupt_after_submit):
            with self.assertRaisesRegex(RuntimeError, "polling unavailable"):
                self.frame()
        tracked = self.api.jobs[0]
        self.api.jobs.insert(0, {"requestId": str(uuid4()), "status": "Completed"})
        tracked["status"] = "Completed"
        result = self.frame()
        self.assertEqual(result["request_id"], tracked["requestId"])
        self.assertEqual(self.api.posts, 1)

    def test_failed_refresh_never_automatically_retries(self):
        self.api.initial_status = "Failed"
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, r"NEW FRAMING CHECKPOINT \(--checkpoint <new-path>\)") as error:
                self.frame()
            self.assertIn("frame_model.py only", str(error.exception))
            self.assertIn("do not restart the full deployment", str(error.exception))
        self.assertEqual(self.state("direct-lake-framing")["status"], "failed")
        self.assertEqual(self.api.posts, 1)

    def test_missing_source_tables_are_reported_as_not_ready(self):
        job = {"serviceExceptionJson": json.dumps({"errorDescription":
               "one or multiple source tables either do not exist or access was denied: '<oii>batch_predictions</oii>'"})}
        self.assertEqual(framing.missing_tables(job), ["batch_predictions"])
        self.assertEqual(framing.missing_tables({"serviceExceptionJson": "{\"errorDescription\": \"other\"}"}), [])
        self.assertEqual(framing.missing_tables({}), [])

    def test_failed_refresh_for_missing_tables_signals_not_ready_exit_code(self):
        self.api.initial_status = "Failed"
        self.api.service_exception = "source tables either do not exist or access was denied: '<oii>batch_predictions</oii>'"
        with self.assertRaisesRegex(framing.TablesNotReady, "batch_predictions"):
            self.frame()
        self.assertEqual(self.state("direct-lake-framing")["status"], "failed")
        with patch.object(framing, "frame", side_effect=framing.TablesNotReady("not visible")), \
                patch("sys.argv", ["frame_model.py"]):
            self.assertEqual(framing.main(), 3)

    def test_completed_refresh_missing_from_history_stops(self):
        self.frame()
        self.api.jobs.clear()
        with self.assertRaisesRegex(RuntimeError, "missing or deleted"):
            self.frame()
        self.assertEqual(self.api.posts, 1)

    def test_definition_change_allows_new_refresh_only_after_old_completion(self):
        self.frame()
        self.targets["items"]["analytics_model"]["definition_sha256"] = "b" * 64
        self.frame()
        self.assertEqual(self.api.posts, 2)

    def test_definition_change_while_old_submission_uncertain_never_overlaps(self):
        self.api.crash = True
        self.api.initial_status = "Unknown"
        with self.assertRaises(RuntimeError):
            self.frame()
        self.targets["items"]["analytics_model"]["definition_sha256"] = "b" * 64
        with self.assertRaisesRegex(RuntimeError, "still in flight"):
            self.frame()
        self.assertEqual(self.api.posts, 1)


if __name__ == "__main__":
    unittest.main()
