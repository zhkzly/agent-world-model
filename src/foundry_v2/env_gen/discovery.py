"""Capability-driven public lookup evidence and counterfactual seed replays."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path, PurePosixPath
from typing import Any, cast

from foundry_v2.env_gen.loader import LoadedEnvironment, WorkspaceCapability, mount_env_package
from foundry_v2.env_gen.qualify import (
    check_state_delta,
    copy_runtime,
    require_gate,
    sample_tool_arguments,
    snapshot_episode,
)
from foundry_v2.snapshot import ident, open_readonly_sqlite
from foundry_v2.spec_pack import ToolContract
from foundry_v2.types import JSONObject, ValidatedEnvironment

_HIDDEN_NAME = "Quinn Mercer"


def _ids(db: sqlite3.Connection, loaded: LoadedEnvironment) -> dict[str, set[str]]:
    columns = {table: set(keys) for table, keys in loaded.primary_keys.items()}
    for table in columns:
        for parent, source, target, seq in db.execute('SELECT "table", "from", "to", seq FROM pragma_foreign_key_list(?)', (table,)):
            columns[table].add(source)
            columns[parent].add(target or loaded.primary_keys[parent][seq])
    return columns


def _facts(value: Any, context: JSONObject) -> Iterator[JSONObject]:
    if isinstance(value, dict):
        record = {**context, **{k: v for k, v in value.items() if not isinstance(v, (dict, list))}}
        yield record
        for child in value.values():
            yield from _facts(child, record)
    elif isinstance(value, list):
        for child in value:
            yield from _facts(child, context)


def _seed_catalog(loaded: LoadedEnvironment) -> tuple[Any, ...]:
    ids: dict[str, set[Any]] = {}
    natural: list[JSONObject] = [{}]
    coarse: dict[str, set[str]] = {}
    relations = []
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        columns = _ids(db, loaded)
        for entity in loaded.spec_pack.entities:
            names = columns[entity.table]
            table, keys = ident(entity.table), ", ".join(map(ident, entity.primary_key))
            rows = [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY {keys}")]
            relations.append((set(entity.primary_key), names, rows))
            for key in names:
                ids.setdefault(key, set()).update(row[key] for row in rows if row[key] is not None)
            tokens: Counter[str] = Counter()
            for row in rows[:64]:
                match = {key: row[key] for key in entity.natural_keys if row[key] is not None}
                natural.append(match)
                for value in match.values():
                    if isinstance(value, str):
                        words = {value, *re.findall(r"\b[\w-]{3,}\b", value.split("@")[0])} - {""}
                        tokens.update(words)
            if entity.natural_keys:
                coarse[entity.table] = {word for word, count in tokens.items() if count >= 2}
            if search_caps := [c for c in loaded.capabilities.entity_searches if c.table == entity.table]:
                ordered_words = sorted(tokens, key=lambda word: (-tokens[word], word))
                for cap in search_caps:
                    natural.extend({cap.query_arg: word} for word in ordered_words)
    return ids, natural, coarse, relations


def _schema_examples(value: Any) -> Iterator[Any]:
    if isinstance(value, dict) and "examples" in value:
        yield value["examples"]
    for child in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        yield from _schema_examples(child)


def _tool_candidates(
    tool: ToolContract, facts: list[JSONObject], loaded: LoadedEnvironment,
) -> dict[str, JSONObject]:
    schema: dict[str, Any] = tool.input_schema
    required, fields = set(schema.get("required", ())), schema.get("properties", {})
    ws_cap = loaded.capabilities.workspace
    extra_choices: list[JSONObject] = []
    if ws_cap and tool.name == ws_cap.list_tool and ws_cap.list_folder_arg:
        for folder in fields.get(ws_cap.list_folder_arg, {}).get("enum", ()):
            extra_choices.append({ws_cap.list_folder_arg: folder})
    candidates = [{key: fact[key] for key in required} for fact in facts if required <= fact.keys()]
    if (search_cap := loaded.capabilities.search_for_tool(tool.name)) and search_cap.query_arg not in required:
        candidates.extend(
            {**{key: fact[key] for key in required}, search_cap.query_arg: fact[search_cap.query_arg]}
            for fact in facts if required <= fact.keys() and search_cap.query_arg in fact
        )
    return {json.dumps(args, sort_keys=True): args for args in (*extra_choices, *candidates)}


def _discover(loaded: LoadedEnvironment, env: ValidatedEnvironment, reset: Any) -> dict[str, Any]:
    ids, facts, coarse, relations = _seed_catalog(loaded)
    tools = loaded.spec_pack.tools
    caps = loaded.capabilities
    ws_cap = caps.workspace
    seed_ids = set().union(*ids.values())
    seeds = "|".join(re.escape(str(value)) for value in sorted(seed_ids, key=str) if str(value))
    leaks = re.compile(rf"(?<![\w-])(?:{seeds})(?![\w-])") if seeds else re.compile(r"(?!)")
    require_gate(not leaks.search(json.dumps(reset, ensure_ascii=False)), "reset leaked seeded PK/FK identifiers")
    for name, example_schema in [(e["name"], e["input_schema"]) for e in env.tools()] + [(t.name, t.input_schema) for t in tools]:
        for node in _schema_examples(example_schema):
            require_gate(not leaks.search(json.dumps(node, ensure_ascii=False)), f"{name}: examples leak seeded PK/FK identifiers")
    facts = [{k: v for k, v in fact.items() if v not in seed_ids} for fact in facts]
    initial = len(facts)
    reads, seen, ambiguous, probes = [], set(), 0, 0
    for depth in range(1, 5):
        frontier: list[JSONObject] = []
        for tool in (t for t in tools if not t.is_write):
            choices = _tool_candidates(tool, facts, loaded)
            search_cap = caps.search_for_tool(tool.name)
            for key in [k for k in choices if (tool.name, k) not in seen][:48]:
                seen.add((tool.name, key))
                args = choices[key]
                result = env.invoke(tool.name, args)
                records = list(_facts(result["data"], args))
                if search_cap and args.get(search_cap.query_arg) in coarse.get(search_cap.table, ()):
                    probes += 1
                    pk = loaded.primary_keys[search_cap.table][0]
                    ambiguous += len({r[pk] for r in records if isinstance(r.get(pk), (str, int)) and r[pk] in ids[pk]}) >= 2
                if result["ok"]:
                    reads.append({"depth": depth, "tool": tool.name, "arguments": args, "data": result["data"]})
                    if ws_cap and tool.name == ws_cap.list_tool and ws_cap.path_field != ws_cap.path_arg:
                        records = [
                            {**r, ws_cap.path_arg: r[ws_cap.path_field]} if ws_cap.path_field in r else r
                            for r in records
                        ]
                    frontier.extend(records)
        facts.extend(frontier)
    if any(bool(coarse.get(cap.table)) for cap in caps.entity_searches):
        require_gate(probes > 0 and 2 * ambiguous >= probes,
                     f"natural-key distractor ambiguity is {ambiguous}/{probes}; need at least half")
    writes = {}
    for tool in (t for t in tools if t.is_write):
        keys = set(cast(list[str], tool.input_schema.get("required", []))) & ids.keys()
        for fact in facts[initial:] if keys else [{}]:
            witness = {key: fact[key] for key in keys if isinstance(fact.get(key), (str, int)) and fact[key] in ids[key]}
            if witness.keys() == keys and all(
                any(all(row[key] == witness[key] for key in columns & keys) for row in rows)
                for pk, columns, rows in relations if pk <= keys and columns & keys != pk
            ):
                writes[tool.name] = witness
                break
        require_gate(tool.name in writes, f"{tool.name}: required IDs {sorted(keys)} are not jointly reachable through public reads")
    return {"reads": reads, "writes": writes, "ambiguous_probes": ambiguous, "natural_search_probes": probes}


def _verify_workspace_writes(
    loaded: LoadedEnvironment, env: ValidatedEnvironment, graph: dict[str, Any],
    work: Path, before: Path, ws_cap: WorkspaceCapability,
) -> None:
    listed = {
        fact[ws_cap.path_field]: edge["arguments"]
        for edge in graph["reads"]
        if edge["tool"] == ws_cap.list_tool
        for fact in _facts(edge["data"], {})
        if isinstance(fact.get(ws_cap.path_field), str)
    }
    readable = (
        edge["arguments"][ws_cap.path_arg]
        for edge in graph["reads"]
        if edge["tool"] == ws_cap.read_tool and ws_cap.path_arg in edge["arguments"]
    )
    readable_paths = list(readable)
    for tool in (t for t in loaded.spec_pack.tools if t.is_write and t.mutates_workspace_paths):
        path = next(
            (p for p in readable_paths if p in listed
             and any(PurePosixPath(p).is_relative_to(prefix) for prefix in tool.mutates_workspace_paths)),
            "",
        )
        require_gate(bool(path), f"{tool.name}: workspace path is not publicly listable and readable")
        args = {
            **sample_tool_arguments(tool, loaded.seed_db, loaded.spec_pack, loaded.capabilities)[0],
            **graph["writes"][tool.name],
            ws_cap.path_arg: path,
            ws_cap.content_arg: "Foundry public readback witness",
        }
        snapshot_episode(work, before)
        for bad in (f"{Path(path).parent}/../{path}", f"{path}.invalid", f"__outside__/{Path(path).name}"):
            result = env.invoke(tool.name, {**args, ws_cap.path_arg: bad})
            require_gate(not result["ok"], f"{tool.name}: allowed invalid workspace path")
            check_state_delta(loaded, before, work, tool.name)
        require_gate(env.invoke(tool.name, args)["ok"], f"{tool.name}: could not write publicly discovered workspace path")
        require_gate(check_state_delta(loaded, before, work, tool.name, tool), f"{tool.name}: workspace write had no effect")
        readback = env.invoke(ws_cap.read_tool, {ws_cap.path_arg: path})
        require_gate(
            readback["ok"] and any(f.get(ws_cap.content_field) == args[ws_cap.content_arg] for f in _facts(readback["data"], {})),
            f"{tool.name}: workspace readback does not show written content",
        )
        listed_back = env.invoke(ws_cap.list_tool, listed[path])["data"]
        require_gate(
            any(f.get(ws_cap.path_field) == path for f in _facts(listed_back, {})),
            f"{tool.name}: workspace listing does not show written path",
        )
        graph["writes"][tool.name][ws_cap.path_arg] = path
        env.reset()


def public_discovery(loaded: LoadedEnvironment, cwd: Path) -> dict[str, Any]:
    work, before = cwd / "work.db", cwd / "before.db"
    with closing(ValidatedEnvironment(loaded.env_factory(work))) as env:
        graph = _discover(loaded, env, env.reset())
        check_state_delta(loaded, loaded.seed_db, work, "public reads", seed=True)
        ws_writes = [t for t in loaded.spec_pack.tools if t.is_write and t.mutates_workspace_paths]
        if ws_writes:
            ws_cap = loaded.capabilities.workspace
            require_gate(ws_cap is not None, "workspace write tools require capabilities.workspace")
            assert ws_cap is not None
            _verify_workspace_writes(loaded, env, graph, work, before, ws_cap)
    return {"public_write_tool_count": len(graph["writes"]), "discovery_graph": graph}


def _unique_columns(db: sqlite3.Connection, table: str) -> tuple[set[str], set[str]]:
    in_unique: set[str] = set()
    single_unique: set[str] = set()
    for idx_name, is_unique in db.execute('SELECT name, "unique" FROM pragma_index_list(?)', (table,)).fetchall():
        if not is_unique:
            continue
        cols = [str(row[0]) for row in db.execute("SELECT name FROM pragma_index_info(?)", (idx_name,)).fetchall()]
        in_unique.update(cols)
        if len(cols) == 1:
            single_unique.add(cols[0])
    return in_unique, single_unique


def _synthetic_attr_values(column: str, sample: Any) -> tuple[Any, Any, Any]:
    if isinstance(sample, int) and not isinstance(sample, bool):
        return (sample + 1001, sample + 1002, sample + 1999)
    if isinstance(sample, float):
        return (round(sample + 1001.25, 2), round(sample + 1002.5, 2), round(sample + 1999.75, 2))
    if isinstance(sample, str) and "@" in sample:
        return ("quinn.mercer0@example.com", "quinn.mercer1@example.com", "quinn.mercer.changed@example.com")
    return (f"Synthetic-{column}-0", f"Synthetic-{column}-1", f"Synthetic-{column}-Changed")


def _rekey(
    loaded: LoadedEnvironment, reverse: bool,
) -> tuple[str, str, str, str, str, tuple[Any, Any, Any]] | None:
    twin = None
    with closing(sqlite3.connect(loaded.seed_db)) as db, db:
        for table, id_columns in _ids(db, loaded).items():
            in_unique, single_unique = _unique_columns(db, table)
            order = ", ".join(map(ident, loaded.primary_keys[table]))
            cursor = db.execute(f"SELECT * FROM {ident(table)} ORDER BY {order}")
            names = [column[0] for column in cursor.description]
            rows = [
                [("_foundry_rekeyed_" + hashlib.sha256(value.encode()).hexdigest()[:20] if isinstance(value, str)
                  else -value - 1) if key in id_columns and value is not None else value
                 for key, value in zip(names, row, strict=True)]
                for row in cursor
            ]
            cap = loaded.capabilities.search_for_table(table)
            keys = loaded.primary_keys[table]
            fields = (
                [c for c in cap.disambiguator_columns if c in names and c not in id_columns]
                if cap and cap.label_column in names and cap.label_column not in in_unique else []
            )
            if twin is None and cap is not None and len(keys) == 1 and fields and rows:
                key = keys[0]
                primary_field = fields[0]
                syn_map = {col: _synthetic_attr_values(col, rows[0][names.index(col)]) for col in fields}
                other_unique = single_unique - id_columns - {cap.label_column} - set(fields)
                for ucol in sorted(other_unique & set(names)):
                    syn_map[ucol] = _synthetic_attr_values(ucol, rows[0][names.index(ucol)])
                twin = (table, key, primary_field, cap.search_tool, cap.query_arg, syn_map[primary_field])
                for index in range(2):
                    extra = dict(zip(names, rows[0], strict=True))
                    extra[key] = f"_foundry_rekeyed_extra_{index}"
                    extra[cap.label_column] = _HIDDEN_NAME
                    for col, vals in syn_map.items():
                        extra[col] = vals[index]
                    rows.append([extra[col_name] for col_name in names])
            db.execute(f"DELETE FROM {ident(table)}")
            db.executemany(f"INSERT INTO {ident(table)} VALUES ({','.join('?' for _ in names)})", rows[::-1] if reverse else rows)
        require_gate(not db.execute("PRAGMA foreign_key_check").fetchone(), "rekeyed seed violates foreign keys")
    return twin


def hidden_sensitivity(loaded: LoadedEnvironment, cwd: Path) -> dict[str, Any]:
    clones, graphs = [], []
    twin = None
    for reverse in (False, True):
        directory = cwd / f"_foundry_rekeyed_{reverse}"
        copy_runtime(loaded.bundle_dir, directory)
        clone = mount_env_package(directory, loaded.spec_pack, verify_manifest=False)
        twin = _rekey(clone, reverse)
        clone = mount_env_package(directory, loaded.spec_pack, verify_manifest=False)
        clones.append(clone)
        with closing(ValidatedEnvironment(clone.env_factory(directory / "work.db"))) as env:
            graphs.append(_discover(clone, env, env.reset()))
            check_state_delta(clone, clone.seed_db, directory / "work.db", "rekeyed public reads", seed=True)
    require_gate(graphs[0] == graphs[1], "rekeyed public replay is not deterministic across shuffled SQL rows")
    left, right = clones
    changed_doc = "Foundry changed hidden workspace fact"
    ws_cap = loaded.capabilities.workspace
    path, original_doc = "", None
    if workspace := left.seed_workspace:
        require_gate(ws_cap is not None, "workspace seed requires workspace capabilities")
        assert ws_cap is not None
        doc = next((r for r in graphs[0]["reads"] if r["tool"] == ws_cap.read_tool), None)
        require_gate(doc is not None, "workspace read did not appear in discovery reads")
        assert doc is not None
        path = str(doc.get("arguments", {}).get(ws_cap.path_arg, ""))
        original_doc = next((f.get(ws_cap.content_field) for f in _facts(doc["data"], {}) if ws_cap.content_field in f), None)
        target = (workspace / path).resolve()
        require_gate(
            bool(path) and target.is_file() and target.is_relative_to(workspace.resolve()) and target.read_text() == original_doc,
            "workspace baseline did not read the seeded fact",
        )
        target.write_text(changed_doc)
    if twin:
        table, key, field, _, _, values = twin
        with closing(sqlite3.connect(right.seed_db)) as db, db:
            db.execute(f"UPDATE {ident(table)} SET {ident(field)}=? WHERE {ident(key)}='_foundry_rekeyed_extra_0'", (values[2],))
    for clone, variant, content in ((left, 0, changed_doc), (right, 2, original_doc)):
        clone = mount_env_package(clone.bundle_dir, loaded.spec_pack, verify_manifest=False)
        with closing(ValidatedEnvironment(clone.env_factory(clone.bundle_dir / "flip.db"))) as env:
            env.reset()
            if twin:
                _, key, field, search, parameter, values = twin
                data = env.invoke(search, {parameter: _HIDDEN_NAME})["data"]
                expected = {(f"_foundry_rekeyed_extra_{i}", values[v]) for i, v in enumerate((variant, 1))}
                require_gate(expected <= {(r.get(key), r.get(field)) for r in _facts(data, {})},
                             "public search is insensitive to distinguishing attributes on rekeyed same-name entities")
            if workspace and ws_cap is not None:
                data = env.invoke(ws_cap.read_tool, {ws_cap.path_arg: path})["data"]
                require_gate(any(r.get(ws_cap.content_field) == content for r in _facts(data, {})),
                             "workspace read is insensitive to an isolated document fact change")
    return {"rekeyed_deterministic": True, "attribute_sensitive": twin is not None, "workspace_sensitive": workspace is not None}
