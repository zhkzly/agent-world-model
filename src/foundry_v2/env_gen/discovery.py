"""Public lookup evidence and independent counterfactual seed replays."""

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

from foundry_v2.env_gen.loader import LoadedEnvironment, _mount
from foundry_v2.env_gen.qualify import _copy_runtime, _delta, _require, _samples, _snapshot
from foundry_v2.snapshot import ident, open_readonly_sqlite
from foundry_v2.types import JSONObject, ValidatedEnvironment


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
            natural.extend({"query": word} for word in sorted(tokens, key=lambda word: (-tokens[word], word)))
    return ids, natural, coarse, relations


def _discover(loaded: LoadedEnvironment, env: ValidatedEnvironment, reset: Any) -> dict[str, Any]:
    ids, facts, coarse, relations = _seed_catalog(loaded)
    tools = loaded.spec_pack.tools
    seed_ids = set().union(*ids.values())
    seeds = "|".join(re.escape(str(value)) for value in sorted(seed_ids, key=str) if str(value))
    leaks = re.compile(rf"(?<![\w-])(?:{seeds})(?![\w-])") if seeds else re.compile(r"(?!)")
    _require(not leaks.search(json.dumps(reset, ensure_ascii=False)), "reset leaked seeded PK/FK identifiers")
    for name, example_schema in [(e["name"], e["input_schema"]) for e in env.tools()] + [(t.name, t.input_schema) for t in tools]:
        for node in _schema_examples(example_schema):
            _require(not leaks.search(json.dumps(node, ensure_ascii=False)), f"{name}: examples leak seeded PK/FK identifiers")
    facts = [{k: v for k, v in fact.items() if v not in seed_ids} for fact in facts]
    initial = len(facts)
    reads, seen, ambiguous, probes = [], set(), 0, 0
    for depth in range(1, 5):
        frontier: list[JSONObject] = []
        for tool in (t for t in tools if not t.is_write):
            schema: dict[str, Any] = tool.input_schema
            required, fields = set(schema.get("required", ())), schema.get("properties", {})
            folders = fields.get("folder", {}).get("enum", ()) if tool.name == "list_workspace_docs" else ()
            candidates = [{key: fact[key] for key in required} for fact in facts if required <= fact.keys()]
            choices = {json.dumps(args, sort_keys=True): args for args in [*({"folder": f} for f in folders), *candidates]}
            pending = [key for key in choices if (tool.name, key) not in seen][:48]
            for key in pending:
                seen.add((tool.name, key))
                args = choices[key]
                result = env.invoke(tool.name, args)
                records = list(_facts(result["data"], args))
                if tool.name.startswith("search_") and any(v in coarse.get(tool.name[7:], ()) for v in args.values()):
                    probes += 1
                    pk = loaded.primary_keys[tool.name[7:]][0]
                    ambiguous += len({r[pk] for r in records if isinstance(r.get(pk), (str, int)) and r[pk] in ids[pk]}) >= 2
                if result["ok"]:
                    reads.append({"depth": depth, "tool": tool.name, "arguments": args, "data": result["data"]})
                    frontier.extend(records)
        facts.extend(frontier)
    if any(t.name.startswith("search_") and t.name[7:] in coarse for t in tools if not t.is_write):
        _require(probes > 0 and 2 * ambiguous >= probes, f"natural-key distractor ambiguity is {ambiguous}/{probes}; need at least half")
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
        _require(tool.name in writes, f"{tool.name}: required IDs {sorted(keys)} are not jointly reachable through public reads")
    return {"reads": reads, "writes": writes, "ambiguous_probes": ambiguous, "natural_search_probes": probes}


def _schema_examples(value: Any) -> Iterator[Any]:
    if isinstance(value, dict) and "examples" in value:
        yield value["examples"]
    for child in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        yield from _schema_examples(child)


def public_discovery(loaded: LoadedEnvironment, cwd: Path) -> dict[str, Any]:
    work, before = cwd / "work.db", cwd / "before.db"
    with closing(ValidatedEnvironment(loaded.env_factory(work))) as env:
        graph = _discover(loaded, env, env.reset())
        _delta(loaded, loaded.seed_db, work, "public reads", seed=True)
        listed = {fact["path"]: edge["arguments"] for edge in graph["reads"] if edge["tool"] == "list_workspace_docs"
                  for fact in _facts(edge["data"], {}) if isinstance(fact.get("path"), str)}
        for tool in (t for t in loaded.spec_pack.tools if t.is_write and t.mutates_workspace_paths):
            readable = (edge["arguments"]["path"] for edge in graph["reads"] if edge["tool"] == "read_workspace_doc")
            path = next((p for p in readable if p in listed and any(PurePosixPath(p).is_relative_to(prefix)
                                                                   for prefix in tool.mutates_workspace_paths)), "")
            _require(bool(path), f"{tool.name}: workspace path is not publicly listable and readable")
            args = {**_samples(tool, loaded.seed_db, loaded.spec_pack)[0], **graph["writes"][tool.name],
                    "path": path, "content": "Foundry public readback witness"}
            _snapshot(work, before)
            for bad in (f"{Path(path).parent}/../{path}", f"{path}.invalid", f"__outside__/{Path(path).name}"):
                result = env.invoke(tool.name, {**args, "path": bad})
                _require(not result["ok"], f"{tool.name}: allowed invalid workspace path")
                _delta(loaded, before, work, tool.name)
            _require(env.invoke(tool.name, args)["ok"], f"{tool.name}: could not write publicly discovered workspace path")
            _require(_delta(loaded, before, work, tool.name, tool), f"{tool.name}: workspace write had no effect")
            readback = env.invoke("read_workspace_doc", {"path": path})
            _require(readback["ok"] and any(f.get("content") == args["content"] for f in _facts(readback["data"], {})),
                     f"{tool.name}: workspace readback does not show written content")
            _require(any(f.get("path") == path for f in _facts(env.invoke("list_workspace_docs", listed[path])["data"], {})),
                     f"{tool.name}: workspace listing does not show written path")
            graph["writes"][tool.name]["path"] = path
            env.reset()
    return {"public_write_tool_count": len(graph["writes"]), "discovery_graph": graph}


_HIDDEN_NAME = "Quinn Mercer"
_ATTRIBUTES = {"email": ("quinn.mercer0@example.com", "quinn.mercer1@example.com", "quinn.mercer.changed@example.com"),
               "office": ("North Quay", "Harbor Annex", "Pier Nine")}


def _rekey(loaded: LoadedEnvironment, reverse: bool) -> tuple[str, str, str, str, str] | None:
    twin = None
    searches = {t.name: cast(dict[str, Any], t.input_schema.get("properties", {})) for t in loaded.spec_pack.tools
                if t.name.startswith("search_") and not t.is_write}
    with closing(sqlite3.connect(loaded.seed_db)) as db, db:
        for table, id_columns in _ids(db, loaded).items():
            order = ", ".join(map(ident, loaded.primary_keys[table]))
            cursor = db.execute(f"SELECT * FROM {ident(table)} ORDER BY {order}")
            names = [column[0] for column in cursor.description]
            rows = [
                [("_foundry_rekeyed_" + hashlib.sha256(value.encode()).hexdigest()[:20] if isinstance(value, str)
                  else -value - 1) if key in id_columns and value is not None else value
                 for key, value in zip(names, row, strict=True)]
                for row in cursor
            ]
            search, label = f"search_{table}", "display_name" if "display_name" in names else "name"
            fields = [field for field in _ATTRIBUTES if field in names]
            keys = loaded.primary_keys[table]
            if twin is None and search in searches and label in names and fields and len(keys) == 1:
                key, field = keys[0], fields[0]
                twin = (table, key, field, search, "query" if "query" in searches[search] else label)
                for index in range(2):
                    extra = dict(zip(names, rows[0], strict=True))
                    extra.update({key: f"_foundry_rekeyed_extra_{index}", label: _HIDDEN_NAME})
                    extra.update({name: _ATTRIBUTES[name][index] for name in fields})
                    rows.append([extra[key] for key in names])
            db.execute(f"DELETE FROM {ident(table)}")
            db.executemany(f"INSERT INTO {ident(table)} VALUES ({','.join('?' for _ in names)})", rows[::-1] if reverse else rows)
        _require(not db.execute("PRAGMA foreign_key_check").fetchone(), "rekeyed seed violates foreign keys")
    return twin


def hidden_sensitivity(loaded: LoadedEnvironment, cwd: Path) -> dict[str, Any]:
    clones, graphs = [], []
    twin = None
    for reverse in (False, True):
        directory = cwd / f"_foundry_rekeyed_{reverse}"
        _copy_runtime(loaded.bundle_dir, directory)
        # Rekey the disposable fixture before loading its new identity.
        clone = _mount(directory, loaded.spec_pack)
        twin = _rekey(clone, reverse)
        clone = _mount(directory, loaded.spec_pack)
        clones.append(clone)
        with closing(ValidatedEnvironment(clone.env_factory(directory / "work.db"))) as env:
            graphs.append(_discover(clone, env, env.reset()))
            _delta(clone, clone.seed_db, directory / "work.db", "rekeyed public reads", seed=True)
    _require(graphs[0] == graphs[1], "rekeyed public replay is not deterministic across shuffled SQL rows")
    left, right = clones
    changed_doc = "Foundry changed hidden workspace fact"
    doc: dict[str, Any] = next((r for r in graphs[0]["reads"] if r["tool"] == "read_workspace_doc"), {})
    path, original_doc = doc.get("arguments", {}).get("path", ""), doc.get("data", {}).get("content")
    if workspace := left.seed_workspace:
        target = workspace / path
        _require(target.is_file() and target.resolve().is_relative_to(workspace) and target.read_text() == original_doc,
                 "workspace baseline did not read the seeded fact")
        target.write_text(changed_doc)
    if twin:
        table, key, field, search, parameter = twin
        with closing(sqlite3.connect(right.seed_db)) as db, db:
            db.execute(f"UPDATE {ident(table)} SET {ident(field)}=? WHERE {ident(key)}='_foundry_rekeyed_extra_0'",
                       (_ATTRIBUTES[field][2],))
    for clone, variant, content in ((left, 0, changed_doc), (right, 2, original_doc)):
        clone = _mount(clone.bundle_dir, loaded.spec_pack)
        with closing(ValidatedEnvironment(clone.env_factory(clone.bundle_dir / "flip.db"))) as env:
            env.reset()
            if twin:
                search, parameter = twin[3:]
                data = env.invoke(search, {parameter: _HIDDEN_NAME})["data"]
                expected = {(f"_foundry_rekeyed_extra_{i}", _ATTRIBUTES[twin[2]][v]) for i, v in enumerate((variant, 1))}
                _require(expected <= {(r.get(twin[1]), r.get(twin[2])) for r in _facts(data, {})},
                         "public search is insensitive to distinguishing attributes on rekeyed same-name entities")
            if workspace:
                data = env.invoke("read_workspace_doc", {"path": path})["data"]
                _require(any(r.get("content") == content for r in _facts(data, {})),
                         "workspace read is insensitive to an isolated document fact change")
    return {"rekeyed_deterministic": True, "attribute_sensitive": twin is not None, "workspace_sensitive": workspace is not None}
