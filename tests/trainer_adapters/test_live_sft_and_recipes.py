"""Unit tests for live TRL SFTTrainer wiring, recipe live dispatch, G5 live guard, and GPU Proof Runner."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from fi.alk.harness.eval_card import EVAL_CARD_SCHEMA_VERSION
from fi.alk.trainer import TrainerError
from fi.alk.trainer_adapters import (
    AssistantOnlySFTCollator,
    build_quantization_config,
    build_sft_trainer,
    find_latest_checkpoint,
    run_sft_training,
    sft_dataset,
)
from fi.alk.trainer_adapters.media_rows import verify_media_affects_logprobs

REPO_ROOT = Path(__file__).resolve().parents[2]
RECIPES_DIR = REPO_ROOT / "examples" / "recipes"
PROOF_SCRIPT = REPO_ROOT / "scripts" / "run_gpu_proof.py"


def _load_script_module(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeTokenizer:
    pad_token = "<pad>"
    eos_token = "</s>"
    pad_token_id = 0
    eos_token_id = 1
    unk_token_id = 2

    def __init__(self) -> None:
        self.saved_to: str | None = None

    def encode(self, text: str, *, add_special_tokens: bool = False) -> list[int]:
        _ = add_special_tokens
        return [b + 3 for b in text.encode("utf-8")]

    def save_pretrained(self, out_dir: str) -> None:
        self.saved_to = out_dir


def _install_fake_training_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Install lightweight fake torch/transformers/peft/trl modules in sys.modules."""
    records: dict[str, Any] = {
        "bnb_configs": [],
        "lora_configs": [],
        "sft_configs": [],
        "sft_trainers": [],
        "grpo_configs": [],
        "grpo_trainers": [],
        "loaded_models": [],
        "prepared_kbit": [],
        "train_calls": [],
        "saved_models": [],
    }

    fake_torch = types.ModuleType("torch")
    fake_torch.bfloat16 = "bf16_dtype"  # type: ignore[attr-defined]
    fake_torch.float16 = "fp16_dtype"  # type: ignore[attr-defined]
    fake_torch.float32 = "fp32_dtype"  # type: ignore[attr-defined]
    fake_torch.long = "long_dtype"  # type: ignore[attr-defined]

    class _FakeTensor:
        def __init__(self, data: Any, dtype: Any = None, device: Any = "cpu") -> None:
            self._arr = np.asarray(data)
            self.dtype = dtype or str(self._arr.dtype)
            self.device = device
            self.shape = self._arr.shape

        def detach(self) -> _FakeTensor:
            return self

        def cpu(self) -> _FakeTensor:
            return self

        def numpy(self) -> np.ndarray:
            return self._arr

        def to(self, *, dtype: Any = None, device: Any = None) -> _FakeTensor:
            return _FakeTensor(self._arr, dtype=dtype or self.dtype, device=device or self.device)

        def float(self) -> _FakeTensor:
            return _FakeTensor(self._arr.astype(np.float32), dtype="float32", device=self.device)

        def unsqueeze(self, axis: int) -> _FakeTensor:
            return _FakeTensor(np.expand_dims(self._arr, axis=axis), dtype=self.dtype, device=self.device)

        def squeeze(self, axis: int) -> _FakeTensor:
            return _FakeTensor(np.squeeze(self._arr, axis=axis), dtype=self.dtype, device=self.device)

        def gather(self, dim: int, index: _FakeTensor) -> _FakeTensor:
            gathered = np.take_along_axis(self._arr, index._arr, axis=dim)
            return _FakeTensor(gathered, dtype=self.dtype, device=self.device)

        def mean(self) -> _FakeTensor:
            return _FakeTensor(np.array(float(np.mean(self._arr))), dtype="float32", device=self.device)

        def item(self) -> float:
            return float(self._arr.reshape(-1)[0])

        def __getitem__(self, item: Any) -> _FakeTensor:
            return _FakeTensor(self._arr[item], dtype=self.dtype, device=self.device)

    class _NoGrad:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *args: Any) -> None:
            return None

    fake_torch.Tensor = _FakeTensor  # type: ignore[attr-defined]
    fake_torch.tensor = lambda data, dtype=None, device="cpu": _FakeTensor(data, dtype=dtype, device=device)  # type: ignore[attr-defined]
    fake_torch.from_numpy = lambda arr: _FakeTensor(arr)  # type: ignore[attr-defined]
    fake_torch.ones_like = lambda t: _FakeTensor(np.ones_like(t._arr), dtype=t.dtype, device=t.device)  # type: ignore[attr-defined]
    fake_torch.cat = lambda vals, dim=0: _FakeTensor(np.concatenate([v._arr for v in vals], axis=dim))  # type: ignore[attr-defined]
    fake_torch.no_grad = lambda: _NoGrad()  # type: ignore[attr-defined]

    def _log_softmax(t: _FakeTensor, dim: int = -1) -> _FakeTensor:
        x = t._arr.astype(np.float64)
        m = np.max(x, axis=dim, keepdims=True)
        lse = m + np.log(np.sum(np.exp(x - m), axis=dim, keepdims=True))
        return _FakeTensor((x - lse).astype(np.float32), dtype="float32", device=t.device)

    fake_torch.log_softmax = _log_softmax  # type: ignore[attr-defined]

    fake_transformers = types.ModuleType("transformers")

    class _BitsAndBytesConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = dict(kwargs)
            records["bnb_configs"].append(self)

    class _FakeModel:
        def __init__(self, model_id: str, **kwargs: Any) -> None:
            self.name_or_path = model_id
            self.load_kwargs = dict(kwargs)

    class _AutoModelForCausalLM:
        @classmethod
        def from_pretrained(cls, model_id: str, **kwargs: Any) -> _FakeModel:
            m = _FakeModel(model_id, **kwargs)
            records["loaded_models"].append(m)
            return m

    class _AutoTokenizer:
        @classmethod
        def from_pretrained(cls, model_id: str, **kwargs: Any) -> _FakeTokenizer:
            _ = model_id, kwargs
            return _FakeTokenizer()

    fake_transformers.BitsAndBytesConfig = _BitsAndBytesConfig  # type: ignore[attr-defined]
    fake_transformers.AutoModelForCausalLM = _AutoModelForCausalLM  # type: ignore[attr-defined]
    fake_transformers.AutoTokenizer = _AutoTokenizer  # type: ignore[attr-defined]

    fake_peft = types.ModuleType("peft")

    class _LoraConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = dict(kwargs)
            records["lora_configs"].append(self)

        def to_dict(self) -> dict[str, Any]:
            return dict(self.kwargs)

    def _prepare_kbit(model: Any, *, use_gradient_checkpointing: bool = True) -> Any:
        records["prepared_kbit"].append((model, use_gradient_checkpointing))
        return model

    fake_peft.LoraConfig = _LoraConfig  # type: ignore[attr-defined]
    fake_peft.prepare_model_for_kbit_training = _prepare_kbit  # type: ignore[attr-defined]

    fake_trl = types.ModuleType("trl")

    class _SFTConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = dict(kwargs)
            for k, v in kwargs.items():
                setattr(self, k, v)
            records["sft_configs"].append(self)

        def to_dict(self) -> dict[str, Any]:
            return dict(self.kwargs)

    class _GRPOConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = dict(kwargs)
            for k, v in kwargs.items():
                setattr(self, k, v)
            records["grpo_configs"].append(self)

    class _TrainResult:
        def __init__(self, global_step: int = 4, training_loss: float = 0.42) -> None:
            self.global_step = global_step
            self.training_loss = training_loss

    class _State:
        def __init__(self, log_history: list[dict[str, Any]], global_step: int) -> None:
            self.log_history = log_history
            self.global_step = global_step

    class _SFTTrainer:
        def __init__(
            self,
            *,
            model: Any,
            args: Any,
            train_dataset: Any,
            data_collator: Any = None,
            peft_config: Any = None,
            processing_class: Any = None,
            eval_dataset: Any = None,
            callbacks: Any = None,
        ) -> None:
            self.model = model
            self.args = args
            self.train_dataset = train_dataset
            self.data_collator = data_collator
            self.peft_config = peft_config
            self.processing_class = processing_class
            self.eval_dataset = eval_dataset
            self.callbacks = callbacks
            self.state = _State(
                log_history=[
                    {"step": 1, "loss": 1.25, "learning_rate": 2e-4, "grad_norm": 0.5},
                    {"step": 2, "loss": 0.82, "learning_rate": 1.5e-4, "grad_norm": 0.3},
                ],
                global_step=2,
            )
            records["sft_trainers"].append(self)

        def train(self, *, resume_from_checkpoint: str | None = None) -> _TrainResult:
            records["train_calls"].append(("sft", resume_from_checkpoint))
            return _TrainResult(global_step=2, training_loss=0.82)

        def save_model(self, output_dir: str) -> None:
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "adapter_config.json").write_text('{"peft_type": "LORA"}\n', encoding="utf-8")
            (out / "adapter_model.safetensors").write_bytes(b"FAKE_LORA")
            records["saved_models"].append(output_dir)

    class _GRPOTrainer:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = dict(kwargs)
            self.state = _State(
                log_history=[
                    {"step": 1, "loss": 0.15, "rewards/mean": 0.65, "kl": 0.01},
                    {"step": 2, "loss": 0.09, "rewards/mean": 0.81, "kl": 0.02},
                ],
                global_step=2,
            )
            records["grpo_trainers"].append(self)

        def train(self, *, resume_from_checkpoint: str | None = None) -> _TrainResult:
            records["train_calls"].append(("grpo", resume_from_checkpoint))
            return _TrainResult(global_step=2, training_loss=0.09)

        def save_model(self, output_dir: str) -> None:
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "adapter_config.json").write_text('{"peft_type": "LORA"}\n', encoding="utf-8")
            records["saved_models"].append(output_dir)

    fake_trl.SFTConfig = _SFTConfig  # type: ignore[attr-defined]
    fake_trl.SFTTrainer = _SFTTrainer  # type: ignore[attr-defined]
    fake_trl.GRPOConfig = _GRPOConfig  # type: ignore[attr-defined]
    fake_trl.GRPOTrainer = _GRPOTrainer  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.setitem(sys.modules, "peft", fake_peft)
    monkeypatch.setitem(sys.modules, "trl", fake_trl)
    return records


# --- 1. Real SFTTrainer + QLoRA + Spot Auto-Resume Tests -----------------------------


def test_build_sft_trainer_constructs_trl_sfttrainer_with_collator_and_qlora(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _install_fake_training_stack(monkeypatch)

    ds = sft_dataset(
        "retro_env@v1",
        split="train",
        rows=[
            {
                "task": "t1",
                "messages": [
                    {"role": "user", "content": "route aspirin"},
                    {"role": "assistant", "content": '{"routes": []}'},
                ],
                "reward": 0.9,
            }
        ],
        as_hf_dataset=False,
    )

    trainer = build_sft_trainer(
        model="Qwen/Qwen2.5-3B-Instruct",
        train_dataset=ds,
        output_dir=str(tmp_path / "sft_out"),
        quantize_4bit=True,
        max_steps=10,
        save_steps=25,
    )

    assert len(rec["sft_trainers"]) == 1
    assert isinstance(trainer.data_collator, AssistantOnlySFTCollator)
    assert trainer.peft_config is not None
    assert trainer.peft_config.kwargs["r"] == 16
    assert trainer.peft_config.kwargs["lora_alpha"] == 32
    assert len(rec["bnb_configs"]) == 1
    assert rec["bnb_configs"][0].kwargs["load_in_4bit"] is True
    assert rec["bnb_configs"][0].kwargs["bnb_4bit_quant_type"] == "nf4"
    assert rec["bnb_configs"][0].kwargs["bnb_4bit_use_double_quant"] is True
    assert len(rec["prepared_kbit"]) == 1
    assert trainer.args.kwargs["optim"] == "paged_adamw_8bit"
    assert trainer.args.kwargs["gradient_checkpointing"] is True
    assert trainer.args.kwargs["save_steps"] == 25


def test_run_sft_training_auto_resumes_latest_checkpoint_and_writes_curve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _install_fake_training_stack(monkeypatch)
    out_dir = tmp_path / "spot_sft"
    (out_dir / "checkpoint-25").mkdir(parents=True)
    (out_dir / "checkpoint-75").mkdir(parents=True)
    (out_dir / "checkpoint-50").mkdir(parents=True)

    assert find_latest_checkpoint(out_dir) == str(out_dir / "checkpoint-75")

    ds = sft_dataset(
        "retro_env@v1",
        split="train",
        rows=[
            {
                "task": "t1",
                "messages": [
                    {"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a"},
                ],
                "reward": 1.0,
            }
        ],
        as_hf_dataset=False,
    )

    result = run_sft_training(
        model="Qwen/Qwen2.5-3B-Instruct",
        train_dataset=ds,
        output_dir=out_dir,
        quantize_4bit=True,
        resume_from_checkpoint=True,
        max_steps=100,
    )

    assert result["resumed_from"] == str(out_dir / "checkpoint-75")
    assert rec["train_calls"] == [("sft", str(out_dir / "checkpoint-75"))]
    assert (out_dir / "adapter_config.json").is_file()
    assert (out_dir / "adapter_model.safetensors").is_file()

    curve_path = Path(result["curve_path"])
    assert curve_path.is_file()
    curve_data = json.loads(curve_path.read_text(encoding="utf-8"))
    assert curve_data["schema_version"] == "futureagi.training-curve.v1"
    assert curve_data["resumed_from"] == str(out_dir / "checkpoint-75")
    assert len(curve_data["steps"]) == 2
    assert curve_data["steps"][0]["loss"] == pytest.approx(1.25)


def test_build_sft_trainer_raises_clear_error_when_trl_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "trl", None)  # type: ignore[arg-type]
    with pytest.raises(TrainerError, match="trl is required"):
        build_sft_trainer(model="Qwen/Qwen2.5-3B-Instruct", train_dataset=[])


def test_build_quantization_config_raises_when_torch_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "torch", None)  # type: ignore[arg-type]
    with pytest.raises(TrainerError, match="torch is required"):
        build_quantization_config(load_in_4bit=True)


# --- 2. Live G5 Media-to-Loss Guard Tests --------------------------------------------


def test_verify_media_affects_logprobs_passes_and_fails_loud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_training_stack(monkeypatch)
    import torch  # fake torch installed above

    class _Gemma4MockProcessor:
        _alk_processor_name = "Gemma4Processor"
        audio_token_id = 99

        def encode(self, text: str, *, add_special_tokens: bool = False) -> list[int]:
            _ = add_special_tokens
            return [5, 6, 7]

        def apply_chat_template(
            self, *, conversation: list[dict[str, Any]], **kwargs: Any
        ) -> dict[str, Any]:
            _ = kwargs
            has_audio = any(
                isinstance(m.get("content"), list)
                and any(isinstance(p, dict) and p.get("type") == "audio" for p in m["content"])
                for m in conversation
            )
            if has_audio:
                return {
                    "input_ids": np.array([[1, 99, 99, 2]], dtype=np.int64),
                    "input_features": np.ones((1, 4, 8), dtype=np.float32),
                    "input_features_mask": np.ones((1, 4), dtype=np.bool_),
                }
            return {"input_ids": np.array([[1, 2]], dtype=np.int64)}

    class _AudioSensitiveModel:
        def __init__(self, *, sensitive: bool) -> None:
            self.sensitive = sensitive
            self.training = False

        def eval(self) -> None:
            self.training = False

        def train(self) -> None:
            self.training = True

        def forward(self, input_ids: Any, attention_mask: Any = None, **kwargs: Any) -> Any:
            _ = attention_mask
            seq_len = input_ids.shape[1]
            vocab = 12
            logits = np.zeros((1, seq_len, vocab), dtype=np.float32)
            # If audio features arrived and model is sensitive, assign high logit to target tokens 5,6,7.
            if self.sensitive and "input_features" in kwargs:
                for pos in range(seq_len):
                    logits[0, pos, 5] = 6.0
                    logits[0, pos, 6] = 6.0
                    logits[0, pos, 7] = 6.0
            return types.SimpleNamespace(logits=torch.tensor(logits))

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            return self.forward(*args, **kwargs)

    proc = _Gemma4MockProcessor()
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "audio", "audio": np.zeros(1600, dtype=np.float32), "sampling_rate": 16000},
                {"type": "text", "text": "Transcribe Kannada."},
            ],
        }
    ]

    proof = verify_media_affects_logprobs(
        _AudioSensitiveModel(sensitive=True),
        proc,
        msgs,
        completion_text="ನಮಸ್ಕಾರ",
        min_gain=0.5,
    )
    assert proof["guard"] == "G5"
    assert proof["passed"] is True
    assert proof["modality"] == "audio"
    assert proof["processor"] == "Gemma4Processor"
    assert proof["logp_gain_nats_per_token"] >= 0.5

    with pytest.raises(TrainerError, match="guard G5 failed"):
        verify_media_affects_logprobs(
            _AudioSensitiveModel(sensitive=False),
            proc,
            msgs,
            completion_text="ನಮಸ್ಕಾರ",
            min_gain=0.5,
        )


# --- 3. Recipe Live Dispatch Tests (examples/recipes/_common.py) ---------------------


def test_recipe_live_dispatch_invokes_sft_and_grpo_and_writes_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec = _install_fake_training_stack(monkeypatch)
    retro_recipe = _load_script_module(RECIPES_DIR / "retro_env" / "recipe.py", "alk_live_retro_recipe")

    # 1. Live SFT dispatch with --local-gpu --quantize-4bit --resume
    sft_out = tmp_path / "recipe_sft"
    (sft_out / "checkpoint-25").mkdir(parents=True)
    rc = retro_recipe.main(
        [
            "--local-gpu",
            "--trainer",
            "sft",
            "--quantize-4bit",
            "--resume",
            "--max-steps",
            "2",
            "--eval-limit",
            "5",
            "--output-dir",
            str(sft_out),
        ]
    )
    assert rc == 0
    out_payload = json.loads(capsys.readouterr().out)
    assert out_payload["schema_version"] == "futureagi.recipe-live-run.v1"
    assert out_payload["trainer"] == "sft"
    assert out_payload["quantize_4bit"] is True
    assert out_payload["resumed_from"] == str(sft_out / "checkpoint-25")
    assert Path(out_payload["training_curve_path"]).is_file()
    card_path = Path(out_payload["eval_card_path"])
    assert card_path.is_file()
    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card["schema_version"] == EVAL_CARD_SCHEMA_VERSION
    assert len(rec["sft_trainers"]) == 1

    # 2. Live GRPO dispatch with --local-gpu --trainer grpo
    grpo_out = tmp_path / "recipe_grpo"
    rc2 = retro_recipe.main(
        [
            "--local-gpu",
            "--trainer",
            "grpo",
            "--max-steps",
            "2",
            "--output-dir",
            str(grpo_out),
        ]
    )
    assert rc2 == 0
    out_payload2 = json.loads(capsys.readouterr().out)
    assert out_payload2["trainer"] == "grpo"
    assert len(rec["grpo_trainers"]) == 1
    assert (grpo_out / "training_curve.json").is_file()
    assert (grpo_out / "eval_card.json").is_file()


def test_recipe_live_dispatch_fails_clearly_when_trl_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(sys.modules, "trl", None)  # type: ignore[arg-type]
    retro_recipe = _load_script_module(
        RECIPES_DIR / "retro_env" / "recipe.py", "alk_live_retro_missing_trl"
    )
    with pytest.raises(SystemExit) as exc_info:
        retro_recipe.main(["--local-gpu", "--output-dir", str(tmp_path / "missing_trl")])
    assert "pip install" in str(exc_info.value)
    assert "trl" in str(exc_info.value)


# --- 4. GPU Proof Runner Offline Dry-Run & Spot-Resume Tests -------------------------


@pytest.mark.parametrize("proof_name", ["retro_env", "fleurs_kn"])
def test_run_gpu_proof_dry_run_zero_network_and_valid_artifacts(
    proof_name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _deny_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network call attempted during --dry-run")

    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)

    out_dir = tmp_path / f"proof_{proof_name}"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [
            sys.executable,
            str(PROOF_SCRIPT),
            "--proof",
            proof_name,
            "--output-dir",
            str(out_dir),
            "--dry-run",
            "--max-wall-minutes",
            "5",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"{proof_name} failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    summary = json.loads(proc.stdout)
    assert summary["status"] == "ok"
    assert summary["proof"] == proof_name
    assert summary["dry_run"] is True
    assert summary["eval_card_schema"] == EVAL_CARD_SCHEMA_VERSION
    assert summary["heldout_count"] >= 1
    assert summary["checkpoint_sha256"].startswith("sha256:")

    # Official Eval Card checks
    card = json.loads((out_dir / "eval_card.json").read_text(encoding="utf-8"))
    assert card["schema_version"] == EVAL_CARD_SCHEMA_VERSION
    assert card["coverage"]["complete"] is True
    assert len(card["models"]) == 2  # baseline + trained
    assert card["provenance"]["checkpoint_sha256"] == summary["checkpoint_sha256"]
    assert card["paired_comparison"]["paired_n"] == summary["heldout_count"]
    assert card["paired_comparison"]["mean_reward_delta"] > 0.0
    assert (out_dir / "eval_card.md").is_file()

    # Training curve checks
    curve = json.loads((out_dir / "training_curve.json").read_text(encoding="utf-8"))
    assert curve["schema_version"] == "futureagi.training-curve.v1"
    assert curve["proof"] == proof_name
    assert len(curve["steps"]) >= 1

    # LoRA adapter checks
    assert (out_dir / "final_adapter" / "adapter_config.json").is_file()
    assert (out_dir / "final_adapter" / "adapter_model.safetensors").is_file()

    if proof_name == "fleurs_kn":
        g5 = json.loads((out_dir / "g5_media_guard_proof.json").read_text(encoding="utf-8"))
        assert g5["guard"] == "G5"
        assert g5["passed"] is True
        assert g5["logp_gain_nats_per_token"] >= 0.5


def test_gpu_proof_spot_resume_and_disjoint_split_enforcement(tmp_path: Path) -> None:
    mod = _load_script_module(PROOF_SCRIPT, "alk_run_gpu_proof_unit")

    # Disjoint split guard fails closed on overlap.
    with pytest.raises(RuntimeError, match="split contamination"):
        mod.assert_disjoint_splits(["t1", "t2"], ["t2", "t3"], label="retro_env")

    # Retro route JSON extraction handles tool wrapper, fenced JSON, and bare routes.
    wrapped = '```json\n{"tool": "emit_routes", "arguments": {"routes": [{"steps": [{"product": "A", "reactants": ["B"]}]}]}}\n```'
    routes = mod.extract_retro_routes_from_text(wrapped)
    assert len(routes) == 1
    assert routes[0]["steps"][0]["product"] == "A"

    # Spot resume reuses already-completed baseline episodes without duplication.
    out_dir = tmp_path / "spot_resume_fleurs"
    rc1 = mod.main(["--proof", "fleurs_kn", "--output-dir", str(out_dir), "--dry-run"])
    assert rc1 == 0
    base_before = (out_dir / "baseline_episodes.jsonl").read_text(encoding="utf-8").splitlines()

    rc2 = mod.main(["--proof", "fleurs_kn", "--output-dir", str(out_dir), "--dry-run", "--resume"])
    assert rc2 == 0
    base_after = (out_dir / "baseline_episodes.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(base_after) == len(base_before)


def test_gpu_proof_provenance_fails_closed_for_live_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script_module(PROOF_SCRIPT, "alk_run_gpu_proof_prov")
    monkeypatch.delenv("ALK_GIT_COMMIT", raising=False)
    monkeypatch.delenv("ALK_ENVIRONMENT_DIGEST", raising=False)
    monkeypatch.delenv("ALK_SUITE_DIGEST", raising=False)
    monkeypatch.setattr(mod, "_git_head_commit", lambda *, explicit="": explicit.strip())

    args = mod.build_arg_parser().parse_args(["--proof", "fleurs_kn"])
    with pytest.raises(ValueError, match="unprovenanced eval card"):
        mod._resolve_card_provenance(args, bundle_id="fleurs_asr")

    manifest = tmp_path / "catalog_manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "name": "fleurs_asr",
                        "environment_digest": "sha256:env123",
                        "suite_digest": "sha256:suite456",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    args_ok = mod.build_arg_parser().parse_args(
        [
            "--proof",
            "fleurs_kn",
            "--alk-commit",
            "42bf0f6460c5aa16e20e87983b5e9aa114faf23f",
            "--platform-commit",
            "40327ff9e264cee346be5fa3e727ff95548f2e2a",
            "--template-reference",
            "alk-hosted@sha256:5aca31d3",
            "--catalog-manifest",
            str(manifest),
        ]
    )
    prov = mod._resolve_card_provenance(args_ok, bundle_id="fleurs_asr")
    assert prov["alk_commit"] == "42bf0f6460c5aa16e20e87983b5e9aa114faf23f"
    assert prov["environment_digest"] == "sha256:env123"
    assert prov["suite_digest"] == "sha256:suite456"
