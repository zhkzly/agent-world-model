"""Offline deterministic 4-gate Spec/Taskset Audit, flat archive, Entry A slice, and Entry C niche brief."""

from __future__ import annotations

import json
import math
import random
import re
from collections import Counter, defaultdict, deque
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any, cast

from foundry_v2.env_gen.loader import LoadedEnvironment, load_env_package
from foundry_v2.env_gen.mechanism_graph import build_static_mechanism_graph, distinct_roles, properties, tool_guards
from foundry_v2.run_bundle import atomic_write_bytes, reject_symlink
from foundry_v2.snapshot import ident, open_readonly_sqlite
from foundry_v2.task_spec import BUCKETS, env_ref_from_loaded, load_task_dataset

SPEC_ARCHIVE_SCHEMA, SPEC_BRIEF_SCHEMA, ENTRY_A_SCHEMA = "foundry-spec-archive/1", "foundry-spec-brief/1", "foundry-entry-a-slice/1"
ALL_MECHANISMS = (
    "fk_relational", "workspace_two_plane", "idempotency_key", "clock_window_guard",
    "scalar_threshold_guard", "self_role_or_multi_role", "composite_pk", "state_transition_guard",
)
_DOC_EXTS = frozenset({".md", ".txt", ".json", ".yaml", ".yml", ".sql", ".rst"})
_STOP = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in",
    "is", "it", "of", "on", "or", "that", "the", "this", "to", "with",
})
_CUES = (
    re.compile(r"\b(?:must|cannot|only if|unless|ineligible|at most|at least|no more than|within|prohibited|required)\b", re.I),
    re.compile(r"(?:<=|>=|!=|\b\d+(?:\.\d+)?\s*(?:days?|hours?|minutes?|seconds?|usd|cents?|%)\b)", re.I),
    re.compile(r"\b(?:foreign key|primary key|operationid|openapi|properties|required|paths|table|endpoint|idempotent)\b", re.I),
)
_NICHE_AXES = {
    "resource_modality": ("quota_allocation", "escrow_ledger", "timed_lease", "batch_inspection"),
    "entity_topology": ("hierarchical_approval", "paired_transfer", "delegated_pool", "multi_stage_queue"),
    "plane_mode": ("db_plus_workspace_artifacts", "db_coupled_ledger_and_state"),
    "authority_model": ("delegated_counter_signer", "windowed_custodian", "tier_escalated_reviewer"),
}


def extract_structural_profile(loaded: LoadedEnvironment) -> dict[str, Any]:
    """Extract domain-agnostic relational/workspace/mechanism profile for an EnvPackage."""
    pack, static = loaded.spec_pack, build_static_mechanism_graph(loaded)
    fk_edges = sum(len(t.foreign_keys) for t in static.tables.values())
    with closing(open_readonly_sqlite(loaded.seed_db)) as db:
        seed_rows = sum(int(db.execute(f"SELECT COUNT(*) FROM {ident(e.table)}").fetchone()[0]) for e in pack.entities)
    ws_files = bool(loaded.seed_workspace and loaded.seed_workspace.is_dir()
                    and any(p.is_file() and not p.is_symlink() for p in loaded.seed_workspace.rglob("*")))
    two_plane = bool(ws_files and loaded.capabilities.workspace and any(t.is_write and t.mutates_workspace_paths for t in pack.tools))
    writes = [t for t in pack.tools if t.is_write]
    guards = {var for t in writes for var, _ in tool_guards(pack, t)}
    rules = " ".join(p.rule_text + " " + (p.boundary_expression or "") for p in pack.policies)
    mechs = sorted({m for m, cond in (
        ("fk_relational", fk_edges >= 1),
        ("workspace_two_plane", two_plane),
        ("idempotency_key", any(re.search(r"idempot|request_key|client_(?:key|ref|token)", k, re.I) for t in writes for k in properties(t.input_schema))
                            or bool(re.search(r"idempot|_conflict", rules, re.I))),
        ("clock_window_guard", "reset_start.clock_utc" in guards),
        ("scalar_threshold_guard", bool(guards - {"reset_start.clock_utc"})),
        ("self_role_or_multi_role", any(distinct_roles(static.tables, t) for t in writes) or bool(re.search(r"self[-_ ]|own |cannot .* own", rules, re.I))),
        ("composite_pk", any(len(e.primary_key) > 1 for e in pack.entities) or any(len(t.mutates_tables) > 1 for t in writes)),
        ("state_transition_guard", bool(re.search(r"status|state|eligible|pending|confirmed|approved|rejected|active|cancel", rules, re.I))),
    ) if cond})
    text_blob = " ".join((*(e.table for e in pack.entities), *(c for e in pack.entities for c in e.columns), *(t.name for t in pack.tools), rules))
    return {
        "entities": len(pack.entities), "read_tools": sum(not t.is_write for t in pack.tools), "write_tools": len(writes),
        "policies": len(pack.policies), "fk_edge_count": fk_edges, "seed_row_count": seed_rows, "workspace_two_plane": two_plane,
        "mechanism_vector": mechs,
        "topology_shape": sorted({f"ent:{len(pack.entities)}", f"fk:{fk_edges}", f"wr:{len(writes)}", *(repr(m) for m in static.mechanisms)}),
        "lexical_signature": sorted({w for w in re.findall(r"[a-z]{4,}", text_blob.lower()) if w not in _STOP})[:80],
    }


def load_spec_archive(archive_path: Path | None) -> list[dict[str, Any]]:
    if archive_path is None:
        return []
    reject_symlink(archive_path, "archive")
    return [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()] if archive_path.is_file() else []


def append_spec_archive(archive_path: Path, entry: Mapping[str, Any]) -> None:
    reject_symlink(archive_path, "archive")
    rows = [r for r in load_spec_archive(archive_path)
            if (r.get("domain_id"), r.get("bundle_digest")) != (entry.get("domain_id"), entry.get("bundle_digest"))]
    rows.append({"schema_version": SPEC_ARCHIVE_SCHEMA, **dict(entry)})
    atomic_write_bytes(archive_path, "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows).encode("utf-8"))


def _gate1(bundle_dir: Path, loaded: LoadedEnvironment, digest: str, prof: Mapping[str, Any]) -> dict[str, Any]:
    errs = ["policy clause missing source_ref or source_quotes"] if any(not (p.source_ref and p.source_quotes) for p in loaded.spec_pack.policies) else []
    if (src_dir := bundle_dir / "sources").is_dir() and (
            docs := {p.name: p.read_text(encoding="utf-8") for p in sorted(src_dir.iterdir()) if p.is_file() and not p.is_symlink()}):
        from foundry_v2.env_gen.ingest import verify_grounding
        try:
            verify_grounding(docs, loaded.spec_pack, allow_derived_entities=True)
        except ValueError as exc:
            errs.append(f"verify_grounding failed: {exc}")
    if prof["entities"] < 1 or prof["read_tools"] < 1 or prof["write_tools"] < 1 or prof["policies"] < 2:
        errs.append("insufficient entities, tools, or policy clauses")
    if (qual_dir := bundle_dir / "qualification").exists() or qual_dir.is_symlink():
        try:
            reject_symlink(qual_dir, "qualification")
            reject_symlink(rp := qual_dir / "report.json", "qualification/report.json")
            if not qual_dir.is_dir() or not rp.is_file():
                raise ValueError("missing qualification/report.json")
            rep = json.loads(raw := rp.read_text(encoding="utf-8"))
            if not (isinstance(rep, dict) and rep.get("qualified") is True and len(raw.splitlines()) < 200 and rep.get("bundle_digest") == digest):
                errs.append("qualification/report.json failed qualified/line-budget/digest check")
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            errs.append(f"qualification check error: {exc}")
    return {"passed": not errs, "errors": errs}


def _jaccard(a: set[str], b: set[str]) -> float:
    return (len(a & b) / len(a | b)) if (a or b) else 0.0


def audit_spec_bundle(
    bundle_dir: Path, *, taskset_dir: Path | None = None, archive_path: Path | None = None,
    record: bool = False, min_novelty: float = 0.25, require_taskset: bool = False,
) -> dict[str, Any]:
    """Run deterministic 4-gate spec audit over an EnvPackage + optional TaskDataset."""
    loaded = load_env_package(bundle_dir)
    domain, digest = loaded.spec_pack.domain_id, loaded.verify_bundle()
    prof = extract_structural_profile(loaded)
    g2 = {
        "passed": prof["seed_row_count"] >= 20 and len(prof["mechanism_vector"]) >= 2 and (prof["fk_edge_count"] >= 1 or prof["workspace_two_plane"]),
        "seed_row_count": prof["seed_row_count"], "mechanism_count": len(prof["mechanism_vector"]),
        "fk_edge_count": prof["fk_edge_count"], "workspace_two_plane": prof["workspace_two_plane"],
    }
    if taskset_dir is not None:
        ds, wtools = load_task_dataset(taskset_dir), {t.name for t in loaded.spec_pack.tools if t.is_write}
        dom_bps = [bp for bp in ds.blueprints if bp.domain_id == domain]
        cov = len({w for bp in dom_bps for w in bp.process_spec.write_tools if w in wtools}) / len(wtools) if wtools else 0.0
        buckets = {bp.bucket for bp in dom_bps}
        env_ok = domain in ds.meta.environments and env_ref_from_loaded(loaded) == ds.meta.environments[domain]
        split_ok = (loaded.policy_role == "sealed_ood_eval") == ({bp.split for bp in dom_bps} == {"sealed_ood"})
        g3: dict[str, Any] = {
            "passed": bool(env_ok and dom_bps and cov >= 0.5 and len(buckets) >= min(2, len(dom_bps)) and (buckets & set(BUCKETS[1:])) and split_ok),
            "env_match": env_ok, "task_count": len(dom_bps), "write_tool_coverage": round(cov, 4),
            "buckets": sorted(buckets), "split_purity_ok": split_ok,
        }
    else:
        g3 = {"passed": not require_taskset and prof["entities"] >= 1 and prof["write_tools"] >= 1, "taskset_supplied": False}
    others = [e for e in load_spec_archive(archive_path) if e.get("passed") is True and e.get("domain_id") != domain]
    cur_m, cur_l = set(prof["mechanism_vector"]) | set(prof["topology_shape"]), set(prof["lexical_signature"])
    novelty = round(1.0 - (
        0.6 * max((_jaccard(cur_m, set(o.get("mechanism_vector", ())) | set(o.get("topology_shape", ()))) for o in others), default=0.0)
        + 0.4 * max((_jaccard(cur_l, set(o.get("lexical_signature", ()))) for o in others), default=0.0)
    ), 4)
    gates = {
        "grounding_and_contract": _gate1(bundle_dir, loaded, digest, prof),
        "state_and_mechanism_depth": g2,
        "taskset_coverage_and_isolation": g3,
        "structural_novelty": {"passed": novelty >= min_novelty, "novelty_score": novelty, "compared_domains": len({str(o.get("domain_id")) for o in others})},
    }
    report = {"domain_id": domain, "bundle_digest": digest, "policy_role": loaded.policy_role,
              "passed": (passed := all(g["passed"] for g in gates.values())), "profile": prof, "gates": gates}
    if record and archive_path is not None and passed:
        append_spec_archive(archive_path, {"domain_id": domain, "bundle_digest": digest, "passed": True,
                                           **{k: prof[k] for k in ("mechanism_vector", "topology_shape", "lexical_signature")}})
    return report


def _doc_features(path: Path) -> dict[str, Any]:
    text, title = path.read_text(encoding="utf-8", errors="replace"), ""
    if path.suffix.lower() == ".json":
        try:
            title = str((data.get("info") or {}).get("title") or data.get("title") or "") if isinstance(data := json.loads(text), dict) else ""
        except ValueError:
            pass
    title = title or next((re.sub(r"^#+\s*", "", ln).strip() for ln in text.splitlines() if ln.strip()), path.stem)
    counts = [len(pat.findall(text)) for pat in _CUES]
    total = sum(counts)
    ent = -sum((c / total) * math.log2(c / total) for c in counts if c > 0) if total else 0.0
    ttoks, btoks = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) >= 2], re.findall(r"[a-z0-9]+", text.lower())
    return {
        "path": path, "text_lower": text.lower(), "score": round((total * (1.0 + ent)) / math.log2(max(len(re.findall(r"\S+", text)), 8) + 2), 4),
        "tset": {w for w in ttoks if w not in _STOP and len(w) >= 4}, "bset": set(btoks), "bnorm": " ".join(btoks),
        "ngrams": {f"{a} {b}" for a, b in zip(ttoks, ttoks[1:], strict=False)
                   if all(w not in _STOP and w.isalpha() and len(w) >= 3 for w in (a, b)) and max(len(a), len(b)) >= 4},
        "refs": set(re.findall(r"`([^`\s]{4,})`", text)) | set(re.findall(r"\b[A-Z]{2,6}-\d{1,4}\b", text)),
    }


def slice_dirty_corpus(inputs: Sequence[Path], *, max_docs: int = 4, max_hops: int = 2, min_score: float = 1.0) -> dict[str, Any]:
    """Score noisy docs by operational policy entropy and slice a 1-2 hop cross-doc citation cluster."""
    if max_docs < 1 or not 1 <= max_hops <= 2:
        raise ValueError("max_docs must be >= 1 and max_hops in 1..2")
    files: list[Path] = []
    for inp in inputs:
        reject_symlink(inp, str(inp))
        files.extend(p.resolve() for p in (sorted(inp.rglob("*")) if inp.is_dir() else (inp,))
                     if not p.is_symlink() and p.is_file() and p.suffix.lower() in _DOC_EXTS)
    if not (unique := list(dict.fromkeys(files))):
        raise ValueError("no readable non-symlink documents found in inputs")
    info = [_doc_features(p) for p in unique]
    adj: dict[int, set[int]] = defaultdict(set)
    edges = []
    for i, a in enumerate(info):
        for j, b in enumerate(info[i + 1:], i + 1):
            direct = (a["path"].name.lower() in b["text_lower"] or b["path"].name.lower() in a["text_lower"]
                      or (len(a["path"].stem) >= 5 and a["path"].stem.lower() in b["text_lower"])
                      or (len(b["path"].stem) >= 5 and b["path"].stem.lower() in a["text_lower"]) or bool(a["refs"] & b["refs"]))
            if direct or (any(g in b["bnorm"] for g in a["ngrams"]) or any(g in a["bnorm"] for g in b["ngrams"])
                          or len(a["tset"] & b["bset"]) >= 3 or len(b["tset"] & a["bset"]) >= 3):
                adj[i].add(j)
                adj[j].add(i)
                edges.append((str(a["path"]), str(b["path"])))
    if info[seed_idx := min(range(len(info)), key=lambda i: (-info[i]["score"], str(info[i]["path"])))]["score"] < min_score:
        raise ValueError(f"top document score {info[seed_idx]['score']} below min_score={min_score}")
    hops, q = {seed_idx: 0}, deque([seed_idx])
    while q:
        if hops[cur := q.popleft()] < max_hops:
            for nxt in sorted(adj[cur], key=lambda k: (-info[k]["score"], str(info[k]["path"]))):
                if nxt not in hops and (info[nxt]["score"] > 0 or bool(info[cur]["refs"] & info[nxt]["refs"])):
                    hops[nxt] = hops[cur] + 1
                    q.append(nxt)
    selected = [str(info[i]["path"]) for i in sorted(hops, key=lambda i: (hops[i], -info[i]["score"], str(info[i]["path"])))[:max_docs]]
    return {"schema_version": ENTRY_A_SCHEMA, "seed_doc": str(info[seed_idx]["path"]), "selected_docs": selected,
            "build_env_args": [arg for p in selected for arg in ("--doc", p)],
            "scores": {str(d["path"]): d["score"] for d in info}, "edges": edges}


def sample_niche_brief(
    *, archive_path: Path | None = None, rng_seed: int = 0, exclude_domains: Sequence[str] = (), friction_count: int = 3,
) -> dict[str, Any]:
    """Produce a domain-agnostic Entry C generation brief steering away from archived mechanisms."""
    if not 1 <= friction_count <= len(ALL_MECHANISMS):
        raise ValueError(f"friction_count must be in 1..{len(ALL_MECHANISMS)}")
    latest = {str(e["domain_id"]): e for e in load_spec_archive(archive_path) if e.get("passed") is True and e.get("domain_id")}
    n_dom = len(latest)
    freq = Counter(m for e in latest.values() for m in set(e.get("mechanism_vector", ())))
    excl_mechs = sorted(sorted((m for m, c in freq.items() if n_dom >= 3 and (c / n_dom) >= 0.7 and m in ALL_MECHANISMS),
                               key=lambda m: (-freq[m], m))[:max(0, len(ALL_MECHANISMS) - friction_count)])
    rng = random.Random(rng_seed)
    rng.shuffle(candidates := [m for m in ALL_MECHANISMS if m not in excl_mechs])
    candidates.sort(key=lambda m: (freq[m], ALL_MECHANISMS.index(m)))
    return cast(dict[str, Any], {
        "schema_version": SPEC_BRIEF_SCHEMA, "rng_seed": rng_seed,
        "exclude_domains": sorted({*latest, *exclude_domains}),
        "exclude_mechanisms": excl_mechs,
        "niche_target": {axis: rng.choice(vals) for axis, vals in _NICHE_AXES.items()},
        "friction_ops": candidates[:friction_count],
    })
