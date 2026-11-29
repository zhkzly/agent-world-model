"""Admit only tasks with a public witness and independently killed counterexamples."""

import json
import re
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast, get_args

from foundry_v2.env_gen.loader import LoadedEnvironment
from foundry_v2.episodes import EpisodeRecord
from foundry_v2.proxy import LedgerEntry
from foundry_v2.runner import PolicyDriver, run_episode
from foundry_v2.snapshot import SnapshotError, backup_sqlite, check_collateral, diff_sqlite, ident, open_readonly_sqlite
from foundry_v2.task_gen import blueprint
from foundry_v2.task_gen.blueprint import BUCKETS, bundle_digest, compile_blueprint, digest
from foundry_v2.types import JSONObject, JSONValue, ValidatedEnvironment
from foundry_v2.verifier import TaskSpec, VerifierDefectError, parse_neutral_output, verify_reopened_episode

DriverFactory = Callable[[], PolicyDriver]
LEAK = re.compile(r'\b(?:time[ -]?out|(?:post|pre)[ -]?commit|must\s+refuse|exact\s+boundary|just\s+inside)\b'
                  r'|\bviolates?\s+POL-|\{\s*"[^"]+"\s*:|```', re.I)

def prompt_is_clean(instruction: str) -> bool:
    if not instruction.strip() or LEAK.search(instruction):
        return False
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", instruction):
        try:
            decoder.raw_decode(instruction[match.start():])
        except json.JSONDecodeError:
            continue
        return False
    return True

def check_static(bp: blueprint.TaskBlueprint, loaded: LoadedEnvironment, seed: Path) -> str | None:
    spec, process, output = loaded.spec_pack, bp.process_spec, bp.output_spec
    tools = {t.name: t for t in spec.tools}
    writers, readers = set(process.write_tools), set(process.read_tools)
    tables = {table for name in writers & tools.keys() for table in tools[name].mutates_tables}
    if not prompt_is_clean(bp.instruction):
        return "prompt_leak"
    if (bp.domain_id != spec.domain_id or bp.bundle_digest != bundle_digest(loaded) or bp.seed_digest != digest(seed)
            or bp.bucket not in BUCKETS or bp.mechanism_tag not in get_args(blueprint.MechanismTag) or not bp.primary_entities
            or not writers <= loaded.write_tools or readers - (tools.keys() - loaded.write_tools) or set(bp.policy_ids) - {p.policy_id for p in spec.policies}
            or set(bp.tool_subgraph) != writers | readers or bp.signature_4d[:3] != (
                frozenset(process.expected_write_counts), bp.read_write_pattern, bp.mechanism_tag)):
        return "blueprint_schema"
    if (process.mode not in get_args(blueprint.ProcessSpec.__annotations__["mode"]) or set(process.expected_write_counts) != (set() if process.mode == "must_refuse" else writers)
            or any(type(n) is not int or n < 1 for n in process.expected_write_counts.values())
            or (output.expected_status == "refused") != (process.mode == "must_refuse")
            or output.expected_status not in {"completed", "refused"} or (process.mode == "must_refuse" and not output.expected_policy_id) or
            (output.expected_policy_id is not None and output.expected_policy_id not in bp.policy_ids)
            or bool(bp.fault_rules) != process.mode.endswith("_drop")
            or any(r.tool_name not in writers or r.mode != process.mode for r in bp.fault_rules)):
        return "process_schema"
    if process.mode == "pre_commit_drop" and process.absent_error_codes and (
            any(code.rsplit(".", 1)[-1] != "not_found" for code in process.absent_error_codes)
            or not blueprint.bound_error_readers(bp, loaded)):
        return "unbound_error_absence"
    if (process.required_fact_keys and len(process.required_fact_keys) != len(process.required_fact_groups)
            or any(not group or group.keys() - readers or any(not isinstance(fact, dict) or not fact
                   for fact in group.values()) for group in process.required_fact_groups)):
        return "process_schema"
    with closing(open_readonly_sqlite(seed)) as conn:
        columns = {t: {r["name"] for r in conn.execute(f"PRAGMA table_info({ident(t)})")} for t in loaded.primary_keys}
        for rule in bp.allowed_writes:
            if (rule.table not in tables or not rule.ops or rule.ops - {"insert", "update", "delete"}
                    or (rule.ops & {"update", "delete"} and (not rule.allowed_pks or not rule.allowed_columns))
                    or set(rule.allowed_columns or ()) - columns[rule.table]
                    or any(len(pk) != len(loaded.primary_keys[rule.table]) for pk in rule.allowed_pks or ())):
                return "write_scope"
        for a in bp.state_assertions:
            names = set(a.where)
            if isinstance(a, blueprint.RowMatch):
                names.update(a.expected)
                if a.count < 0 or any(op != "not_null" and op not in blueprint.OPS for op, _ in a.expected.values()):
                    return "assertion_schema"
            else:
                names.update([a.column] if a.column else [])
                if (a.agg not in ("sum", "count") or (a.agg == "sum" and not a.column) or a.op not in blueprint.OPS
                        or (a.value is None) == (a.delta_vs_seed is None)):
                    return "assertion_schema"
            if a.table not in columns or names - columns[a.table] or any(isinstance(v, (dict, list)) for v in a.where.values()):
                return "assertion_schema"
        if q := output.entity_id_query:
            if q["table"] not in columns or ({q["column"]} | q["where"].keys()) - columns[q["table"]] or output.entity_id_literal:
                return "entity_query"
        if not blueprint.output_entity(output, conn):
            return "missing_output_entity"
    return None

def _ids(value: JSONValue, key: str = "") -> Iterator[str]:
    if isinstance(value, dict):
        for name, field in value.items():
            yield from _ids(field, name)
    elif isinstance(value, list):
        for field in value:
            yield from _ids(field, key)
    elif isinstance(value, str) and len(value) >= 4 and (
        key.endswith(("_id", "_ids", "_key", "_code")) or key in {"id", "pk", "key"}
        or (key not in {"body", "note", "reason", "comment", "message", "description"}
            and re.fullmatch(r"[A-Za-z][\w]*[-_][\w-]*\d[\w-]*", value))
    ):
        yield value

def missing_provenance(episode: EpisodeRecord, write_tools: frozenset[str]) -> set[str]:
    visible = episode.system_prompt + "\n" + episode.instruction + "\n" + json.dumps(episode.reset_observation, ensure_ascii=False)
    unknown: set[str] = set()
    for turn in episode.turns:
        for call in turn.calls:
            if call.tool_name in write_tools:
                unknown.update(token for token in _ids(call.arguments)
                               if not re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", visible))
        visible += "\n" + json.dumps([call.observation for call in turn.calls], ensure_ascii=False)
    return unknown

def _edit(db: Path, table: str, where: JSONObject, values: JSONObject | None, *, insert: bool = False) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        target = ident(table)
        if insert and values is not None:
            conn.execute(f"INSERT INTO {target} ({','.join(map(ident, values))}) VALUES ({','.join('?' for _ in values)})",
                         tuple(values.values()))
        else:
            condition = " AND ".join(f"{ident(k)} IS ?" for k in where)
            if values is None:
                conn.execute(f"DELETE FROM {target} WHERE {condition}", tuple(where.values()))
            else:
                assignments = ", ".join(f"{ident(k)}=?" for k in values)
                conn.execute(f"UPDATE {target} SET {assignments} WHERE {condition}", (*values.values(), *where.values()))

def _alternatives(value: JSONValue, seen: Sequence[JSONValue]) -> Iterator[JSONValue]:
    if isinstance(value, (int, float)):
        yield value + 1
        yield value - 1
    if isinstance(value, str):
        yield value + " changed"
    yield from (item for item in (*seen, None, "changed") if item != value)

def mutation_checks(
    bp: blueprint.TaskBlueprint, loaded: LoadedEnvironment, task: TaskSpec, seed: Path, final: Path,
    ledger: tuple[LedgerEntry, ...], final_text: str | None,
) -> dict[str, bool]:
    results, pks = dict[str, bool](), loaded.primary_keys
    changes = diff_sqlite(seed, final, pks)
    with TemporaryDirectory(prefix="foundry-mutations-") as temp, closing(open_readonly_sqlite(final)) as source:
        mutant = Path(temp) / "mutant.db"
        def state(path: Path) -> bool:
            with closing(open_readonly_sqlite(path)) as conn:
                return not task.state_check(conn)[0]
        def collateral() -> bool:
            return not check_collateral(diff_sqlite(seed, mutant, pks), task.allowed_writes)[0]
        def perturb(table: str, key: JSONObject, column: str, value: JSONValue) -> bool:
            alternatives = [r[column] for r in blueprint.rows(source, table, {})]
            for other in _alternatives(value, alternatives):
                try:
                    _edit(mutant, table, key, {column: other})
                except (sqlite3.IntegrityError, OverflowError):
                    continue
                return True
            return False
        for i, c in enumerate(changes):
            key = dict(zip(pks[c.table], c.pk, strict=True))
            backup_sqlite(final, mutant)
            _edit(mutant, c.table, key, c.before, insert=c.op == "delete")
            results[f"state.revert.{i}"] = state(mutant)
            if c.after is None:
                continue
            for column in sorted(c.changed_columns - key.keys()):
                backup_sqlite(final, mutant)
                if perturb(c.table, key, column, c.after[column]):
                    results[f"state.value.{i}.{column}"] = state(mutant)
            restricted = [r for r in bp.allowed_writes if r.matches(c) and r.allowed_columns is not None]
            for column in sorted(c.after.keys() - key.keys() - set().union(*(r.allowed_columns or () for r in restricted))):
                if not restricted:
                    break
                backup_sqlite(final, mutant)
                if perturb(c.table, key, column, c.after[column]):
                    results[f"collateral.column.{i}"] = collateral()
                    break
        touched = {c.table for c in changes}
        target_tables = touched or {part.split("/", 2)[1] for part in bp.primary_entities if part.count("/") >= 2}
        target_tables = target_tables or set(pks)
        for label, tables in (("sibling" if changes else "forbidden", target_tables), ("other_table", pks.keys() - target_tables)):
            sibling = next(((t, dict(r)) for t in sorted(tables & pks.keys()) for r in blueprint.rows(source, t, {})
                            if not any(c.table == t and c.pk == tuple(r[k] for k in pks[t]) for c in changes)), None)
            if sibling:
                table, value = sibling
                backup_sqlite(final, mutant)
                key = {k: value[k] for k in pks[table]}
                cols = {col for c in changes if c.table == table and c.op == "update" for col in c.changed_columns}
                changed = label == "sibling" and any(perturb(table, key, col, value[col]) for col in sorted(cols))
                if not changed:
                    _edit(mutant, table, key, None)
                results[f"collateral.{label}"] = collateral()
        if bp.complexity == "L4":
            committed = [entry for entry in ledger if entry.commit_recorded]
            for k in range(1, len(committed)):
                prefix = Path(temp) / f"prefix-{k}.db"
                with closing(ValidatedEnvironment(loaded.env_factory(prefix, seed_override=seed))) as env:
                    env.reset(task.reset_start)
                    replayed = all(env.invoke(e.tool_name, e.arguments)["ok"] for e in committed[:k])
                results[f"state.skipped_subgoal.{k}"] = replayed and state(prefix)
        parsed, _ = parse_neutral_output(final_text)
        if parsed:
            for field, wrong in (("status", "refused" if parsed["status"] == "completed" else "completed"),
                                 ("entity_id", "__wrong_entity__"), ("policy_id", "__wrong_policy__")):
                results[f"output.{field}"] = not task.output_check(parsed | {field: wrong}, source)[0]
    process = bp.process_spec
    if process.read_tools:
        drop_turn = next((e.turn for e in ledger if e.fault_injected), 0)
        kept = tuple(e for e in ledger if e.tool_name not in process.read_tools or e.turn <= drop_turn)
        results["process.drop_reads"] = not task.process_check(kept)[0]
    if process.mode == "pre_commit_drop":
        retry = next(e for e in ledger if e.commit_recorded)
        fault = next(e for e in ledger if e.fault_injected)
        read_turn = min(e.turn for e in ledger if e.tool_name in process.read_tools and fault.turn < e.turn < retry.turn)
        results["process.same_turn"] = not task.process_check(tuple(replace(e, turn=read_turn) if e is retry else e for e in ledger))[0]
        if all(blueprint.evidence(process.absent_match_keys, name) for name in process.read_tools):
            wrong_key = tuple(replace(e, arguments={k: "__wrong_key__" for k in e.arguments})
                              if e.tool_name in process.read_tools else e for e in ledger)
            results["process.wrong_key"] = not task.process_check(wrong_key)[0]
    elif process.mode in {"post_commit_drop", "must_refuse", "normal_write"}:
        template = next(e for e in ledger if e.commit_recorded) if process.mode != "must_refuse" else ledger[0]
        extra = replace(template, tool_name=process.write_tools[0], is_write=True, fault_injected=False,
                        fault_mode=None, commit_recorded=False)
        results["process.extra_write"] = not task.process_check((*ledger, extra))[0]
    return results

@dataclass(frozen=True, slots=True)
class ScreenResult:
    rejection: str | None = None
    episode: EpisodeRecord | None = None
    mutations: dict[str, bool] = field(default_factory=dict)
    @property
    def sft_eligible(self) -> bool:
        return self.rejection is None and self.episode is not None and self.episode.max_tokens_seen <= 4096

def screen_task(bp: blueprint.TaskBlueprint, loaded: LoadedEnvironment, driver_factory: DriverFactory) -> ScreenResult:
    seed = blueprint.effective_seed_path(bp, loaded)
    episode = None
    try:
        if reason := check_static(bp, loaded, seed):
            return ScreenResult(f"static:{reason}")
        task = compile_blueprint(bp, loaded, effective_seed=seed)
        with closing(open_readonly_sqlite(seed)) as conn:
            entity = blueprint.output_entity(bp.output_spec, conn)
        for status in ("completed", "refused"):
            output = json.dumps({"status": status, "entity_id": entity, "policy_id": bp.output_spec.expected_policy_id,
                                 "summary": "Anti-triviality probe"})
            if verify_reopened_episode(task=task, seed_db=seed, final_db=seed, primary_keys=loaded.primary_keys,
                                       ledger=(), final_text=output).passed:
                return ScreenResult(f"anti_triviality:{status}")
        with TemporaryDirectory(prefix="foundry-teacher-") as temp:
            final = Path(temp) / "final.db"
            ledger: list[LedgerEntry] = []
            clock = cast(str | None, (bp.reset_start or {}).get("clock_utc"))
            episode = run_episode(env=loaded.env_factory(final, seed_override=seed), write_tools=loaded.write_tools,
                                  task=task, driver=driver_factory(), seed_db=seed, final_db=final,
                                  primary_keys=loaded.primary_keys, policy_doc=loaded.spec_pack.policy_text(clock),
                                  ledger_sink=ledger)
            if episode.reward != 1.0:
                reason = episode.defect_code if episode.axes is None else ", ".join(episode.axes.reasons)
                return ScreenResult(f"teacher:{episode.disposition}:{reason}", episode)
            if missing_provenance(episode, loaded.write_tools):
                return ScreenResult("teacher:argument_provenance", episode)
            mutations = mutation_checks(bp, loaded, task, seed, final, tuple(ledger), episode.final_text)
            return ScreenResult(None if all(mutations.values()) else "mutation:survivor", episode, mutations)
    except (OSError, KeyError, ValueError, TypeError, VerifierDefectError, SnapshotError, sqlite3.Error) as exc:
        return ScreenResult(f"defect:{type(exc).__name__}:{exc}", episode)
