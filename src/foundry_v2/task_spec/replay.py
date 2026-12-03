"""Public witness replay and pruning on isolated copies of the effective seed."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from os.path import relpath
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, TypedDict

from foundry_v2 import snapshot
from foundry_v2.env_gen.loader import LoadedEnvironment, episode_workspace, file_sha256
from foundry_v2.episodes import EpisodeRecord, TurnCall, restore_raw_text
from foundry_v2.proxy import LedgerEntry
from foundry_v2.runner import DriverCall, DriverDecision, PolicyDriver, ScriptedDriver, run_episode
from foundry_v2.snapshot import RowChange, WorkspaceChange
from foundry_v2.task_spec.state import rows
from foundry_v2.types import JSONObject, JSONValue, ToolObservation, ValidatedEnvironment, json_equal
from foundry_v2.verifier import TaskSpec

__all__ = [
    "effective_seed_path", "effective_workspace_path", "leaked_internal_ids", "missing_provenance", "prune_witness", "replay_driver",
    "seed_id_values", "seed_override_relpath",
]

if TYPE_CHECKING:
    from foundry_v2.task_spec.blueprint import FactPath, TaskBlueprint
def validate_seed_relpath(path: str) -> str:
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path or Path(path).is_absolute() or PureWindowsPath(path).drive:
        raise ValueError("seed_override_relpath must be a portable bundle-relative path")
    return path
def seed_override_relpath(seed: Path, bundle_dir: Path) -> str:
    return validate_seed_relpath(Path(relpath(seed.resolve(), bundle_dir.resolve())).as_posix())
def effective_seed_path(bp: TaskBlueprint, loaded: LoadedEnvironment) -> Path:
    if bp.seed_override_path is None:
        return loaded.seed_db
    path = Path(bp.seed_override_path)
    # Versionless records may still contain a host-specific absolute path.
    return path if path.is_absolute() else (
        loaded.bundle_dir / validate_seed_relpath(bp.seed_override_path)
    ).resolve()

class ScenarioCall(TypedDict):
    tool_name: str
    arguments: JSONObject

type Reads = list[tuple[ScenarioCall, ToolObservation]]
def effective_workspace_path(seed: Path, loaded: LoadedEnvironment) -> Path | None:
    path = (seed if seed == loaded.seed_db else seed.resolve()).with_name("seed_workspace")
    return path if path.is_dir() or path.is_symlink() else None
def bundle_digest(loaded: LoadedEnvironment) -> str:
    return loaded.verify_bundle()

def identity_matches(seed: Path, loaded: LoadedEnvironment, identity: tuple[str, str, str | None]) -> bool:
    bundle, db, workspace = identity
    if bundle_digest(loaded) != bundle or file_sha256(seed) != db:
        return False
    ws = effective_workspace_path(seed, loaded)
    if workspace is None:
        return ws is None or seed.resolve() == loaded.seed_db
    return ws is not None and snapshot.workspace_digest(ws) == workspace
def seed_id_values(seed_db: Path, primary_keys: Mapping[str, tuple[str, ...]]) -> frozenset[str]:
    with closing(snapshot.open_readonly_sqlite(seed_db)) as conn:
        return frozenset(str(v) for t, ks in primary_keys.items()
                         for row in rows(conn, t, {}, ", ".join(map(snapshot.ident, ks)))
                         for v in row if type(v) in (int, float) or isinstance(v, str) and len(v) >= 2)
def replay_writes(
    loaded: LoadedEnvironment, seed: Path, start: JSONObject | None, ledger: Sequence[LedgerEntry],
    probes: Callable[[LedgerEntry], Sequence[ScenarioCall]] | None = None,
) -> Generator[tuple[LedgerEntry, tuple[RowChange, ...], Reads, Reads]]:
    """Re-run logical writes at their commit positions and sample reads on both sides."""
    with TemporaryDirectory(prefix="foundry-write-proof-") as temp:
        db, prior = Path(temp) / "work.db", Path(temp) / "before.db"
        with closing(ValidatedEnvironment(loaded.env_factory(db, seed_override=seed))) as env:
            env.reset(start)
            for entry in ledger:
                if not entry.commit_recorded:
                    continue
                calls = probes(entry) if probes else ()
                before = [(c, env.invoke(c["tool_name"], c["arguments"])) for c in calls]
                snapshot.backup_sqlite(db, prior)
                if not env.invoke(entry.tool_name, entry.arguments)["ok"]:
                    raise ValueError(f"committed write could not be replayed: {entry.tool_name}")
                changes = snapshot.diff_sqlite(prior, db, loaded.primary_keys)
                after = [(c, env.invoke(c["tool_name"], c["arguments"])) for c in calls]
                yield entry, changes, before, after
def replay_decision(turn: Mapping[str, Any]) -> DriverDecision:
    calls = tuple(DriverCall(call["call_id"], call["tool_name"], raw if (raw := restore_raw_text(call, "raw_arguments"))
                             is not None else call["arguments"])
                  for call in turn["calls"])
    text = restore_raw_text(turn, "raw_text")
    return DriverDecision(calls, None if calls else text, turn["prompt_tokens"], turn["completion_tokens"],
                          assistant_text=text if calls else None)
def replay_driver(witness: EpisodeRecord | Mapping[str, Any]) -> ScriptedDriver:
    public: Mapping[str, Any] = witness.to_public_view() if isinstance(witness, EpisodeRecord) else witness
    return ScriptedDriver([replay_decision(turn) for turn in public["turns"]], max_turns=public["policy"]["max_turns"])
def run_witness(
    task: TaskSpec, loaded: LoadedEnvironment, driver: PolicyDriver, seed: Path, final: Path, *,
    policy_doc: str = "", ledger: list[LedgerEntry] | None = None,
    include_outcomes: bool = False, system_prompt: str | None = None,
) -> EpisodeRecord:
    if task.environment_identity is not None and not identity_matches(seed, loaded, task.environment_identity):
        raise ValueError("bundle, effective seed or workspace differs from the compiled task")
    workspace = effective_workspace_path(seed, loaded)
    return run_episode(
        env=loaded.env_factory(final, seed_override=seed), write_tools=loaded.write_tools, task=task, driver=driver,
        seed_db=seed, final_db=final, primary_keys=loaded.primary_keys, policy_doc=policy_doc, ledger_sink=ledger,
        seed_workspace=workspace, final_workspace=episode_workspace(final) if workspace else None,
        include_outcomes=include_outcomes, system_prompt=system_prompt,
    )

def prune_witness(
    task: TaskSpec, loaded: LoadedEnvironment, witness: EpisodeRecord, *,
    seed: Path | None = None, protected_read: Callable[[TurnCall], bool] | None = None,
    strict_public_closure: bool = False, make_driver: Callable[[EpisodeRecord], PolicyDriver] = replay_driver,
    effects_key: Callable[[tuple[RowChange, ...], tuple[WorkspaceChange, ...]], object] = lambda sql, ws: (sql, ws),
) -> EpisodeRecord:
    """Keep verification, durable effects and operand provenance while deleting calls."""
    seed = seed if seed is not None else loaded.seed_db
    workspace = effective_workspace_path(seed, loaded)
    seed_ids = seed_id_values(seed, loaded.primary_keys) if strict_public_closure else frozenset()

    def replay(trace: EpisodeRecord) -> tuple[EpisodeRecord, tuple[RowChange, ...], tuple[WorkspaceChange, ...]] | None:
        with TemporaryDirectory(prefix="foundry-prune-") as tmp:
            db = Path(tmp) / "replay.db"
            record = run_witness(task, loaded, make_driver(trace), seed, db, system_prompt=witness.system_prompt)
            if record.reward != 1.0 or missing_provenance(
                    record, loaded.write_tools, strict_public_closure=strict_public_closure, seed_ids=seed_ids):
                return None
            return (record, snapshot.diff_sqlite(seed, db, loaded.primary_keys),
                    snapshot.diff_workspace(workspace, episode_workspace(db)) if workspace else ())

    baseline = replay(witness)
    if baseline is None:
        raise ValueError("witness must pass verification and public operand provenance before pruning")
    best, sql, files = baseline
    while True:
        for i, j in ((i, j) for i, turn in enumerate(best.turns) for j in range(len(turn.calls))):
            turn, call = best.turns[i], best.turns[i].calls[j]
            if protected_read and call.tool_name not in loaded.write_tools and protected_read(call):
                continue
            calls = (*turn.calls[:j], *turn.calls[j + 1:])
            replacement = (replace(turn, calls=calls),) if calls else ()
            trial = replay(replace(best, turns=(*best.turns[:i], *replacement, *best.turns[i + 1:])))
            if trial is not None and effects_key(trial[1], trial[2]) == effects_key(sql, files):
                best = trial[0]
                break
        else:
            return best

def _leaves(value: JSONValue, path: FactPath = ()) -> Iterator[tuple[FactPath, JSONValue]]:
    if isinstance(value, dict):
        for name, field in value.items():
            yield from _leaves(field, (*path, name))
    elif isinstance(value, list):
        for index, field in enumerate(value):
            yield from _leaves(field, (*path, index))
    else:
        yield path, value
def _looks_like_id(key: str, value: str) -> bool:
    return len(value) >= 4 and (key.endswith(("_id", "_ids", "_key", "_code")) or key in {"id", "pk", "key"}
        or (key not in {"body", "note", "reason", "comment", "message", "description"}
            and re.fullmatch(r"[A-Za-z][\w]*[-_][\w-]*\d[\w-]*", value) is not None))
def _visible(token: str, text: str) -> bool:
    if re.fullmatch(r"-?\d+", token):
        return re.search(rf"(?<![\w+-])(?<!\d\.){re.escape(token)}(?![\w-]|\.\d)", text) is not None
    return bool(token) and re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", text) is not None

_NUMBER = re.compile(r"(?<![\w+-])-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\w-]|\.\d)")

def _public_value(value: JSONValue, sources: Sequence[JSONValue]) -> bool:
    for source in sources:
        if json_equal(source, value):
            return True
        if isinstance(source, str):
            if type(value) in (int, float):
                if any(json_equal(json.loads(m[0]), value) for m in _NUMBER.finditer(source) if len(m[0]) < 4300):
                    return True
            elif _visible(value if isinstance(value, str) else json.dumps(value), source):
                return True
    return False

def leaked_internal_ids(instruction: str, seed_db: Path, primary_keys: Mapping[str, tuple[str, ...]]) -> set[str]:
    return {value for value in seed_id_values(seed_db, primary_keys) if _visible(value, instruction)}
def missing_provenance(episode: EpisodeRecord, write_tools: frozenset[str], *,
                       strict_public_closure: bool = False, seed_ids: frozenset[str] = frozenset()) -> set[str]:
    sources = [v for _, v in _leaves(episode.reset_observation)]
    context = (episode.instruction, episode.system_prompt)
    visible = "\n".join((*context, json.dumps(episode.reset_observation)))
    unknown: set[str] = set()
    for turn in episode.turns:
        for call in turn.calls:
            for path, value in _leaves(call.arguments):
                token = value if isinstance(value, str) else json.dumps(value)
                if strict_public_closure:
                    if not _public_value(value, sources) and (token in seed_ids or not _public_value(value, context)):
                        unknown.add(token)
                elif isinstance(value, str) and call.tool_name in write_tools:
                    key = next((part for part in reversed(path) if isinstance(part, str)), "")
                    if _looks_like_id(key, value) and not _visible(value, visible):
                        unknown.add(value)
        if strict_public_closure:
            sources.extend(v for call in turn.calls if call.observation["ok"]
                           for _, v in _leaves(call.observation["data"]))
        else:
            visible += "\n" + json.dumps([call.observation for call in turn.calls], ensure_ascii=False)
    return unknown
