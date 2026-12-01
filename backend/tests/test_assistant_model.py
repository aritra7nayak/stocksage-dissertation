"""Fine-tuned assistant model import: tied to the training data, hash-checked, registered once."""
import json

import pytest

from research import assistant_model as am
from research.registry import Registry


def _fake_run(tmp_path, data_files, gguf_bytes=b"GGUF-fake-weights"):
    run = tmp_path / "kaggle_out"
    run.mkdir()
    (run / "StockSage-4B-v1-Q4_K_M.gguf").write_bytes(gguf_bytes)
    log = {"task": "assistant-4b", "size": "4B", "base_model": "unsloth/Qwen3.5-4B",
           "method": "lora-16bit", "hyperparams": {"lora_r": 16}, "data": {"files": data_files},
           "gguf_sha256": am.sha256(run / "StockSage-4B-v1-Q4_K_M.gguf"),
           "metrics": {"dev_loss": 0.21, "dev_tool_call_accuracy": 0.93}, "log_history": []}
    (run / "train_log.json").write_text(json.dumps(log), encoding="utf-8")
    return run


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    sft = tmp_path / "sft"
    sft.mkdir()
    for name in am.DATA_FILES:
        (sft / name).write_text(f"{name} contents", encoding="utf-8")
    monkeypatch.setattr(am, "SFT", sft)
    reg = Registry(tmp_path / "registry.json", tmp_path / "serving.json")
    files = {n: am.sha256(sft / n) for n in am.DATA_FILES}
    return tmp_path, reg, files


def test_import_registers_candidate_and_copies_gguf(env):
    tmp, reg, files = env
    entry = am.import_run(_fake_run(tmp, files), reg=reg, models_dir=tmp / "slm")
    assert entry["task"] == "assistant-4b" and entry["version"] == 1 and entry["stage"] == "candidate"
    assert (tmp / "slm" / "StockSage-4B-v1-Q4_K_M.gguf").exists()
    assert entry["path"].startswith("%USERPROFILE%")            # no personal path in the registry
    saved = json.loads((tmp / "registry.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["assistant-4b"]["versions"][0]["dev_tool_call_accuracy"] == 0.93


def test_import_refuses_run_trained_on_other_data(env):
    tmp, reg, files = env
    with pytest.raises(SystemExit, match="different data"):
        am.import_run(_fake_run(tmp, files | {"train.jsonl": "0" * 64}), reg=reg, models_dir=tmp / "slm")


def test_import_detects_damaged_download_and_duplicates(env):
    tmp, reg, files = env
    run = _fake_run(tmp, files)
    am.import_run(run, reg=reg, models_dir=tmp / "slm")
    with pytest.raises(SystemExit, match="already registered"):
        am.import_run(run, reg=reg, models_dir=tmp / "slm")
    (run / "StockSage-4B-v1-Q4_K_M.gguf").write_bytes(b"truncated")
    with pytest.raises(SystemExit, match="damaged"):
        am.import_run(run, reg=reg, models_dir=tmp / "slm")
