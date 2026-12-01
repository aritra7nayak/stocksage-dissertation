"""Fine-tuned assistant model: package the data for Kaggle, import the trained model back.

Module D, step 6. Training runs on a free Kaggle GPU (research/assistant_finetune.ipynb),
because the local 4 GB GPU cannot hold a 16-bit LoRA run. This script is the local half:

    python -m research.assistant_model package [--kaggle-user NAME]
        Copies train, dev and tools.json (never the test split) from data/assistant/sft/
        to dist/kaggle/stocksage-assistant-sft/ with a manifest
        (sha256 of every file, snapshots, git commit) and Kaggle's dataset-metadata.json.
        Upload that folder as a private Kaggle dataset (web UI, or
        `kaggle datasets create -p dist/kaggle/stocksage-assistant-sft`).

    python -m research.assistant_model import PATH/TO/KAGGLE_OUTPUT
        PATH is the notebook's downloaded output folder (train_log.json, *.gguf, adapter/).
        1. checks that the run trained on the data currently in data/assistant/sft (sha256),
        2. hashes the GGUF and copies it to %USERPROFILE%/slm/models/,
        3. logs the run to MLflow (experiment stocksage-assistant: params, loss curve,
           dev metrics, train_log.json, LoRA adapter),
        4. registers it in models/registry.json as task assistant-<size> (stage candidate)
           and mirrors it to the MLflow Model Registry.
        Promotion to champion happens only after the E5 evaluation (step 8).

    python -m research.assistant_model list
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from research import DATA, ROOT
from research.registry import Registry, _mlflow_register, _now

SFT = DATA / "assistant" / "sft"
STATS = ROOT / "reports" / "assistant_data_stats.json"
PACKAGE = ROOT / "dist" / "kaggle" / "stocksage-assistant-sft"
SLM_MODELS = Path(os.environ.get("USERPROFILE", Path.home())) / "slm" / "models"
SLM_MODELS_LABEL = "%USERPROFILE%/slm/models"        # stored in the registry instead of a personal path
DATA_FILES = ("train.jsonl", "dev.jsonl", "tools.json")   # test.jsonl stays local until E5
DATASET_SLUG = "stocksage-assistant-sft"


def sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def _git_commit() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, check=True).stdout.strip()
    except Exception:
        return None


def data_manifest(sft: Path = SFT) -> dict:
    stats = json.loads(STATS.read_text(encoding="utf-8")) if STATS.exists() else {}
    return {"dataset": DATASET_SLUG, "data_version": stats.get("version"),
            "snapshots": stats.get("snapshots"), "examples": stats.get("examples"),
            "by_split": stats.get("by_split"), "git_commit": _git_commit(),
            "files": {name: sha256(sft / name) for name in DATA_FILES}}


# ── package ────────────────────────────────────────────────────────────────

def package(kaggle_user: str | None = None, out: Path = PACKAGE) -> Path:
    missing = [n for n in DATA_FILES if not (SFT / n).exists()]
    if missing:
        raise SystemExit(f"missing {missing} in {SFT}: run `dvc repro build_assistant_data` first")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for name in DATA_FILES:
        shutil.copy2(SFT / name, out / name)
    manifest = data_manifest()
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    user = kaggle_user or "YOUR_KAGGLE_USERNAME"
    (out / "dataset-metadata.json").write_text(json.dumps({
        "title": "StockSage assistant SFT data", "id": f"{user}/{DATASET_SLUG}",
        "licenses": [{"name": "CC0-1.0"}]}, indent=2), encoding="utf-8")
    print(f"packaged {manifest['examples']} examples ({manifest['by_split']}) "
          f"from snapshots {manifest['snapshots']} -> {out}")
    if not kaggle_user:
        print("note: set --kaggle-user (or edit dataset-metadata.json) before using the Kaggle CLI")
    return out


# ── import ─────────────────────────────────────────────────────────────────

def _check_data(log: dict) -> list[str]:
    """Differences between the data the run trained on and the local data/assistant/sft."""
    trained = (log.get("data") or {}).get("files") or {}
    local = {n: sha256(SFT / n) for n in DATA_FILES if (SFT / n).exists()}
    return [n for n in DATA_FILES if trained.get(n) != local.get(n)]


def _mlflow_log(log: dict, run_dir: Path, gguf_sha: str) -> str | None:
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        print("MLFLOW_TRACKING_URI not set: registry kept locally only")
        return None
    try:
        import mlflow
    except ImportError:
        print("mlflow not installed: registry kept locally only")
        return None
    mlflow.set_experiment("stocksage-assistant")
    hp = log.get("hyperparams", {})
    with mlflow.start_run(run_name=f"sft-{log['size'].lower()}-{log.get('run_tag', 'v1')}") as run:
        mlflow.set_tags({"stage": "train", "module": "D", "base_model": log.get("base_model"),
                         "method": log.get("method"), "gpu": log.get("gpu"),
                         "gguf_sha256": gguf_sha,
                         "data_snapshots": ",".join((log.get("data") or {}).get("snapshots") or [])})
        mlflow.log_params({**{f"hp.{k}": v for k, v in hp.items()},
                           **{f"lib.{k}": v for k, v in (log.get("versions") or {}).items()}})
        for row in log.get("log_history", []):
            step = row.get("step")
            for key in ("loss", "eval_loss", "grad_norm", "learning_rate"):
                if key in row and step is not None:
                    mlflow.log_metric(f"train.{key}", row[key], step=step)
        mlflow.log_metrics({k: v for k, v in (log.get("metrics") or {}).items()
                            if isinstance(v, (int, float))})
        mlflow.log_artifact(str(run_dir / "train_log.json"))
        for extra in ("dev_samples.jsonl",):
            if (run_dir / extra).exists():
                mlflow.log_artifact(str(run_dir / extra))
        if (run_dir / "adapter").is_dir():
            mlflow.log_artifacts(str(run_dir / "adapter"), artifact_path="adapter")
        return run.info.run_id


def import_run(run_dir: Path, force: bool = False, reg: Registry | None = None,
               models_dir: Path = SLM_MODELS) -> dict:
    run_dir = Path(run_dir)
    log_path = run_dir / "train_log.json"
    if not log_path.exists():
        raise SystemExit(f"{log_path} not found: point at the notebook's downloaded output folder")
    log = json.loads(log_path.read_text(encoding="utf-8"))
    ggufs = sorted(run_dir.glob("*.gguf"))
    if len(ggufs) != 1:
        raise SystemExit(f"expected exactly one .gguf in {run_dir}, found {[g.name for g in ggufs]}")
    gguf = ggufs[0]

    changed = _check_data(log)
    if changed and not force:
        raise SystemExit(f"the run trained on different data ({changed} differ from data/assistant/sft). "
                         "Check out the matching data version (dvc checkout) or pass --force.")

    gguf_sha = sha256(gguf)
    if log.get("gguf_sha256") and log["gguf_sha256"] != gguf_sha:
        raise SystemExit("GGUF sha256 differs from the one written on Kaggle: the download is damaged")

    task = f"assistant-{log['size'].lower()}"
    reg = reg or Registry()
    t = reg.task(task)
    for v in t["versions"]:
        if v["weights_sha256"] == gguf_sha:
            raise SystemExit(f"this GGUF is already registered as {task} version {v['version']}")
    version = 1 + max((v["version"] for v in t["versions"]), default=0)

    models_dir.mkdir(parents=True, exist_ok=True)
    target_name = f"StockSage-{log['size']}-v{version}-Q4_K_M.gguf"
    shutil.copy2(gguf, models_dir / target_name)
    print(f"copied {gguf.name} -> {models_dir / target_name}")

    run_id = _mlflow_log(log, run_dir, gguf_sha)
    m = log.get("metrics") or {}
    entry = {"version": version, "task": task, "path": f"{SLM_MODELS_LABEL}/{target_name}",
             "base_model": log.get("base_model"), "method": log.get("method"),
             "weights_sha256": gguf_sha, "data_sha256": (log.get("data") or {}).get("files"),
             "data_snapshots": (log.get("data") or {}).get("snapshots"),
             "dev_loss": m.get("dev_loss"), "dev_tool_call_accuracy": m.get("dev_tool_call_accuracy"),
             "mlflow_run_id": run_id, "mlflow_version": None, "registered_at": _now(),
             "stage": "candidate", "gates": []}
    t["versions"].append(entry)
    reg._log(task, "register", version)
    entry["mlflow_version"] = _mlflow_register(entry)
    reg.save()
    print(f"registered {task} v{version} (candidate); dev loss {m.get('dev_loss')}, "
          f"dev tool-call accuracy {m.get('dev_tool_call_accuracy')}")
    print(f"serve it with: deploy\\slm\\start-slm.bat {target_name}")
    return entry


def _list() -> None:
    reg = Registry()
    for task, t in reg.data["tasks"].items():
        if not task.startswith("assistant"):
            continue
        for v in t["versions"]:
            print(f"{task} v{v['version']} [{v['stage']}] {v['path']}  dev_loss={v.get('dev_loss')} "
                  f"tool_acc={v.get('dev_tool_call_accuracy')}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("package")
    p.add_argument("--kaggle-user")
    i = sub.add_parser("import")
    i.add_argument("run_dir", type=Path)
    i.add_argument("--force", action="store_true", help="import even if the training data differs")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    if a.cmd == "package":
        package(a.kaggle_user)
    elif a.cmd == "import":
        import_run(a.run_dir, a.force)
    else:
        _list()


if __name__ == "__main__":
    main()
