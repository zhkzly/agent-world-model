"""Canonical Artifact 3 (RunBundle: foundry-run/1 + foundry-trial/1) writer, reader, and verifier."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Final, Literal, cast

from foundry_v2.episodes import (
    TRIAL_SCHEMA_VERSION,
    EpisodeRecord,
    archive_raw_text,
    episode_json,
    episode_to_messages,
)
from foundry_v2.proxy import LedgerEntry
from foundry_v2.types import JSONObject, SHA256Digest

RUN_SCHEMA_VERSION: Final = "foundry-run/1"
HEX64_RE: Final = re.compile(r"[0-9a-f]{64}")
_MANIFEST_NAME: Final = "MANIFEST.sha256"
_RUN_TOML: Final = "run.toml"
_TRIALS_JSONL: Final = "trials.jsonl"
_MANIFEST_FILES: Final = (_RUN_TOML, _TRIALS_JSONL)

RunKind = Literal["eval", "teacher", "rsi_dev", "grpo_rollout", "regrade"]
RunSplit = Literal["train", "dev_holdout", "sealed_ood", "all"]
TrialSplit = Literal["train", "dev_holdout", "sealed_ood"]
TasksetKind = Literal["task_dataset", "clinic_ops_frozen"]
PolicyRole = Literal["train_eval", "sealed_ood_eval"]


@dataclass(frozen=True, slots=True)
class RunEnvironment:
    env_digest: SHA256Digest
    seed_digest: SHA256Digest
    policy_role: PolicyRole = "train_eval"
    workspace_digest: SHA256Digest | None = None

    def __post_init__(self) -> None:
        if (not HEX64_RE.fullmatch(self.env_digest) or not HEX64_RE.fullmatch(self.seed_digest)
                or (self.workspace_digest is not None and not HEX64_RE.fullmatch(self.workspace_digest))
                or self.policy_role not in ("train_eval", "sealed_ood_eval")):
            raise ValueError("invalid RunEnvironment digests or policy_role")


@dataclass(frozen=True, slots=True)
class RunMeta:
    run_kind: RunKind
    model_id: str
    driver_id: str
    max_turns: int
    split: RunSplit
    taskset_kind: TasksetKind
    taskset_digest: SHA256Digest
    environments: Mapping[str, RunEnvironment]
    trial_count: int = 0
    scored_count: int = 0
    abstain_count: int = 0
    adapter: str | None = None
    adapter_sha256: SHA256Digest | None = None
    do_sample: bool | None = None
    max_tokens: int | None = None
    source_run_digest: SHA256Digest | None = None
    schema_version: Literal["foundry-run/1"] = RUN_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if (self.schema_version != RUN_SCHEMA_VERSION
                or self.run_kind not in ("eval", "teacher", "rsi_dev", "grpo_rollout", "regrade")
                or self.split not in ("train", "dev_holdout", "sealed_ood", "all")
                or self.taskset_kind not in ("task_dataset", "clinic_ops_frozen")
                or not HEX64_RE.fullmatch(self.taskset_digest)
                or not self.environments
                or self.max_turns < 1 or min(self.trial_count, self.scored_count, self.abstain_count) < 0
                or self.scored_count + self.abstain_count != self.trial_count):
            raise ValueError("invalid RunMeta fields or counts")
        if any(d is not None and not HEX64_RE.fullmatch(d) for d in (self.adapter_sha256, self.source_run_digest)):
            raise ValueError("optional RunMeta SHA-256 digests must be 64-hex")
        if any((e.policy_role == "sealed_ood_eval") != (self.split == "sealed_ood") for e in self.environments.values()):
            raise ValueError("sealed_ood_eval environment requires split='sealed_ood'")
        if ((self.taskset_kind == "clinic_ops_frozen" and self.split != "sealed_ood")
                or (self.split == "sealed_ood" and self.run_kind not in ("eval", "regrade"))):
            raise ValueError("sealed_ood RunBundle requires run_kind in ('eval', 'regrade') and policy_role='sealed_ood_eval'")


@dataclass(frozen=True, slots=True)
class LoadedRunBundle:
    run_dir: Path
    meta: RunMeta
    digest: SHA256Digest
    trials: tuple[JSONObject, ...]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"artifact {label} cannot be a symlink: {path}")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


def verify_sha256_manifest(root: Path, expected_files: Sequence[str]) -> SHA256Digest:
    manifest_path = root / _MANIFEST_NAME
    reject_symlink(manifest_path, _MANIFEST_NAME)
    if not manifest_path.is_file():
        raise FileNotFoundError(manifest_path)
    entries: dict[str, str] = {}
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2 or not HEX64_RE.fullmatch(parts[0]) or parts[1] in entries:
            raise ValueError(f"invalid MANIFEST.sha256 entry: {line!r}")
        entries[parts[1]] = parts[0]
    if set(entries) != set(expected_files):
        raise ValueError(f"MANIFEST.sha256 must list exactly {list(expected_files)}, got {sorted(entries)}")
    for rel in expected_files:
        fpath = root / rel
        reject_symlink(fpath, rel)
        if not fpath.is_file():
            raise FileNotFoundError(fpath)
        if sha256_file(fpath) != entries[rel]:
            raise ValueError(f"MANIFEST.sha256 mismatch for {rel}")
    return sha256_file(manifest_path)


def write_sha256_manifest(root: Path, expected_files: Sequence[str]) -> SHA256Digest:
    lines = [f"{sha256_file(root / rel)}  {rel}" for rel in expected_files]
    atomic_write_bytes(root / _MANIFEST_NAME, ("\n".join(lines) + "\n").encode("utf-8"))
    return sha256_file(root / _MANIFEST_NAME)


def ledger_to_dicts(ledger: Sequence[LedgerEntry]) -> list[JSONObject]:
    return [cast(JSONObject, asdict(entry)) for entry in ledger]


def trial_from_episode(
    record: EpisodeRecord,
    *,
    trial_index: int,
    split: TrialSplit,
    env_digest: SHA256Digest,
    seed_digest: SHA256Digest,
    workspace_digest: SHA256Digest | None = None,
) -> JSONObject:
    """Convert an EpisodeRecord into a canonical foundry-trial/1 object with ledger, messages, and provenance."""
    if (split not in ("train", "dev_holdout", "sealed_ood") or trial_index < 0
            or not HEX64_RE.fullmatch(env_digest) or not HEX64_RE.fullmatch(seed_digest)
            or (workspace_digest is not None and not HEX64_RE.fullmatch(workspace_digest))):
        raise ValueError("invalid trial split, index, or provenance digests")
    public = dict(record.to_public_view())
    ep_id = record.episode_id
    trial: dict[str, Any] = {
        **public,
        "schema_version": TRIAL_SCHEMA_VERSION,
        "trial_index": trial_index,
        "trial_id": f"t{trial_index:06d}-{ep_id[:16]}",
        "episode_id": ep_id,
        "split": split,
        "messages": episode_to_messages(public),
        "ledger": ledger_to_dicts(record.ledger),
        "provenance": {
            "env_digest": env_digest,
            "seed_digest": seed_digest,
            "workspace_digest": workspace_digest,
            "system_prompt_digest": hashlib.sha256(record.system_prompt.encode()).hexdigest(),
        },
    }
    archive_raw_text(trial, "final_text")
    return cast(JSONObject, trial)


def render_run_toml(meta: RunMeta) -> str:
    lines = [
        f"schema_version = {json.dumps(meta.schema_version)}",
        f"run_kind = {json.dumps(meta.run_kind)}",
        f"model_id = {json.dumps(meta.model_id)}",
        f"driver_id = {json.dumps(meta.driver_id)}",
        f"max_turns = {meta.max_turns}",
        f"split = {json.dumps(meta.split)}",
        f"taskset_kind = {json.dumps(meta.taskset_kind)}",
        f"taskset_digest = {json.dumps(meta.taskset_digest)}",
        f"trial_count = {meta.trial_count}",
        f"scored_count = {meta.scored_count}",
        f"abstain_count = {meta.abstain_count}",
    ]
    for name in ("adapter", "adapter_sha256", "do_sample", "max_tokens", "source_run_digest"):
        if (value := getattr(meta, name)) is not None:
            lines.append(f"{name} = {'true' if value is True else 'false' if value is False else json.dumps(value)}")
    for domain in sorted(meta.environments):
        env = meta.environments[domain]
        lines.extend([
            "", f"[environments.{json.dumps(domain)}]",
            f"env_digest = {json.dumps(env.env_digest)}",
            f"seed_digest = {json.dumps(env.seed_digest)}",
            f"policy_role = {json.dumps(env.policy_role)}",
        ])
        if env.workspace_digest is not None:
            lines.append(f"workspace_digest = {json.dumps(env.workspace_digest)}")
    return "\n".join(lines) + "\n"


def parse_run_toml(path: Path) -> RunMeta:
    reject_symlink(path, _RUN_TOML)
    if not path.is_file():
        raise FileNotFoundError(path)
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    if raw.get("schema_version") != RUN_SCHEMA_VERSION:
        raise ValueError(f"unsupported run.toml schema_version: {raw.get('schema_version')!r}")
    envs_raw = raw.get("environments")
    if not isinstance(envs_raw, dict) or not envs_raw:
        raise ValueError("run.toml requires non-empty [environments] table")
    envs = {
        str(dom): RunEnvironment(str(e["env_digest"]), str(e["seed_digest"]),
                                 cast(PolicyRole, e.get("policy_role", "train_eval")), e.get("workspace_digest"))
        for dom, e in envs_raw.items()
    }
    return RunMeta(
        cast(RunKind, raw["run_kind"]), str(raw["model_id"]), str(raw["driver_id"]), int(raw["max_turns"]),
        cast(RunSplit, raw["split"]), cast(TasksetKind, raw["taskset_kind"]), str(raw["taskset_digest"]), envs,
        int(raw["trial_count"]), int(raw["scored_count"]), int(raw["abstain_count"]),
        raw.get("adapter"), raw.get("adapter_sha256"), raw.get("do_sample"), raw.get("max_tokens"), raw.get("source_run_digest"),
    )


def _validate_trial_row(trial: Mapping[str, Any], index: int, meta: RunMeta) -> None:
    split, domain, tidx = trial.get("split"), trial.get("domain_id"), trial.get("trial_index")
    if (trial.get("schema_version") != TRIAL_SCHEMA_VERSION
            or type(tidx) is not int or tidx != index or not isinstance(trial.get("trial_id"), str) or not trial["trial_id"]
            or split not in ("train", "dev_holdout", "sealed_ood")
            or (meta.split == "all" and split == "sealed_ood")
            or (meta.split != "all" and split != meta.split)
            or not isinstance(domain, str) or domain not in meta.environments):
        raise ValueError(f"trial {index}: invalid schema, identity, split, or domain")
    disp, valid, reward, axes = trial.get("disposition"), trial.get("reward_valid"), trial.get("reward"), trial.get("axes")
    expected = {"abstain": (False, None), "verified_success": (True, 1.0), "verified_failure": (True, 0.0)}.get(str(disp))
    if (expected is None or type(valid) is not bool or type(reward) is bool or (valid, reward) != expected
            or (disp == "abstain" and (trial.get("defect_owner") is None or axes is not None))
            or (disp != "abstain" and not isinstance(axes, dict))):
        raise ValueError(f"trial {index}: inconsistent causal attribution ({disp!r}, {valid!r}, {reward!r})")
    prov = trial.get("provenance")
    ws = prov.get("workspace_digest") if isinstance(prov, dict) else None
    if (not isinstance(prov, dict) or not isinstance(trial.get("ledger"), list)
            or not all(isinstance(prov.get(k), str) and HEX64_RE.fullmatch(prov[k])
                       for k in ("env_digest", "seed_digest", "system_prompt_digest"))
            or (ws is not None and (not isinstance(ws, str) or not HEX64_RE.fullmatch(ws)))):
        raise ValueError(f"trial {index}: missing or invalid provenance digests or ledger")


def verify_run_bundle(run_dir: Path) -> SHA256Digest:
    reject_symlink(run_dir, "root")
    return verify_sha256_manifest(run_dir.resolve(), _MANIFEST_FILES)


def load_run_bundle(run_dir: Path) -> LoadedRunBundle:
    digest = verify_run_bundle(run_dir)
    root = run_dir.resolve()
    meta = parse_run_toml(root / _RUN_TOML)
    trials: list[JSONObject] = []
    seen_ids: set[str] = set()
    scored = abstained = 0
    for idx, line in enumerate((root / _TRIALS_JSONL).read_bytes().splitlines()):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"trial {idx}: expected JSON object")
        _validate_trial_row(row, idx, meta)
        tid = cast(str, row["trial_id"])
        if tid in seen_ids:
            raise ValueError(f"duplicate trial_id: {tid!r}")
        seen_ids.add(tid)
        abstained += int(row["disposition"] == "abstain")
        scored += int(row["disposition"] != "abstain")
        trials.append(cast(JSONObject, row))
    if (len(trials), scored, abstained) != (meta.trial_count, meta.scored_count, meta.abstain_count):
        raise ValueError("RunBundle trial counts disagree with run.toml")
    return LoadedRunBundle(root, meta, digest, tuple(trials))


def write_run_bundle(out_dir: Path, meta: RunMeta, trials: Sequence[Mapping[str, Any]]) -> LoadedRunBundle:
    out_dir.mkdir(parents=True, exist_ok=True)
    scored = sum(1 for t in trials if t.get("disposition") != "abstain")
    sealed_meta = replace(meta, trial_count=len(trials), scored_count=scored, abstain_count=len(trials) - scored)
    seen: set[str] = set()
    payloads: list[bytes] = []
    for idx, trial in enumerate(trials):
        _validate_trial_row(trial, idx, sealed_meta)
        tid = cast(str, trial["trial_id"])
        if tid in seen:
            raise ValueError(f"duplicate trial_id: {tid!r}")
        seen.add(tid)
        payloads.append(episode_json(trial, canonical=True) + b"\n")
    atomic_write_bytes(out_dir / _TRIALS_JSONL, b"".join(payloads))
    atomic_write_bytes(out_dir / _RUN_TOML, render_run_toml(sealed_meta).encode("utf-8"))
    write_sha256_manifest(out_dir, _MANIFEST_FILES)
    return load_run_bundle(out_dir)


class RunBundleWriter:
    """Append-friendly, resumable RunBundle writer with atomic per-round sealing."""

    def __init__(self, out_dir: Path, meta: RunMeta, *, resume: bool = False) -> None:
        self._dir = out_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._trials_path = self._dir / _TRIALS_JSONL
        if resume and (self._dir / _RUN_TOML).is_file():
            existing = load_run_bundle(self._dir)
            if ((existing.meta.taskset_kind, existing.meta.taskset_digest, existing.meta.split, dict(existing.meta.environments))
                    != (meta.taskset_kind, meta.taskset_digest, meta.split, dict(meta.environments))):
                raise ValueError("cannot resume RunBundle with mismatched taskset/environment provenance")
            self._meta = existing.meta
        else:
            self._meta = replace(meta, trial_count=0, scored_count=0, abstain_count=0)
            self._trials_path.write_bytes(b"")

    @property
    def next_index(self) -> int:
        return self._meta.trial_count

    def append_trial(self, trial: Mapping[str, Any]) -> None:
        is_abstain = trial.get("disposition") == "abstain"
        candidate = replace(self._meta, trial_count=self._meta.trial_count + 1,
                            scored_count=self._meta.scored_count + int(not is_abstain),
                            abstain_count=self._meta.abstain_count + int(is_abstain))
        _validate_trial_row(trial, self._meta.trial_count, candidate)
        with self._trials_path.open("ab") as handle:
            handle.write(episode_json(trial, canonical=True) + b"\n")
        self._meta = candidate

    def append_episode(self, record: EpisodeRecord, *, split: TrialSplit, env_digest: SHA256Digest,
                       seed_digest: SHA256Digest, workspace_digest: SHA256Digest | None = None) -> JSONObject:
        trial = trial_from_episode(record, trial_index=self._meta.trial_count, split=split,
                                   env_digest=env_digest, seed_digest=seed_digest, workspace_digest=workspace_digest)
        self.append_trial(trial)
        return trial

    def seal(self) -> LoadedRunBundle:
        atomic_write_bytes(self._dir / _RUN_TOML, render_run_toml(self._meta).encode("utf-8"))
        write_sha256_manifest(self._dir, _MANIFEST_FILES)
        return load_run_bundle(self._dir)


def merge_run_bundles(sources: Sequence[Path], out_dir: Path, *, taskset_digest: SHA256Digest,
                      split: RunSplit, run_kind: RunKind) -> LoadedRunBundle:
    """Merge multi-domain RunBundles cleanly, rebinding taskset_digest and re-indexing trials."""
    if not sources:
        raise ValueError("merge_run_bundles requires at least one source RunBundle")
    loaded = [load_run_bundle(src) for src in sources]
    first = loaded[0].meta
    envs: dict[str, RunEnvironment] = {}
    merged: list[JSONObject] = []
    for bundle in loaded:
        if bundle.meta.taskset_kind != first.taskset_kind:
            raise ValueError("cannot merge RunBundles with differing taskset_kind")
        for domain, env in bundle.meta.environments.items():
            if domain in envs and envs[domain] != env:
                raise ValueError(f"conflicting environment provenance for {domain!r}")
            envs[domain] = env
        for trial in bundle.trials:
            idx = len(merged)
            merged.append(cast(JSONObject, {**trial, "trial_index": idx, "trial_id": f"t{idx:06d}-{str(trial['episode_id'])[:16]}"}))
    scored = sum(1 for t in merged if t["disposition"] != "abstain")
    meta = replace(first, run_kind=run_kind, split=split, taskset_digest=taskset_digest, environments=envs,
                   trial_count=len(merged), scored_count=scored, abstain_count=len(merged) - scored, source_run_digest=None)
    return write_run_bundle(out_dir, meta, merged)
