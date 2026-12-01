"""Leakage-aware scikit-learn training and inference scoring."""

from __future__ import annotations

from typing import Any


def _features(rows: list[dict[str, str]], columns: list[str]) -> list[list[float | None]]:
    matrix: list[list[float | None]] = []
    for row in rows:
        values: list[float | None] = []
        for column in columns:
            raw = row.get(column, "")
            values.append(None if raw in ("", None) else float(raw))
        matrix.append(values)
    return matrix


def _metrics(rows: list[dict[str, str]], predictions: list[int], probabilities: list[float]) -> dict[str, Any]:
    from sklearn.metrics import (
        average_precision_score,
        confusion_matrix,
        f1_score,
        precision_score,
        recall_score,
        roc_auc_score,
    )

    actual = [int(row["failure_within_14d"]) for row in rows]
    matrix = confusion_matrix(actual, predictions, labels=[0, 1]).tolist()
    machine_months = {
        (row["machine_id"], row["prediction_timestamp"][:7]) for row in rows
    }
    false_positives = sum(target == 0 and predicted == 1 for target, predicted in zip(actual, predictions))
    result: dict[str, Any] = {
        "rows": len(rows),
        "average_precision": (
            float(average_precision_score(actual, probabilities)) if actual and sum(actual) else None
        ),
        "precision": float(precision_score(actual, predictions, zero_division=0)),
        "recall": float(recall_score(actual, predictions, zero_division=0)),
        "f1": float(f1_score(actual, predictions, zero_division=0)),
        "confusion_matrix_labels_0_1": matrix,
        "false_alerts_per_machine_month": (
            false_positives / len(machine_months) if machine_months else None
        ),
    }
    result["roc_auc"] = (
        float(roc_auc_score(actual, probabilities)) if len(set(actual)) > 1 else None
    )
    return result


def fit_and_evaluate(
    splits: dict[str, list[dict[str, Any]]], manifest: dict[str, Any],
) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """Fit on training only, select on validation, and report held-out metrics."""
    try:
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.impute import SimpleImputer
        from sklearn.metrics import f1_score
        from sklearn.pipeline import Pipeline
    except ImportError as exc:
        raise RuntimeError("Model training requires the project dependencies; install with pip install -e .") from exc

    columns = manifest["model_feature_columns"]
    from .features import FEATURE_COLUMNS
    forbidden = {
        "machine_id", "site_id", "prediction_timestamp", "failure_within_7d",
        "failure_within_14d", "failure_within_30d", "days_to_failure",
        "failure_component", "unplanned_downtime_within_14d", "right_censored",
    }
    if set(columns) != set(FEATURE_COLUMNS) or len(columns) != len(set(columns)) or forbidden.intersection(columns):
        raise ValueError("Model feature contract must be unique and label/identifier-free")
    for rows in splits.values():
        if any(not set(columns).issubset(row) for row in rows):
            raise ValueError("A model input row is missing required feature columns")
    train_rows = [
        row for row in splits["train"]
        if row.get("failure_within_14d") not in {"", None}
    ]
    validation_rows = [
        row for row in splits["validation"]
        if row.get("failure_within_14d") not in {"", None}
    ]
    y_train = [int(row["failure_within_14d"]) for row in train_rows]
    if len(set(y_train)) < 2:
        raise ValueError(
            "The pilot training split must contain both failure and non-failure labels; "
            "stop and review the approved existing dataset."
        )

    pipeline = Pipeline([
        ("imputer", SimpleImputer(strategy="median", keep_empty_features=True)),
        ("classifier", RandomForestClassifier(
            n_estimators=120,
            min_samples_leaf=2,
            class_weight="balanced_subsample",
            random_state=int(manifest["seed"]),
            n_jobs=-1,
        )),
    ])
    pipeline.fit(_features(train_rows, columns), y_train)
    if not validation_rows:
        raise ValueError("validation.csv contains no labeled rows for threshold selection")
    validation_probabilities = pipeline.predict_proba(_features(validation_rows, columns))[:, 1]
    validation_targets = [int(row["failure_within_14d"]) for row in validation_rows]
    candidate_thresholds = sorted({0.05, 0.1, 0.2, 0.3, 0.5, 0.7, *map(float, validation_probabilities)})
    threshold = max(
        candidate_thresholds,
        key=lambda value: (
            f1_score(validation_targets, [int(score >= value) for score in validation_probabilities],
                     zero_division=0),
            value,
        ),
    )

    metrics: dict[str, Any] = {
        "threshold_selected_on_validation": threshold,
        "validation": _metrics(
            validation_rows,
            [int(score >= threshold) for score in validation_probabilities],
            list(map(float, validation_probabilities)),
        ),
    }
    for name in ("test_future_known_assets", "test_unseen_assets"):
        rows = [
            row for row in splits[name]
            if row.get("failure_within_14d") not in {"", None}
        ]
        if not rows:
            metrics[name] = {"rows": 0, "note": "No fully observed labeled snapshots in this split."}
            continue
        probabilities = list(map(float, pipeline.predict_proba(_features(rows, columns))[:, 1]))
        predictions = [int(score >= threshold) for score in probabilities]
        metrics[name] = _metrics(rows, predictions, probabilities)

    contract = {
        "model_input_columns": columns,
        "identifier_columns": manifest["identifier_columns"],
        "prediction_target": "failure_within_14d",
        "threshold": threshold,
        "output_columns": [
            "machine_id", "site_id", "prediction_timestamp",
            "preventive_maintenance_probability_14d", "preventive_maintenance_recommended",
        ],
        "safety_note": "Recommendations are service decision support, not autonomous safety actions.",
        "sealed_outcomes_accessed": False,
    }
    return pipeline, contract, metrics


def score_rows(pipeline: Any, rows: list[dict[str, Any]], contract: dict[str, Any]) -> list[dict[str, Any]]:
    """Score strictly label-free rows using the saved ordered input contract."""
    columns = contract["model_input_columns"]
    allowed = set(columns) | set(contract["identifier_columns"])
    if any(set(row) != allowed for row in rows):
        raise ValueError("Scoring rows must contain exactly identifiers and model features, without labels/outcomes")
    if not rows:
        return []
    classes = list(pipeline.classes_)
    if 1 not in classes:
        raise ValueError("Registered classifier has no positive failure class")
    probabilities = pipeline.predict_proba(_features(rows, columns))[:, classes.index(1)]
    return [{
        **{key: row[key] for key in contract["identifier_columns"]},
        "preventive_maintenance_probability_14d": round(float(probability), 6),
        "preventive_maintenance_recommended": int(probability >= contract["threshold"]),
    } for row, probability in zip(rows, probabilities)]


