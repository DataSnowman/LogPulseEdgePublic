"""Fabric MLflow packaging for the canonical maintenance pipeline."""

from __future__ import annotations

import json
import platform
import tempfile
from pathlib import Path
from typing import Any

from .model import _features, fit_and_evaluate


def train_and_register(
    splits: dict[str, list[dict[str, Any]]], manifest: dict[str, Any],
    experiment_name: str, model_name: str, dataset_metadata: dict[str, Any],
) -> dict[str, Any]:
    """Train, log an explicit probability signature/contract, then register a candidate."""
    import mlflow
    import mlflow.sklearn
    import numpy as np
    import sklearn
    from mlflow.models import infer_signature

    mlflow.autolog(disable=True)
    mlflow.set_experiment(experiment_name)
    with mlflow.start_run(tags={"synthetic_data": "true", "approval": "candidate"}) as run:
        pipeline, contract, metrics = fit_and_evaluate(splits, manifest)
        mlflow.log_params({
            "seed": manifest["seed"], "threshold": contract["threshold"],
            "dataset_version": dataset_metadata["dataset_version"],
            "source_commit": dataset_metadata["source_commit"],
            "source_dirty": dataset_metadata["source_dirty"],
            "python_version": platform.python_version(), "sklearn_version": sklearn.__version__,
            "mlflow_version": mlflow.__version__,
            **{name: value for name, value in pipeline.named_steps["classifier"].get_params().items()
               if value is None or isinstance(value, (str, int, float, bool))},
        })
        for split_name in ("validation", "test_future_known_assets", "test_unseen_assets"):
            for name, value in metrics[split_name].items():
                if value is not None and isinstance(value, (int, float)):
                    mlflow.log_metric(f"{split_name}_{name}", float(value))
        example = np.asarray(_features(splits["train"][:5], contract["model_input_columns"]), dtype=float)
        contract.update({
            "model_feature_columns": contract["model_input_columns"],
            "synthetic_data": True, "sklearn_version": sklearn.__version__,
            "class_order": list(map(int, pipeline.classes_)), "run_id": run.info.run_id,
        })
        with tempfile.TemporaryDirectory(prefix="xray-model-contract-") as temporary:
            for name, value in (
                ("serving_contract.json", contract), ("metrics.json", metrics),
                ("dataset_manifest.json", dataset_metadata),
            ):
                path = Path(temporary) / name
                path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
                mlflow.log_artifact(str(path), artifact_path="contracts")
        mlflow.sklearn.log_model(
            pipeline, artifact_path="model", input_example=example,
            signature=infer_signature(example, pipeline.predict_proba(example)),
            pyfunc_predict_fn="predict_proba",
            serialization_format=mlflow.sklearn.SERIALIZATION_FORMAT_CLOUDPICKLE,
        )
        run_id = run.info.run_id
    registered = mlflow.register_model(f"runs:/{run_id}/model", model_name)
    return {"model_name": registered.name, "model_version": str(registered.version),
            "run_id": run_id, "model_uri": f"models:/{registered.name}/{registered.version}",
            "approval": "candidate", "contract": contract, "metrics": metrics}


def load_registered(model_name: str, model_version: str) -> tuple[Any, dict[str, Any]]:
    """Load an exact version and fail on incompatible feature/probability metadata."""
    import mlflow.sklearn
    import sklearn
    from mlflow import MlflowClient
    from .features import FEATURE_COLUMNS, IDENTIFIER_COLUMNS

    if not model_name or not model_version.isdigit() or int(model_version) < 1:
        raise ValueError("An explicit registered model name and positive numeric version are required")
    client = MlflowClient()
    version = client.get_model_version(model_name, model_version)
    with tempfile.TemporaryDirectory(prefix="xray-load-contract-") as temporary:
        path = client.download_artifacts(version.run_id, "contracts/serving_contract.json", temporary)
        contract = json.loads(Path(path).read_text(encoding="utf-8"))
    if contract["sklearn_version"] != sklearn.__version__:
        raise RuntimeError("The scoring scikit-learn version differs from the model environment")
    if contract["run_id"] != version.run_id or contract["class_order"] != [0, 1]:
        raise ValueError("Registered model probability/run contract does not match")
    if (contract["model_feature_columns"] != contract["model_input_columns"]
        or set(contract["model_input_columns"]) != set(FEATURE_COLUMNS)
        or len(contract["model_input_columns"]) != len(FEATURE_COLUMNS)
        or contract["identifier_columns"] != IDENTIFIER_COLUMNS
        or not 0 <= contract["threshold"] <= 1):
        raise ValueError("Registered serving feature/threshold contract is incompatible")
    pipeline = mlflow.sklearn.load_model(f"models:/{model_name}/{model_version}")
    if list(map(int, pipeline.classes_)) != contract["class_order"]:
        raise ValueError("Classifier class order differs from serving contract")
    return pipeline, contract
