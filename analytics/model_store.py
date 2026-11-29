import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import joblib
from pymongo import DESCENDING
from core.db import datasets_log_col, predictions_col, student_records_col

TRAINED_MODELS_DIR = Path(__file__).resolve().parent / "trained_models"
MODEL_BUNDLE_FILENAME = "edupredict_ml_bundle.joblib"
MODEL_META_FILENAME = "model_metadata.json"
DISPLAY_BUNDLE_PATH = "analytics/trained_models/edupredict_ml_bundle.joblib"
DISPLAY_DATASET_PATH = "static/samples/university_training_dataset_500.csv"

ML_ALGORITHM_SPECS = {
    "gpa_regressor": "Ridge Linear Regression (sklearn Ridge, alpha=1.0)",
    "dropout_classifier": "Random Forest Classifier (50 trees, max_depth=4)",
    "anomaly_detector": "Isolation Forest (12% contamination)",
}


def _writable_model_dir():
    for candidate in (TRAINED_MODELS_DIR, Path(tempfile.gettempdir()) / "edupredict_trained_models"):
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_check"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return candidate
        except Exception:
            continue
    return None


def save_trained_bundle(bundle, metadata):
    target_dir = _writable_model_dir()
    if target_dir is None:
        return None
    bundle_path = target_dir / MODEL_BUNDLE_FILENAME
    meta_path = target_dir / MODEL_META_FILENAME
    rel_path = DISPLAY_BUNDLE_PATH if target_dir == TRAINED_MODELS_DIR else str(bundle_path)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    full_meta = {
        **metadata,
        "algorithms": dict(ML_ALGORITHM_SPECS),
        "artifact_path": rel_path,
        "dataset_csv_path": DISPLAY_DATASET_PATH,
        "db_collections": ["student_records", "predictions", "datasets_log", "fee_records"],
        "trained_at_str": now_iso,
    }
    try:
        joblib.dump({**bundle, "metadata": full_meta}, bundle_path, compress=3)
        full_meta["artifact_size_kb"] = round(bundle_path.stat().st_size / 1024.0, 1)
        meta_path.write_text(json.dumps(full_meta, indent=2), encoding="utf-8")
        return full_meta
    except Exception:
        return None


def _read_saved_metadata():
    for d in (TRAINED_MODELS_DIR, Path(tempfile.gettempdir()) / "edupredict_trained_models"):
        meta_file = d / MODEL_META_FILENAME
        bundle_file = d / MODEL_BUNDLE_FILENAME
        if meta_file.exists():
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                if bundle_file.exists():
                    data["artifact_exists"] = True
                    data["artifact_size_kb"] = round(bundle_file.stat().st_size / 1024.0, 1)
                    data["artifact_path"] = DISPLAY_BUNDLE_PATH if d == TRAINED_MODELS_DIR else str(bundle_file)
                return data
            except Exception:
                pass
    return {}


def get_ml_architecture_summary():
    meta = _read_saved_metadata()
    latest_doc = None
    try:
        latest_doc = next(iter(datasets_log_col().find({"status": "COMPLETED"}, {"_id": 0}).sort("uploaded_at", DESCENDING).limit(1)), None)
    except Exception:
        latest_doc = None
    try:
        train_rows = int(student_records_col().count_documents({"is_training_dataset": True}))
        live_rows = int(student_records_col().count_documents({"is_training_dataset": {"$ne": True}}))
        pred_rows = int(predictions_col().count_documents({"is_training_dataset": {"$ne": True}}))
    except Exception:
        train_rows, live_rows, pred_rows = 0, 0, 0
    ev = meta.get("evaluation") or {}
    drop_m = ((ev.get("models") or {}).get("dropout_classifier") or {}).get("metrics") or {}
    gpa_m = ((ev.get("models") or {}).get("gpa_regressor") or {}).get("metrics") or {}
    bundle_file = TRAINED_MODELS_DIR / MODEL_BUNDLE_FILENAME
    artifact_exists = bool(meta.get("artifact_exists") or bundle_file.exists())
    artifact_kb = meta.get("artifact_size_kb") or (round(bundle_file.stat().st_size / 1024.0, 1) if bundle_file.exists() else 0)
    return {
        "model_version": str(meta.get("model_version") or (latest_doc or {}).get("model_version") or "sklearn-rf-ridge-if-v1.1"),
        "gpa_model": ML_ALGORITHM_SPECS["gpa_regressor"],
        "risk_model": ML_ALGORITHM_SPECS["dropout_classifier"],
        "anomaly_model": ML_ALGORITHM_SPECS["anomaly_detector"],
        "artifact_path": str(meta.get("artifact_path") or DISPLAY_BUNDLE_PATH),
        "artifact_exists": artifact_exists,
        "artifact_size_kb": artifact_kb,
        "dataset_csv_path": DISPLAY_DATASET_PATH,
        "db_collections": "student_records, predictions, datasets_log, fee_records",
        "training_rows": train_rows,
        "live_rows": live_rows,
        "predictions_count": pred_rows,
        "trained_at_str": str(meta.get("trained_at_str") or ""),
        "dropout_mode": str((meta.get("training_modes") or {}).get("dropout_classifier") or "active"),
        "gpa_mode": str((meta.get("training_modes") or {}).get("gpa_regressor") or "active"),
        "accuracy_pct": round(float(drop_m["accuracy"]) * 100.0, 1) if drop_m.get("accuracy") is not None else None,
        "gpa_r2": round(float(gpa_m["r2"]), 3) if gpa_m.get("r2") is not None else None,
    }
