"""M0 structural invariant, anti-drift governance, and shrink-only coupling debt gates."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

from scripts.eval_clinic import verify_freeze_manifest

ROOT = Path(__file__).resolve().parents[1]
GPU_PACKAGES = frozenset({"torch", "transformers", "peft", "bitsandbytes", "safetensors", "vllm"})
FORBIDDEN_TRAINING_DOMAINS = ("order_ops", "warehouse_ops", "helpdesk_ops", "library_ops")
_LAZY_GPU_LAYERS = ("rsi/",)

# Shrink-only coupling debt baselines captured at M0; any new violation fails immediately.
_PREEXISTING_PRIVATE_IMPORTS = {
    ("experiments/grpo_rlvr.py", "foundry_v2.rsi.dpo._load_anchor_sft"),
    ("experiments/grpo_rlvr.py", "foundry_v2.rsi.dpo._next_idx"),
    ("src/foundry_v2/env_gen/compiler.py", "foundry_v2.env_gen.ingest._PROMPTS"),
    ("src/foundry_v2/env_gen/discovery.py", "foundry_v2.env_gen.loader._mount"),
    ("src/foundry_v2/env_gen/discovery.py", "foundry_v2.env_gen.qualify._copy_runtime"),
    ("src/foundry_v2/env_gen/discovery.py", "foundry_v2.env_gen.qualify._delta"),
    ("src/foundry_v2/env_gen/discovery.py", "foundry_v2.env_gen.qualify._require"),
    ("src/foundry_v2/env_gen/discovery.py", "foundry_v2.env_gen.qualify._samples"),
    ("src/foundry_v2/env_gen/discovery.py", "foundry_v2.env_gen.qualify._snapshot"),
    ("src/foundry_v2/env_gen/qualify.py", "foundry_v2.env_gen.loader._load_module"),
    ("src/foundry_v2/env_gen/qualify.py", "foundry_v2.env_gen.loader._mount"),
    ("src/foundry_v2/mcp/server.py", "foundry_v2.runner._strip_examples"),
    ("src/foundry_v2/task_gen/grounding.py", "foundry_v2.task_spec.replay._visible"),
    ("src/foundry_v2/task_gen/topology.py", "foundry_v2.task_spec.replay._leaves"),
}
_PREEXISTING_PRIVATE_ATTR_ACCESSES = {
    ("src/foundry_v2/env_gen/compiler.py", "foundry_v2.env_gen.qualify._frozen_bytes"),
    ("src/foundry_v2/env_gen/compiler.py", "foundry_v2.env_gen.qualify._keys"),
    ("src/foundry_v2/env_gen/compiler.py", "foundry_v2.env_gen.qualify._qualify_seed"),
    ("src/foundry_v2/env_gen/compiler.py", "foundry_v2.env_gen.qualify._two_plane"),
    ("src/foundry_v2/rsi/dpo.py", "foundry_v2.rsi.diagnose._primary_failure"),
    ("src/foundry_v2/task_gen/admission.py", "foundry_v2.task_spec.replay._leaves"),
    ("src/foundry_v2/task_gen/admission.py", "foundry_v2.task_spec.replay._public_value"),
    ("src/foundry_v2/task_gen/admission.py", "foundry_v2.task_spec.replay._visible"),
    ("src/foundry_v2/task_gen/grounding.py", "foundry_v2.task_spec.state._projects"),
    ("src/foundry_v2/task_gen/pipeline.py", "foundry_v2.task_spec.contracts._normalize"),
    ("src/foundry_v2/task_gen/verbalize.py", "foundry_v2.task_spec.contracts._normalize"),
    ("src/foundry_v2/task_spec/screen.py", "foundry_v2.task_spec.blueprint._check_summary"),
    ("src/foundry_v2/task_spec/screen.py", "foundry_v2.task_spec.replay._leaves"),
    ("src/foundry_v2/task_spec/screen.py", "foundry_v2.task_spec.replay._public_value"),
}
_PREEXISTING_SCRIPT_CROSS_IMPORTS = {
    ("experiments/grpo_rlvr.py", "scripts.audit_tasks.read_blueprint"),
    ("experiments/grpo_rlvr.py", "scripts.audit_tasks.read_jsonl"),
    ("experiments/grpo_rlvr.py", "scripts.eval_local_qwen.LocalQwenDriver"),
    ("experiments/grpo_rlvr.py", "scripts.eval_local_qwen.parse_reply"),
    ("scripts/eval_local_qwen.py", "scripts.audit_tasks.read_blueprint"),
    ("scripts/eval_local_qwen.py", "scripts.audit_tasks.read_jsonl"),
    ("scripts/eval_local_qwen.py", "scripts.eval_clinic.verify_freeze_manifest"),
    ("scripts/run_rsi_e2e.py", "scripts.audit_tasks.read_blueprint"),
    ("scripts/run_rsi_e2e.py", "scripts.audit_tasks.read_jsonl"),
    ("scripts/run_rsi_e2e.py", "scripts.audit_tasks.replay_decision"),
    ("scripts/run_rsi_e2e.py", "scripts.train_qlora_3060.GRAD_ACCUM"),
    ("scripts/run_rsi_e2e.py", "scripts.train_qlora_3060.MICRO_BATCH"),
    ("scripts/summarize_gpu_results.py", "scripts.audit_tasks.read_jsonl"),
}
_PREEXISTING_SRC_TO_SCRIPTS = {
    ("src/foundry_v2/cli.py", "scripts.eval_clinic"),
    ("src/foundry_v2/cli.py", "dynamic:scripts."),
}
_PREEXISTING_DOMAIN_LITERALS = {
    ("experiments/grpo_rlvr.py", "order_ops"),
    ("experiments/grpo_rlvr.py", "warehouse_ops"),
    ("scripts/bench_env_layer.py", "order_ops"),
}


def _iter_py(rel_root: str) -> list[Path]:
    return sorted((ROOT / rel_root).rglob("*.py"))


def _resolve_import_from(node: ast.ImportFrom, pkg: str) -> str:
    mod = node.module or ""
    if node.level and pkg:
        parts = pkg.split(".")
        base_pkg = ".".join(parts[: max(0, len(parts) - (node.level - 1))])
        return f"{base_pkg}.{mod}" if (base_pkg and mod) else (base_pkg or mod)
    return mod


def _collect_aliases(tree: ast.AST, pkg: str) -> dict[str, str]:
    aliases: dict[str, str] = {"__import__": "builtins.__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    aliases[root] = root
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import_from(node, pkg)
            if not resolved:
                continue
            for alias in node.names:
                if alias.name != "*":
                    aliases[alias.asname or alias.name] = f"{resolved}.{alias.name}"
    return aliases


def _dotted_name(expr: ast.expr, aliases: dict[str, str]) -> str | None:
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id)
    if isinstance(expr, ast.Attribute) and (parent := _dotted_name(expr.value, aliases)):
        return f"{parent}.{expr.attr}"
    return None


def _string_arg(call: ast.Call, pos: int, kw_name: str) -> str | None:
    expr = call.args[pos] if pos < len(call.args) else next((kw.value for kw in call.keywords if kw.arg == kw_name), None)
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.JoinedStr):
        parts = [v.value for v in expr.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        return "".join(parts) if parts else None
    return None


def _imported_roots(node: ast.AST, aliases: dict[str, str]) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name.split(".")[0] for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
        return [node.module.split(".")[0]]
    if isinstance(node, ast.Call):
        fn_name = _dotted_name(node.func, aliases)
        if fn_name in {"importlib.import_module", "builtins.__import__"} and (mod := _string_arg(node, 0, "name")):
            return [f"dynamic:{mod}" if mod.endswith(".") else mod.split(".")[0]]
    return []


def _module_init_nodes(tree: ast.Module) -> list[ast.AST]:
    """Return AST nodes evaluated at module import time (including if/try/with/loop blocks, excluding defs/classes)."""
    nodes: list[ast.AST] = []

    def _walk(stmt: ast.AST) -> None:
        nodes.append(stmt)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        for child in ast.iter_child_nodes(stmt):
            _walk(child)

    for top in tree.body:
        _walk(top)
    return nodes


def _scan_private_attrs(tree: ast.AST, pkg: str) -> set[str]:
    aliases = _collect_aliases(tree, pkg)
    hits: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
            if (parent := _dotted_name(node.value, aliases)) and parent.startswith(("foundry_v2.", "scripts.")):
                hits.add(f"{parent}.{node.attr}")
    return hits


def _scan_file_couplings(tree: ast.AST, *, folder: str, rel: str, pkg: str) -> dict[str, set[tuple[str, str]]]:
    aliases = _collect_aliases(tree, pkg)
    private_imports: set[tuple[str, str]] = set()
    script_cross: set[tuple[str, str]] = set()
    src_to_scripts: set[tuple[str, str]] = set()
    domains: set[tuple[str, str]] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if folder == "src/foundry_v2" and alias.name.startswith("scripts"):
                    src_to_scripts.add((rel, alias.name))
                if folder in ("scripts", "experiments") and alias.name.startswith("scripts"):
                    script_cross.add((rel, alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name.startswith("_") and not alias.name.startswith("__"):
                    private_imports.add((rel, f"{mod}.{alias.name}"))
                if folder == "src/foundry_v2" and node.module and node.module.startswith("scripts"):
                    src_to_scripts.add((rel, f"{node.module}.{alias.name}"))
                if folder in ("scripts", "experiments") and node.module and node.module.startswith("scripts"):
                    script_cross.add((rel, f"{node.module}.{alias.name}"))
        elif isinstance(node, ast.Call):
            for root in _imported_roots(node, aliases):
                if root == "scripts" or root.startswith("dynamic:scripts"):
                    if folder == "src/foundry_v2":
                        src_to_scripts.add((rel, root))
                    elif folder in ("scripts", "experiments"):
                        script_cross.add((rel, root))
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            lowered = node.value.lower()
            for dom in FORBIDDEN_TRAINING_DOMAINS:
                if dom in lowered:
                    domains.add((rel, dom))

    private_attrs = {(rel, attr) for attr in _scan_private_attrs(tree, pkg)}
    return {
        "private": private_imports,
        "private_attrs": private_attrs,
        "script_cross": script_cross,
        "src_to_scripts": src_to_scripts,
        "domains": domains,
    }


def test_charter_and_milestones_structure() -> None:
    charter_path = ROOT / "CHARTER.md"
    milestones_path = ROOT / "MILESTONES.md"
    assert charter_path.is_file() and milestones_path.is_file()
    charter = charter_path.read_text(encoding="utf-8")
    milestones = milestones_path.read_text(encoding="utf-8")

    assert len(charter.splitlines()) <= 150
    for idx in range(1, 13):
        assert re.search(rf"`C-{idx:02d}`", charter), f"Missing C-{idx:02d} in CHARTER.md"
    for idx in range(1, 10):
        assert re.search(rf"`NO-{idx:02d}`", charter), f"Missing NO-{idx:02d} in CHARTER.md"
    assert "Task Sampling" in charter and "Option B" in charter

    assert "Active Milestone" in milestones and "Inbox" in milestones
    assert "Plan Audit Verdict" in milestones and "Delivery Audit Verdict" in milestones
    for idx in range(5):
        assert re.search(rf"^### M{idx}\b", milestones, re.MULTILINE), f"Missing M{idx} in MILESTONES.md"


def test_makefile_covers_experiments_and_nothing_imports_experiments() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "ruff check src benchmarks scripts experiments tests" in makefile
    assert "mypy src benchmarks scripts experiments" in makefile

    offenders: list[tuple[str, str]] = []
    for folder in ("src/foundry_v2", "scripts"):
        for path in _iter_py(folder):
            pkg = ".".join(("foundry_v2", *path.relative_to(ROOT / "src" / "foundry_v2").parts[:-1])) if folder == "src/foundry_v2" else ""
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            aliases = _collect_aliases(tree, pkg)
            for node in ast.walk(tree):
                roots = _imported_roots(node, aliases)
                if any(r == "experiments" or r.startswith("dynamic:experiments") for r in roots):
                    offenders.append((path.relative_to(ROOT).as_posix(), f"line {getattr(node, 'lineno', 0)}"))
    assert not offenders, f"src/scripts must never import experiments/: {offenders}"


def test_cpu_import_and_gpu_isolation() -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, foundry_v2; "
                "bad = {'torch','transformers','peft','bitsandbytes','safetensors','vllm'} & set(sys.modules); "
                "assert not bad, f'GPU modules loaded on import: {sorted(bad)}'"
            ),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    top_level_violations: list[tuple[str, str]] = []
    zero_gpu_violations: list[tuple[str, str]] = []
    for path in _iter_py("src/foundry_v2"):
        rel = path.relative_to(ROOT / "src" / "foundry_v2").as_posix()
        pkg = ".".join(("foundry_v2", *path.relative_to(ROOT / "src" / "foundry_v2").parts[:-1]))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _collect_aliases(tree, pkg)
        for init_node in _module_init_nodes(tree):
            for root in _imported_roots(init_node, aliases):
                if root in GPU_PACKAGES:
                    top_level_violations.append((rel, root))
        if not rel.startswith(_LAZY_GPU_LAYERS):
            for node in ast.walk(tree):
                for root in _imported_roots(node, aliases):
                    if root in GPU_PACKAGES:
                        zero_gpu_violations.append((rel, root))
    assert not top_level_violations, f"Module-init GPU imports forbidden in src/: {top_level_violations}"
    assert not zero_gpu_violations, f"GPU imports forbidden outside {_LAZY_GPU_LAYERS}: {zero_gpu_violations}"


def test_clinic_ops_freeze_intact() -> None:
    manifest = verify_freeze_manifest(ROOT / "benchmarks" / "clinic_ops")
    assert manifest["task_count"] == 40


def test_shrink_only_coupling_debt_budgets() -> None:
    totals: dict[str, set[tuple[str, str]]] = {
        "private": set(),
        "private_attrs": set(),
        "script_cross": set(),
        "src_to_scripts": set(),
        "domains": set(),
    }
    for folder in ("src/foundry_v2", "scripts", "experiments"):
        for path in _iter_py(folder):
            rel = path.relative_to(ROOT).as_posix()
            pkg = ".".join(("foundry_v2", *path.relative_to(ROOT / "src" / "foundry_v2").parts[:-1])) if folder == "src/foundry_v2" else ""
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            found = _scan_file_couplings(tree, folder=folder, rel=rel, pkg=pkg)
            for key, items in found.items():
                totals[key].update(items)

    assert totals["private"] <= _PREEXISTING_PRIVATE_IMPORTS, (
        f"New cross-module private imports introduced: {sorted(totals['private'] - _PREEXISTING_PRIVATE_IMPORTS)}"
    )
    assert totals["private_attrs"] <= _PREEXISTING_PRIVATE_ATTR_ACCESSES, (
        f"New cross-module _private attribute accesses introduced: {sorted(totals['private_attrs'] - _PREEXISTING_PRIVATE_ATTR_ACCESSES)}"
    )
    assert totals["script_cross"] <= _PREEXISTING_SCRIPT_CROSS_IMPORTS, (
        f"New scripts/experiments cross-imports introduced: {sorted(totals['script_cross'] - _PREEXISTING_SCRIPT_CROSS_IMPORTS)}"
    )
    assert totals["src_to_scripts"] <= _PREEXISTING_SRC_TO_SCRIPTS, (
        f"New src->scripts imports introduced: {sorted(totals['src_to_scripts'] - _PREEXISTING_SRC_TO_SCRIPTS)}"
    )
    assert totals["domains"] <= _PREEXISTING_DOMAIN_LITERALS, (
        f"New hardcoded training domain literals introduced: {sorted(totals['domains'] - _PREEXISTING_DOMAIN_LITERALS)}"
    )


def test_ast_helpers_catch_bypass_patterns() -> None:
    nested_gpu = ast.parse("if True:\n    import torch\n")
    aliases_nested = _collect_aliases(nested_gpu, "foundry_v2")
    assert any("torch" in _imported_roots(n, aliases_nested) for n in _module_init_nodes(nested_gpu))

    il_tree = ast.parse("import importlib as il\nil.import_module('torch')\n")
    il_aliases = _collect_aliases(il_tree, "foundry_v2")
    assert any("torch" in _imported_roots(n, il_aliases) for n in ast.walk(il_tree))

    im_tree = ast.parse("from importlib import import_module as im\nim('experiments.foo')\n")
    im_aliases = _collect_aliases(im_tree, "")
    assert any("experiments" in _imported_roots(n, im_aliases) for n in ast.walk(im_tree))

    multihop_1 = ast.parse("import foundry_v2.task_spec.replay\nfoundry_v2.task_spec.replay._leaves()\n")
    assert "foundry_v2.task_spec.replay._leaves" in _scan_private_attrs(multihop_1, "foundry_v2")

    multihop_2 = ast.parse("from foundry_v2 import task_spec\ntask_spec.replay._leaves()\n")
    assert "foundry_v2.task_spec.replay._leaves" in _scan_private_attrs(multihop_2, "foundry_v2")

    script_priv = ast.parse("from foundry_v2.task_spec.replay import _leaves\n")
    assert ("scripts/tmp.py", "foundry_v2.task_spec.replay._leaves") in _scan_file_couplings(
        script_priv, folder="scripts", rel="scripts/tmp.py", pkg=""
    )["private"]
