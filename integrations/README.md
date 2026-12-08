# Foundry V2 External Framework Integrations (`integrations/`)

Statically gated (`ruff`, `mypy --strict`, AST checks) external training recipes consuming Foundry V2 artifacts (`DerivedDataset`, `FoundryVerlAdapter`, `verl-prompts`) and emitting canonical `checkpoint.toml` (`foundry-checkpoint/1`) bundles for `foundry eval` and `foundry scorecard`.

`src/foundry_v2/` never imports `integrations/`.

## 1. Hugging Face TRL (`integrations/trl/`) — Primary Single-GPU (12GB) Stack

- **SFT**: `python -m integrations.trl.sft_trl --dataset <sft_derived> --out <ckpt_dir> --lora-mode fresh_sft --token-lr 5e-3`
- **DPO (`sigmoid_norm + sft`)**: `python -m integrations.trl.dpo_trl --dataset <dpo_derived> --start-adapter <sft_ckpt> --out <ckpt_dir>`
- **GRPO (`dr_grpo` + `rollout_func` + `env_mask`)**: `python -m integrations.trl.grpo_trl --taskset <taskset> --bundle <env_bundle>... --start-adapter <sft_ckpt> --out <ckpt_dir>`

All three scripts enforce `C-05` (`RLIMIT_NOFILE`, `<= 12,000 MB` VRAM) and `C-06` (`<tool_call>` unfreeze in `fresh_sft`, bitwise freeze + triple-locked optimizer/step guard in `dpo`/`grpo`).

## 2. veRL (`integrations/verl/`) — Multi-GPU / Cluster RL

Export leak-free RL prompts with `foundry export verl-prompts`, wrap `TaskSessionPool` via `integrations.verl.bridge.FoundryVerlToolBridge`, and start from `integrations/verl/config_template.yaml`.

## 3. LLaMA-Factory (`integrations/llamafactory/`) — External QLoRA Alternative

Convert verified `DerivedDataset` bundles (`train_sft` or `train_dpo`) to ShareGPT JSON + `dataset_info.json`:

```bash
python -m integrations.llamafactory.export_dataset --dataset <derived_dir> --out <lf_data_dir> --name foundry_train
```

Note: `sft_qlora.yaml` and `dpo_qlora.yaml` are standard QLoRA templates; LLaMA-Factory does not natively expose PEFT `trainable_token_indices` (`C-06` is natively enforced in `integrations/trl/`).
