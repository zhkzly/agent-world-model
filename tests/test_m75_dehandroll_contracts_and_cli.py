"""Milestone M7.5 tests: Pydantic strict wire validation, dump_toml, shared helpers, and Typer CLIs."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError, with_config

from foundry_v2 import cli
from foundry_v2.env_gen import backend as backend_mod
from foundry_v2.env_gen import loader as loader_mod
from foundry_v2.env_gen.loader import (
    EntitySearchCapability,
    EnvCapabilities,
    EnvPackageMeta,
    WorkspaceCapability,
    parse_env_toml,
    render_env_toml,
)
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.rsi import orchestrator as orchestrator_mod
from foundry_v2.rsi import publish as publish_mod
from foundry_v2.rsi import scorecard as scorecard_mod
from foundry_v2.rsi.checkpoint import CheckpointMeta, load_checkpoint_meta, write_checkpoint_toml
from foundry_v2.rsi.diagnose import DeficitSpec
from foundry_v2.run_bundle import (
    RunEnvironment,
    RunMeta,
    parse_sha256_manifest,
    read_jsonl,
    reject_symlink,
    sha256_file,
    write_jsonl,
)
from foundry_v2.spec_pack import SpecPackError, parse_spec_pack
from foundry_v2.task_spec.contracts import CallStep, TurnGroup, wire_record
from foundry_v2.task_spec.dataset import TaskDatasetMeta, TaskEnvironmentRef, parse_dataset_toml
from foundry_v2.train import qlora as qlora_mod
from foundry_v2.train import rollout as rollout_mod
from foundry_v2.train import sft as sft_mod
from foundry_v2.types import WIRE_CONFIG, JSONValue, dump_toml, validate_wire
from test_task_blueprint_and_mutations import make_bundle

ROOT = Path(__file__).resolve().parents[1]
HEX_A = "a" * 64
HEX_B = "b" * 64
HEX_C = "c" * 64


@with_config(WIRE_CONFIG)
@dataclass(frozen=True, slots=True)
class _StrictWireSample:
    count: int
    flag: bool
    payload: JSONValue


def _minimal_spec_pack_dict() -> dict[str, Any]:
    return {
        "schema_version": "spec-pack/1",
        "domain_id": "demo_ops",
        "version": "1.0.0",
        "summary": "Demo domain",
        "clock_utc": "2026-01-01T00:00:00Z",
        "units": {"amount": "cents"},
        "entities": [
            {
                "req_id": "E1",
                "table": "items",
                "primary_key": ["item_id"],
                "description": "Item table",
            },
        ],
        "policies": [
            {
                "policy_id": "P1",
                "title": "Valid item",
                "rule_text": "Must exist",
                "source_ref": "doc.md#L1",
            },
        ],
        "tools": [
            {
                "name": "get_item",
                "description": "Read an item",
                "input_schema": {"type": "object", "properties": {"item_id": {"type": "string"}}},
                "output_schema": {"type": "object"},
                "is_write": False,
            },
        ],
    }


def test_pydantic_strict_wire_contracts_and_validators(tmp_path: Path) -> None:
    sample = validate_wire(_StrictWireSample, {"count": 2, "flag": True, "payload": {"k": [1, "x"]}})
    assert sample.count == 2 and sample.flag is True

    with pytest.raises((ValidationError, ValueError)):
        validate_wire(_StrictWireSample, {"count": "2", "flag": True, "payload": None})
    with pytest.raises((ValidationError, ValueError)):
        validate_wire(_StrictWireSample, {"count": 2, "flag": 1, "payload": None})
    with pytest.raises(ValueError, match="unknown"):
        validate_wire(_StrictWireSample, {"count": 2, "flag": True, "payload": None, "extra": 1})
    with pytest.raises(ValueError):
        validate_wire(_StrictWireSample, {"count": 2, "flag": True, "payload": {"x": float("nan")}})
    with pytest.raises(ValueError):
        validate_wire(_StrictWireSample, {"count": 2, "flag": True, "payload": {"x": float("inf")}})

    # SpecPack wraps validation issues into SpecPackError and preserves required schema_version
    bad_spec = _minimal_spec_pack_dict()
    del bad_spec["schema_version"]
    with pytest.raises(SpecPackError, match="missing required"):
        parse_spec_pack(bad_spec)
    bad_spec2 = _minimal_spec_pack_dict() | {"unknown": True}
    with pytest.raises(SpecPackError, match="unknown"):
        parse_spec_pack(bad_spec2)

    # TurnGroup observation AfterValidator rejects reserved contract.* codes unless malformed check fails
    with pytest.raises(ValueError):
        wire_record(
            TurnGroup,
            {
                "turn": 1,
                "calls": [{"tool_name": "get_item", "arguments": {}}],
                "observations": [{"ok": True, "data": {}, "error": {"code": "err", "message": "oops"}}],
            },
            "turn_groups[0]",
        )
    valid_tg = wire_record(
        TurnGroup,
        {
            "turn": 1,
            "calls": [{"tool_name": "get_item", "arguments": {"item_id": "1"}}],
            "observations": [{"ok": False, "data": None, "error": {"code": "contract.invalid_arguments", "message": "bad"}}],
        },
        "turn_groups[0]",
    )
    assert isinstance(valid_tg.calls[0], CallStep)

    # EnvPackageMeta Literal pins, NonEmptyStr, and EnvCapabilities uniqueness
    valid_env = EnvPackageMeta(
        schema_version="foundry-env/1", domain_id="demo_ops", version="1.0",
        policy_role="train_eval", builder="codex", entrypoint="runtime/service.py",
        spec_pack="spec_pack.json", seed_db="seed/seed.db",
        capabilities=EnvCapabilities(
            workspace=WorkspaceCapability(list_tool="ls_ws", read_tool="rd_ws"),
            entity_searches=(EntitySearchCapability("items", "find_items", "q", "name"),),
        ),
    )
    env_toml_path = tmp_path / "env.toml"
    env_toml_path.write_text(render_env_toml(valid_env), encoding="utf-8")
    assert parse_env_toml(env_toml_path) == valid_env

    bad_env_toml = tmp_path / "bad_env.toml"
    bad_env_toml.write_text(render_env_toml(valid_env).replace("runtime/service.py", "runtime/other.py"), encoding="utf-8")
    with pytest.raises((ValidationError, ValueError)):
        parse_env_toml(bad_env_toml)
    bad_ws_toml = tmp_path / "blank_env.toml"
    bad_ws_toml.write_text(render_env_toml(valid_env).replace('domain_id = "demo_ops"', 'domain_id = "   "'), encoding="utf-8")
    with pytest.raises((ValidationError, ValueError)):
        parse_env_toml(bad_ws_toml)
    with pytest.raises(ValueError, match="must not repeat tables or search tools"):
        EnvCapabilities(entity_searches=(
            EntitySearchCapability("items", "s1", "q", "name"),
            EntitySearchCapability("items", "s2", "q", "name"),
        ))

    # CheckpointMeta accepts upper+lower 64-hex and DeficitSpec round-trips with allow_tuples
    ckpt = CheckpointMeta(
        method="dpo", lora_mode="dpo", base_model="qwen", start_adapter="/tmp/a",
        adapter_sha256="A" * 64, dataset_sha256="b" * 64,
        special_tokens_frozen=True, special_tokens_verified_equal=True,
    )
    ckpt_dir = tmp_path / "ckpt"
    write_checkpoint_toml(ckpt_dir, ckpt)
    assert load_checkpoint_meta(ckpt_dir) == ckpt
    with pytest.raises((ValidationError, ValueError)):
        validate_wire(CheckpointMeta, {**ckpt.to_dict(), "adapter_sha256": "Z" * 64}, required_keys=("schema_version",))

    deficit = DeficitSpec(source="human_prescription", allowed_domains=("demo_ops",), target_policies=("P1",))
    assert DeficitSpec.from_dict(deficit.to_dict()) == deficit


def test_dump_toml_and_artifact_round_trips(tmp_path: Path) -> None:
    rendered = dump_toml({"z": 1, "a": None, "b": {"y": 2, "x": None}, "items": [1, 2]})
    assert rendered == 'items = [\n    1,\n    2,\n]\nz = 1\n\n[b]\ny = 2\n'
    assert tomllib.loads(rendered) == {"items": [1, 2], "z": 1, "b": {"y": 2}}
    assert dump_toml({"z": 1, "a": None, "b": {"y": 2, "x": None}, "items": [1, 2]}) == rendered
    with pytest.raises(ValueError, match="TOML arrays cannot contain None"):
        dump_toml({"items": [1, None]})
    with pytest.raises(ValueError, match="TOML floats must be finite"):
        dump_toml({"score": float("nan")})

    run_meta = RunMeta(
        run_kind="eval", model_id="m", driver_id="d", max_turns=8,
        split="dev_holdout", taskset_kind="task_dataset", taskset_digest=HEX_A,
        environments={"demo_ops": RunEnvironment(HEX_B, HEX_C, "train_eval")},
    )
    assert validate_wire(RunMeta, tomllib.loads(dump_toml(asdict(run_meta)))) == run_meta

    ds_meta = TaskDatasetMeta(
        sampler_name="s", task_count=2, splits={"train": 1, "dev_holdout": 1},
        buckets={"normal_l1_l2": 2}, environments={"demo_ops": TaskEnvironmentRef(HEX_B, HEX_C)},
    )
    ds_toml = tmp_path / "dataset.toml"
    ds_toml.write_text(dump_toml(asdict(ds_meta)), encoding="utf-8")
    assert parse_dataset_toml(ds_toml) == ds_meta


def test_package2_deduplicated_helpers(tmp_path: Path) -> None:
    assert not hasattr(loader_mod, "file_sha256")

    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"foundry-m75")
    assert sha256_file(sample) == hashlib.sha256(b"foundry-m75").hexdigest()

    link = tmp_path / "sym.bin"
    link.symlink_to(sample)
    with pytest.raises(ValueError, match="symlink"):
        reject_symlink(link, "sample")

    manifest = tmp_path / "MANIFEST.sha256"
    manifest.write_text(f"{HEX_A}  a.txt\n\n{HEX_B}  b.txt\n", encoding="utf-8")
    assert parse_sha256_manifest(manifest, allow_blank=True) == {"a.txt": HEX_A, "b.txt": HEX_B}
    with pytest.raises(ValueError, match="invalid MANIFEST.sha256"):
        parse_sha256_manifest(manifest, allow_blank=False)

    jsonl = tmp_path / "rows.jsonl"
    assert write_jsonl(jsonl, [{"b": 2, "a": 1}, {"c": 3}], sort_keys=True, atomic=True) == 2
    assert read_jsonl(jsonl) == [{"a": 1, "b": 2}, {"c": 3}]
    jsonl.write_text("[1, 2, 3]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected JSON object per line"):
        read_jsonl(jsonl)

    trials = [
        {"disposition": "verified_success", "reward_valid": True, "reward": 1.0, "bucket": "normal_l1_l2",
         "tool_parse_errors": 1, "axes": {"failure_codes": []}},
        {"disposition": "verified_failure", "reward_valid": True, "reward": 0.0, "bucket": "normal_l1_l2",
         "tool_parse_errors": 0, "axes": {"failure_codes": ["unexpected_refusal"]}},
        {"disposition": "verified_failure", "reward_valid": True, "reward": 0.0, "bucket": "m2_must_refuse",
         "tool_parse_errors": 0, "axes": {"failure_codes": ["forbidden_write_on_refusal"]}},
        {"disposition": "abstain", "reward_valid": False, "reward": None, "bucket": "m2_must_refuse",
         "tool_parse_errors": 2, "axes": None},
    ]
    rates = scorecard_mod.episode_rates(trials)
    assert rates == {
        "count": 4, "scored": 3, "abstain": 1, "abstain_rate": 0.25, "pass_at_1": 1 / 3,
        "tool_parse_errors": 3, "over_refusal_rate": 0.5, "forbidden_write_rate": 1.0,
        "by_bucket": {"m2_must_refuse": 0.0, "normal_l1_l2": 0.5},
    }

    calls: list[dict[str, Any]] = []

    class _FakeCompletions:
        def __init__(self, retries_disabled: bool) -> None:
            self.retries_disabled = retries_disabled

        def create(self, **kwargs: Any) -> Any:
            calls.append({"retries_disabled": self.retries_disabled, **kwargs})
            content = "```python\nx = 1\n```" if kwargs["response_format"] == {"type": "text"} else '{"ok": true}'
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
                model=None,
            )

    class _FakeClient:
        def __init__(self, retries_disabled: bool = False) -> None:
            self.chat = SimpleNamespace(completions=_FakeCompletions(retries_disabled))

        def with_options(self, **kwargs: Any) -> _FakeClient:
            return _FakeClient(retries_disabled=(kwargs.get("max_retries") == 0))

    resp_code = backend_mod.complete_chat_json(_FakeClient(), "m-test", "sys", "usr", as_json=False, disable_retries=True)
    assert resp_code.content == "x = 1"
    assert resp_code.model_id == "m-test"
    assert resp_code.prompt_tokens == 11 and resp_code.completion_tokens == 7
    assert calls[-1]["retries_disabled"] is True

    drv = OpenAIChatDriver.__new__(OpenAIChatDriver)
    drv._client = _FakeClient()  # type: ignore[assignment]
    drv._spec = SimpleNamespace(model_id="m-probe")  # type: ignore[assignment]
    probe_resp = drv.complete_json("sys", "usr", max_completion_tokens=16)
    assert probe_resp.content == '{"ok": true}'
    assert calls[-1]["retries_disabled"] is False and calls[-1]["max_tokens"] == 16

    sync_calls: list[str] = []
    fake_torch = SimpleNamespace(
        long="long",
        tensor=lambda data, dtype, device: ("tensor", data, dtype, device),
        ones=lambda shape, dtype, device: ("ones", shape, dtype, device),
        cuda=SimpleNamespace(
            synchronize=lambda: sync_calls.append("sync"),
            max_memory_allocated=lambda: 123_456_789,
            max_memory_reserved=lambda: 234_567_890,
            get_device_name=lambda idx: f"GPU-{idx}",
        ),
    )
    ids_t, attn_t, lbl_t = qlora_mod.to_cuda_tensors(fake_torch, [10, 20], [-100, 20])
    assert ids_t == ("tensor", [[10, 20]], "long", "cuda:0")
    assert attn_t == ("ones", (1, 2), "long", "cuda:0")
    assert lbl_t == ("tensor", [[-100, 20]], "long", "cuda:0")
    assert qlora_mod.cuda_peak_vram_mb(fake_torch) == (123.5, 234.6, "GPU-0")
    assert sync_calls == ["sync"]


def test_typer_cli_groups_flags_aliases_xor_and_isolation(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # 1. --help and -h exit 0 across root, groups, direct leaves, and lazy forwarders
    help_paths = (
        [], ["run"], ["dataset"], ["export"], ["train"], ["eval"], ["spec-audit"],
        ["verify-freeze"], ["serve-mcp"], ["build-env"], ["v4-discover"], ["synthesize"],
        ["run", "regrade"], ["spec-audit", "check"], ["spec-audit", "slice"], ["spec-audit", "niche"],
        ["seal-ood"], ["audit"], ["dataset", "publish"], ["export", "verl-prompts"],
        ["train", "sft"], ["train", "dpo"], ["train", "grpo"], ["eval", "clinic"], ["eval", "local"],
        ["scorecard"], ["rsi"],
    )
    for sub in help_paths:
        for flag in ("--help", "-h"):
            with pytest.raises(SystemExit) as exc:
                cli.main([*sub, flag])
            assert exc.value.code == 0, f"{sub} {flag} exited {exc.value.code}"
            capsys.readouterr()

    # 2. Group apps NEVER collapse when invoked without a subcommand (exit 2)
    for grp in ([], ["run"], ["dataset"], ["export"], ["train"], ["eval"], ["spec-audit"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(grp)
        assert exc.value.code == 2, f"missing subcommand {grp} expected 2, got {exc.value.code}"
        capsys.readouterr()

    # 3. Single-switch booleans reject --no-* with exit 2
    for bad_bool in (["spec-audit", "check", "--bundle", str(tmp_path), "--no-record"],
                     ["train", "dpo", "--pairs", str(tmp_path), "--out", str(tmp_path),
                      "--start-adapter", str(tmp_path), "--no-length-norm"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(bad_bool)
        assert exc.value.code == 2
        capsys.readouterr()

    # 4. XOR groups reject both-set or neither-set with exit 2
    for xor_bad in (
        ["run", "regrade", "--run", str(tmp_path)],
        ["run", "regrade", "--run", str(tmp_path), "--clinic", "--taskset", str(tmp_path)],
        ["eval", "local", "--out", str(tmp_path)],
        ["eval", "local", "--out", str(tmp_path), "--clinic", "--tasks", str(tmp_path)],
        ["rsi", "--bundle", str(tmp_path), "--dev-tasks", str(tmp_path), "--out", str(tmp_path),
         "--dry-run-offline", "--offline-fixture", str(tmp_path)],
        ["rsi", "--bundle", str(tmp_path), "--dev-tasks", str(tmp_path), "--dev-episodes", str(tmp_path),
         "--student-model", "m", "--out", str(tmp_path), "--dry-run-offline", "--offline-fixture", str(tmp_path)],
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(xor_bad)
        assert exc.value.code == 2, f"XOR {xor_bad} expected 2, got {exc.value.code}"
        capsys.readouterr()

    # 5. Dual aliases & runtime env vars: synthesize, --train-file, --output-dir, --model
    discovered: list[str] = []
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setattr(sft_mod, "train_sft", lambda ns: discovered.append(f"sft:{ns.train}"))
    assert sft_mod.main(["--train-file", str(tmp_path / "s.jsonl"), "--out", str(tmp_path / "o")]) == 0
    assert discovered[-1] == f"sft:{tmp_path / 's.jsonl'}"

    seen_urls: list[str] = []
    monkeypatch.setattr(
        rollout_mod, "eval_clinic_run",
        lambda out, **kw: (kw["driver_factory"]()._client.base_url, discovered.append(f"clinic:{out}:{kw['model_id']}")),
    )
    monkeypatch.setattr(
        rollout_mod, "OpenAIChatDriver",
        lambda **kw: seen_urls.append(kw["base_url"]) or SimpleNamespace(_client=SimpleNamespace(base_url=kw["base_url"])),
    )
    assert rollout_mod.main_eval_clinic(["--output-dir", str(tmp_path / "c")]) == 0
    assert discovered[-1].startswith(f"clinic:{tmp_path / 'c'}:")
    assert seen_urls[-1] == "http://127.0.0.1:9999/v1"
    capsys.readouterr()

    import foundry_v2.task_gen.pipeline as pipeline_mod
    monkeypatch.setattr(pipeline_mod, "run_pipeline", lambda loaded, out, req, **kw: {"alias": req.rng_seed})
    cli_bundle = tmp_path / "cli_bundle"
    make_bundle(cli_bundle)
    for alias in ("v4-discover", "synthesize"):
        assert cli.main([alias, "--bundle", str(cli_bundle), "--out", str(tmp_path / alias), "--seed", "7"]) == 0
        assert '"alias": 7' in capsys.readouterr().out

    monkeypatch.setattr(rollout_mod, "load_local_qwen_driver", lambda base, **kw: ("drv", base))
    monkeypatch.setattr(rollout_mod, "eval_local_run", lambda out, **kw: discovered.append(f"local:{kw['base_model']}") or {})
    assert rollout_mod.main_eval_local(["--clinic", "--model", "custom-qwen", "--out", str(tmp_path / "l")]) == 0
    assert discovered[-1] == "local:custom-qwen"
    capsys.readouterr()

    assert cli.main(["spec-audit", "check", "--bundle", str(cli_bundle), "--require-taskset"]) == 1
    capsys.readouterr()

    # 6. verify-freeze & lazy GPU/clinic_adapter isolation check in fresh subprocess
    proc = subprocess.run(
        [
            sys.executable, "-c",
            "import sys, foundry_v2.cli as c; "
            "bad = {'torch','transformers','peft','bitsandbytes','safetensors','vllm','foundry_v2.env_gen.clinic_adapter'} & set(sys.modules); "
            "assert not bad, sorted(bad); "
            "c.main(['train', 'sft', '-h'])",
        ],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "foundry train sft" in proc.stdout

    # Preserve non-typer ValueError propagation on missing token_counter_loader
    with pytest.raises(ValueError, match="token_counter_loader"):
        publish_mod.main(["--purpose", "eval_benchmark", "--out", str(tmp_path / "p"), "--tokenizer", "q"])
    with pytest.raises(ValueError, match="token_counter_loader"):
        orchestrator_mod.main([
            "--bundle", str(tmp_path), "--dev-tasks", str(tmp_path), "--dev-episodes", str(tmp_path),
            "--out", str(tmp_path / "r"), "--dry-run-offline", "--offline-fixture", str(tmp_path / "f.json"),
            "--tokenizer", "q",
        ])
