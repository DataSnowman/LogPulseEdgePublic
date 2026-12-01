import io
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import deploy_analytics as analytics
import deploy_ml_artifacts as ml
import preload_logs as preload
from deployment_state import CheckpointStore


WORKSPACE = "11111111-1111-4111-8111-111111111111"
LAKEHOUSE = "22222222-2222-4222-8222-222222222222"
TARGETS = {
    "tenant_id": "33333333-3333-4333-8333-333333333333",
    "capacity": {"id": "44444444-4444-4444-8444-444444444444"},
    "workspace": {"id": WORKSPACE}, "app_workspace": {"id": WORKSPACE},
    "ml_workspace": {"id": WORKSPACE}, "lakehouse": {"id": LAKEHOUSE},
}


class MirrorCheckpointTests(unittest.TestCase):
    def test_mirror_wait_never_reenters_artifact_or_notebook_upload(self):
        for error, expected_calls, expected_state in (
            (ml.PrerequisiteMissing("mirror lag"), 2, "verified"),
            (RuntimeError("permission denied"), 1, "partial"),
        ):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                root = Path(directory)
                (root / "fabric/build").mkdir(parents=True)
                lakehouse = {"id": LAKEHOUSE, "displayName": "lakehouse", "properties": {"defaultSchema": "dbo"}}
                stack.enter_context(patch.object(ml, "verify_env"))
                stack.enter_context(patch.object(ml, "local_artifacts", return_value=(
                    {}, root / "unused.whl", "unused.whl", {"dataset_version": "existing"},
                )))
                stack.enter_context(patch.object(ml.notebooks, "_target_resources",
                                                return_value=({}, {}, lakehouse, WORKSPACE, LAKEHOUSE)))
                stack.enter_context(patch.object(ml.notebooks, "_storage_options", return_value=[]))
                stack.enter_context(patch.object(ml, "read_config", return_value=(
                    {}, {"state": "preserved", "sha256": "config-hash"},
                )))
                stack.enter_context(patch.object(ml, "app_source", return_value=(
                    {"id": WORKSPACE, "displayName": "workspace"},
                    {"id": "sql-id", "displayName": "sql"},
                )))
                shortcuts = stack.enter_context(patch.object(ml, "shortcuts", side_effect=[error, [{"name": "LogRecords"}]]))
                copy = stack.enter_context(patch.object(ml.files, "copy_file"))
                notebooks = stack.enter_context(patch.object(ml, "deploy_notebook_artifacts"))
                sleep = stack.enter_context(patch.object(ml.time, "sleep"))
                stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(redirect_stderr(io.StringIO()))
                result = ml.deploy(root, TARGETS, root / "run/evidence.json",
                                   checkpoint_path=root / "run/ml.json", stage="source", wait_for_mirror=60)
                self.assertEqual(result["state"], expected_state)
                self.assertEqual(shortcuts.call_count, expected_calls)
                self.assertEqual(sleep.call_count, expected_calls - 1)
                copy.assert_not_called()
                notebooks.assert_not_called()

    def test_verified_notebook_definitions_are_checked_but_not_republished(self):
        definition = {"cells": [{"cell_type": "code", "source": ["print('existing')"]}], "metadata": {}}
        item = {"id": "66666666-6666-4666-8666-666666666666", "displayName": "00_load_pilot",
                "readback_verified": True, "state": "reused"}
        checkpoint = CheckpointStore(None, TARGETS)
        client = Mock()
        client.get.return_value = SimpleNamespace(body={**item, "type": "Notebook"})

        def deploy(*args, **kwargs):
            kwargs["on_result"](item)
            return {"notebooks": [item], "execution_started": False}

        with patch.object(ml.notebooks, "_get_definition", return_value=(definition, {})), patch.object(
            ml.notebooks, "deploy_only", side_effect=deploy,
        ) as publish:
            for _ in range(2):
                result = ml.deploy_notebook_artifacts(
                    client, TARGETS, {"00_load_pilot": definition}, "runtime.whl", checkpoint, 1, lambda _: None,
                )
            self.assertEqual(publish.call_count, 1)
            self.assertEqual(result["notebooks"][0]["state"], "checkpoint-reused")
        changed = {"cells": [{"cell_type": "code", "source": ["operator edit"]}]}
        with patch.object(ml.notebooks, "_get_definition", return_value=(changed, {})), patch.object(
            ml.notebooks, "deploy_only",
        ) as publish:
            with self.assertRaisesRegex(ValueError, "changed remotely"):
                ml.deploy_notebook_artifacts(
                    client, TARGETS, {"00_load_pilot": definition}, "runtime.whl", checkpoint, 1, lambda _: None,
                )
            publish.assert_not_called()


class DashboardCheckpointTests(unittest.TestCase):
    def test_verified_dashboard_is_skipped_but_input_change_publishes_once(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / "app"
            app.mkdir()
            source = app / "App.tsx"
            source.write_text("version1")
            checkpoint_path = Path(directory) / "state/checkpoint.json"
            checkpoint = CheckpointStore(checkpoint_path, TARGETS)
            model = {"id": "model", "definition_sha256": "model-hash"}
            item = {"id": "dashboard", "hosting_url": "https://unit.webapp.fabricapps.net", "state": "published"}
            with patch.object(analytics, "publish_dashboard", return_value=item) as publish, patch.object(
                analytics, "verify_dashboard",
            ) as verify:
                analytics.checkpointed_dashboard(app, TARGETS, "dashboard", model, None, checkpoint)
                checkpoint = CheckpointStore(checkpoint_path, TARGETS)
                analytics.checkpointed_dashboard(app, TARGETS, "dashboard", model, item, checkpoint)
                self.assertEqual(publish.call_count, 1)
                self.assertEqual(verify.call_count, 2)
                source.write_text("version2")
                analytics.checkpointed_dashboard(app, TARGETS, "dashboard", model, item, checkpoint)
                self.assertEqual(publish.call_count, 2)

    def test_failed_health_check_resumes_without_another_publish(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory)
            checkpoint = CheckpointStore(None, TARGETS)
            item = {"id": "dashboard", "hosting_url": "https://unit.webapp.fabricapps.net"}
            model = {"id": "model", "definition_sha256": "hash"}
            with patch.object(analytics, "publish_dashboard", return_value=item) as publish, patch.object(
                analytics, "verify_dashboard", side_effect=[RuntimeError("health unavailable"), None],
            ):
                with self.assertRaisesRegex(RuntimeError, "health unavailable"):
                    analytics.checkpointed_dashboard(app, TARGETS, "dashboard", model, None, checkpoint)
                analytics.checkpointed_dashboard(app, TARGETS, "dashboard", model, item, checkpoint)
                self.assertEqual(publish.call_count, 1)

    def test_uncertain_publication_requires_explicit_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory)
            checkpoint = CheckpointStore(None, TARGETS)
            model = {"id": "model", "definition_sha256": "hash"}
            with patch.object(analytics, "publish_dashboard", side_effect=RuntimeError("lost response")) as publish:
                with self.assertRaisesRegex(RuntimeError, "lost response"):
                    analytics.checkpointed_dashboard(app, TARGETS, "dashboard", model, None, checkpoint)
                with self.assertRaisesRegex(RuntimeError, "--retry-publication"):
                    analytics.checkpointed_dashboard(app, TARGETS, "dashboard", model, None, checkpoint)
                self.assertEqual(publish.call_count, 1)


class PreloadCheckpointTests(unittest.TestCase):
    def test_completed_upload_is_read_verified_without_inserts_updates_or_commit(self):
        item = {"site_id": "SITE-01", "machine_id": "device", "file_name": "device-2026-01.log",
                "month": "2026-01", "sha256": "approved-hash", "lines": ["one", "two"]}
        upload_id = "55555555-5555-4555-8555-555555555555"
        cursor = Mock()
        cursor.fetchone.return_value = (upload_id, item["sha256"], item["site_id"], item["machine_id"],
                                       item["file_name"], item["month"], 2, "COMPLETE")
        cursor.fetchall.return_value = [(preload.stable_key(upload_id, str(index), line),)
                                       for index, line in enumerate(item["lines"], 1)]
        connection = Mock()
        result = preload.load_file(connection, cursor, item, dry_run=False)
        self.assertEqual(result["state"], "verified")
        self.assertEqual(result["missing_records"], 0)
        self.assertTrue(all(call.args[0].startswith("SELECT") for call in cursor.execute.call_args_list))
        connection.commit.assert_not_called()
        cursor.fetchall.return_value += [cursor.fetchall.return_value[0]]
        with self.assertRaisesRegex(RuntimeError, "duplicate record keys"):
            preload.load_file(connection, cursor, item, dry_run=False)


if __name__ == "__main__":
    unittest.main()
