"""Structural invariants, anti-drift governance, zero coupling debt, and Route-A static AST gates."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from foundry_v2.env_gen.clinic_adapter import verify_clinic_freeze

ROOT = Path(__file__).resolve().parents[1]
GPU_PACKAGES = frozenset({"torch", "transformers", "peft", "bitsandbytes", "safetensors", "vllm"})
EXTERNAL_RL_PACKAGES = frozenset({"verl", "ray", "deepspeed", "pyarrow", "trl", "datasets"})
FORBIDDEN_TRAINING_DOMAINS = ("order_ops", "warehouse_ops", "helpdesk_ops", "library_ops")
_LAZY_GPU_LAYERS = ("eval/rollout.py",)

# M3 Goal #2: ALL shrink-only coupling debt baselines driven to EXACT ZERO!
_PREEXISTING_PRIVATE_IMPORTS: set[tuple[str, str]] = set()
_PREEXISTING_PRIVATE_ATTR_ACCESSES: set[tuple[str, str]] = set()
_PREEXISTING_SCRIPT_CROSS_IMPORTS: set[tuple[str, str]] = set()
_PREEXISTING_SRC_TO_SCRIPTS: set[tuple[str, str]] = set()
_PREEXISTING_DOMAIN_LITERALS: set[tuple[str, str]] = set()


def _iter_py(rel_root: str) -> list[Path]:
    base = ROOT / rel_root
    return sorted(base.rglob("*.py")) if base.exists() else []


def _module_pkg(folder: str, path: Path) -> str:
    if folder == "src/foundry_v2":
        return ".".join(("foundry_v2", *path.relative_to(ROOT / "src" / "foundry_v2").parts[:-1]))
    if folder == "integrations":
        return ".".join(("integrations", *path.relative_to(ROOT / "integrations").parts[:-1]))
    return ""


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
    """Return AST nodes evaluated at module import time (class bodies, decorators, defaults; excluding function bodies)."""
    nodes: list[ast.AST] = []

    def _walk(node: ast.AST) -> None:
        nodes.append(node)
        body = set(node.body) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ()
        for child in ast.iter_child_nodes(node):
            if child not in body:
                _walk(child)

    for top in tree.body:
        _walk(top)
    return nodes


def _scan_private_attrs(tree: ast.AST, pkg: str) -> set[str]:
    aliases = _collect_aliases(tree, pkg)
    hits: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
            if (parent := _dotted_name(node.value, aliases)) and parent.startswith(("foundry_v2.", "scripts.", "integrations.")):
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
                if folder == "scripts" and alias.name.startswith("scripts"):
                    script_cross.add((rel, alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name.startswith("_") and not alias.name.startswith("__"):
                    private_imports.add((rel, f"{mod}.{alias.name}"))
                if folder == "src/foundry_v2" and node.module and node.module.startswith("scripts"):
                    src_to_scripts.add((rel, f"{node.module}.{alias.name}"))
                if folder == "scripts" and node.module and node.module.startswith("scripts"):
                    script_cross.add((rel, f"{node.module}.{alias.name}"))
        elif isinstance(node, ast.Call):
            for root in _imported_roots(node, aliases):
                if root == "scripts" or root.startswith("dynamic:scripts"):
                    if folder == "src/foundry_v2":
                        src_to_scripts.add((rel, root))
                    elif folder == "scripts":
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
    for idx in range(6):
        assert re.search(rf"^### M{idx}\b", milestones, re.MULTILINE), f"Missing M{idx} in MILESTONES.md"


def test_experiments_retired_wheel_clean_and_makefile_updated(tmp_path: Path) -> None:
    assert not (ROOT / "experiments").exists(), "experiments/ must be deleted in M3"
    assert not (ROOT / "src" / "foundry_v2" / "train").exists(), "src/foundry_v2/train/ retired in M8a Route A"
    assert not (ROOT / "src" / "foundry_v2" / "rsi").exists(), "src/foundry_v2/rsi/ retired in M8a Route A"
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == ["src/foundry_v2"]

    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "ruff check src benchmarks scripts integrations tests" in makefile
    assert "mypy src benchmarks scripts integrations" in makefile
    assert "experiments" not in makefile
    assert ".artifacts/v22_" not in makefile

    # Subprocess wheel-isolation test: PYTHONPATH=src only, cwd=tmp_path (repo root NOT on sys.path!).
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "foundry_v2.cli", "verify-freeze"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert '"task_count": 40' in proc.stdout

    offenders: list[tuple[str, str]] = []
    for folder in ("src/foundry_v2", "scripts"):
        for path in _iter_py(folder):
            pkg = _module_pkg(folder, path)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            aliases = _collect_aliases(tree, pkg)
            for node in ast.walk(tree):
                roots = _imported_roots(node, aliases)
                if any(
                    r in {"experiments", "integrations"} or r.startswith(("dynamic:experiments", "dynamic:integrations"))
                    for r in roots
                ):
                    offenders.append((path.relative_to(ROOT).as_posix(), f"line {getattr(node, 'lineno', 0)}"))
    assert not offenders, f"src/scripts must never import experiments/ or integrations/: {offenders}"


def test_cpu_import_and_gpu_isolation() -> None:
    forbidden = sorted(GPU_PACKAGES | EXTERNAL_RL_PACKAGES)
    env = {**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT}"}
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, foundry_v2, foundry_v2.publish, foundry_v2.publish.session, "
                "foundry_v2.publish.verl_adapter, foundry_v2.cli; "
                "assert 'foundry_v2.env_gen.clinic_adapter' not in sys.modules, 'publish/cli must import clinic_adapter lazily'; "
                "import foundry_v2.eval, foundry_v2.eval.checkpoint, foundry_v2.eval.metrics, "
                "foundry_v2.eval.scorecard, foundry_v2.eval.rollout, "
                "integrations.trl.common, integrations.trl.sft_trl, integrations.trl.dpo_trl, "
                "integrations.trl.grpo_trl, integrations.verl.bridge, integrations.llamafactory.export_dataset; "
                f"bad = set({forbidden!r}) & set(sys.modules); "
                "assert not bad, f'GPU/external-RL modules loaded on import: {sorted(bad)}'"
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
    external_rl_violations: list[tuple[str, str]] = []
    for path in _iter_py("src/foundry_v2"):
        rel = path.relative_to(ROOT / "src" / "foundry_v2").as_posix()
        pkg = _module_pkg("src/foundry_v2", path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _collect_aliases(tree, pkg)
        for init_node in _module_init_nodes(tree):
            for root in _imported_roots(init_node, aliases):
                norm = root.removeprefix("dynamic:").split(".")[0]
                if norm in GPU_PACKAGES:
                    top_level_violations.append((rel, root))
        for node in ast.walk(tree):
            for root in _imported_roots(node, aliases):
                norm = root.removeprefix("dynamic:").split(".")[0]
                if norm in EXTERNAL_RL_PACKAGES:
                    external_rl_violations.append((rel, root))
                if not rel.startswith(_LAZY_GPU_LAYERS) and norm in GPU_PACKAGES:
                    zero_gpu_violations.append((rel, root))
    for path in _iter_py("integrations"):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _collect_aliases(tree, _module_pkg("integrations", path))
        for init_node in _module_init_nodes(tree):
            for root in _imported_roots(init_node, aliases):
                norm = root.removeprefix("dynamic:").split(".")[0]
                if norm in (GPU_PACKAGES | EXTERNAL_RL_PACKAGES):
                    top_level_violations.append((rel, root))
    assert not top_level_violations, f"Module-init GPU/RL imports forbidden: {top_level_violations}"
    assert not zero_gpu_violations, f"GPU imports forbidden outside {_LAZY_GPU_LAYERS}: {zero_gpu_violations}"
    assert not external_rl_violations, f"External RL libs forbidden anywhere in src/ (NO-06): {external_rl_violations}"


def test_clinic_ops_freeze_intact() -> None:
    manifest = verify_clinic_freeze(ROOT / "benchmarks" / "clinic_ops")
    assert manifest["task_count"] == 40


def test_no_english_reason_substring_matching_or_deleted_shims() -> None:
    deleted_tokens = (
        "append_episode_jsonl", "_looks_like_id", "strict_public_closure", "PRIVATE_FIELDS",
        "v3_manifest.json", "synthesis_manifest.json", "live-discovery-snapshot/1", "discovery-snapshot/1",
        "export_contrastive_dpo", "train_qlora_3060", "train_dpo_3060", "eval_local_qwen",
        "scripts.eval_clinic", "eval_clinic.py", "summarize_gpu_results", "run_rsi_e2e", "grpo_rlvr", "train_metadata.json",
        "foundry_v2.train", "foundry_v2.rsi", "DeficitSpec", "compile_matched_requests",
        "rsi_manifest", "check_budget_match", "diagnose_episodes", "parse_prescription",
        "wilson_lower_bound", "choose_training_groups",
    )
    reason_match_re = re.compile(r'["\'](?:forbidden write|blind retry|duplicate write)[^"\']*["\']\s+in\s+\w*reason', re.I)
    offenders: list[tuple[str, str]] = []
    for folder in ("src/foundry_v2", "scripts", "integrations"):
        for path in _iter_py(folder):
            rel = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            for tok in deleted_tokens:
                if tok in text:
                    offenders.append((rel, f"deleted token: {tok}"))
            if reason_match_re.search(text):
                offenders.append((rel, "English-reason substring matching"))
    assert not offenders, f"Clean-break / typed FailureCode violations: {offenders}"


def test_zero_coupling_debt_budgets() -> None:
    totals: dict[str, set[tuple[str, str]]] = {
        "private": set(),
        "private_attrs": set(),
        "script_cross": set(),
        "src_to_scripts": set(),
        "domains": set(),
    }
    for folder in ("src/foundry_v2", "scripts", "integrations"):
        for path in _iter_py(folder):
            rel = path.relative_to(ROOT).as_posix()
            pkg = _module_pkg(folder, path)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            found = _scan_file_couplings(tree, folder=folder, rel=rel, pkg=pkg)
            for key, items in found.items():
                totals[key].update(items)

    assert totals["private"] <= _PREEXISTING_PRIVATE_IMPORTS, f"Cross-module private imports: {sorted(totals['private'])}"
    assert totals["private_attrs"] <= _PREEXISTING_PRIVATE_ATTR_ACCESSES, f"Private attr accesses: {sorted(totals['private_attrs'])}"
    assert totals["script_cross"] <= _PREEXISTING_SCRIPT_CROSS_IMPORTS, f"Script cross-imports: {sorted(totals['script_cross'])}"
    assert totals["src_to_scripts"] <= _PREEXISTING_SRC_TO_SCRIPTS, f"src->scripts imports: {sorted(totals['src_to_scripts'])}"
    assert totals["domains"] <= _PREEXISTING_DOMAIN_LITERALS, f"Hardcoded domain literals: {sorted(totals['domains'])}"


def test_m3_single_implementations_and_zero_underused_protocols() -> None:
    """Route-A single-implementation invariants: zero in-src masked logp, 1 Qwen driver/parser, 1 DPO builder, 0 <2-impl Protocol/ABC."""
    masked_logp_fns: list[str] = []
    qwen_parser_modules: set[str] = set()
    dpo_builder_fns: list[str] = []
    abcs: list[str] = []
    protocols: dict[str, tuple[str, set[str]]] = {}
    all_classes: list[tuple[str, ast.ClassDef]] = []

    for folder in ("src/foundry_v2", "scripts", "benchmarks"):
        for path in _iter_py(folder):
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    all_classes.append((rel, node))
                    if folder == "src/foundry_v2":
                        bases = [ast.unparse(b) for b in node.bases]
                        if any(b == "ABC" or b.endswith(".ABC") for b in bases):
                            abcs.append(f"{rel}:{node.name}")
                        if any(b == "Protocol" or b.endswith(".Protocol") for b in bases):
                            methods = {
                                item.name for item in node.body
                                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                            }
                            protocols[node.name] = (rel, methods)
                if folder in ("src/foundry_v2", "scripts") and isinstance(node, ast.FunctionDef):
                    src = ast.unparse(node)
                    if "last_hidden_state" in src and ("lm_head" in src or "get_output_embeddings" in src):
                        masked_logp_fns.append(f"{rel}::{node.name}")
                    if "parse_qwen_reply" in node.name or ("_TOOL_START" in src and "raw_decode" in src):
                        qwen_parser_modules.add(rel)
                    if node.name != "first_divergence_index" and (
                        "build_contrastive_dpo_pairs" in node.name or ("first_divergence_index" in src and "rejected" in src)
                    ):
                        dpo_builder_fns.append(f"{rel}::{node.name}")

    # 1. Zero hand-rolled masked logp kernels in src/foundry_v2/ (Route A)
    assert masked_logp_fns == [], f"Built-in training logp kernels retired from src/: {masked_logp_fns}"

    # 2. Single Qwen parser / rollout module
    assert qwen_parser_modules == {"src/foundry_v2/eval/rollout.py"}, qwen_parser_modules
    qwen_drivers = [f"{rel}:{cls.name}" for rel, cls in all_classes if "QwenDriver" in cls.name]
    assert set(qwen_drivers) == {"src/foundry_v2/eval/rollout.py:LocalQwenDriver"}, qwen_drivers

    # 3. Single canonical DPO pair builder
    assert dpo_builder_fns == ["src/foundry_v2/publish/dpo.py::build_contrastive_dpo_pairs"], dpo_builder_fns

    # 4. Zero ABCs and zero <2-impl Protocols in src/foundry_v2/
    assert abcs == [], f"ABC classes forbidden: {abcs}"
    for proto_name, (proto_rel, req_methods) in protocols.items():
        if proto_name == "EnvironmentFactory" and req_methods == {"__call__"}:
            # Callable protocols (EnvironmentFactory) verified via concrete factory defs across distinct modules.
            impl_modules = {
                path.relative_to(ROOT).as_posix()
                for path in _iter_py("src/foundry_v2")
                if "def env_factory(" in path.read_text(encoding="utf-8")
                or "def build(" in path.read_text(encoding="utf-8") and "work_db" in path.read_text(encoding="utf-8")
            }
            assert len(impl_modules) >= 2, f"Protocol {proto_name} ({proto_rel}) has <2 implementations: {impl_modules}"
        else:
            impls = [
                f"{rel}:{cls.name}"
                for rel, cls in all_classes
                if cls.name != proto_name
                and req_methods <= {
                    item.name for item in cls.body
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
            ]
            assert len(impls) >= 2, f"Protocol {proto_name} ({proto_rel}) has <2 concrete implementations: {impls}"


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

    dyn_gpu = ast.parse("import importlib\nimportlib.import_module(f'torch.{x}')\n")
    dyn_roots = [r.removeprefix("dynamic:").split(".")[0] for n in ast.walk(dyn_gpu)
                 for r in _imported_roots(n, _collect_aliases(dyn_gpu, "foundry_v2"))]
    assert "torch" in dyn_roots

    for snippet in (
        "class Bad:\n    import torch\n",
        "import importlib\n@importlib.import_module('torch')\nclass Bad2: pass\n",
        "import importlib\ndef f(x=importlib.import_module('torch')): pass\n",
    ):
        tree = ast.parse(snippet)
        aliases_snippet = _collect_aliases(tree, "foundry_v2")
        roots = [r.removeprefix("dynamic:").split(".")[0] for n in _module_init_nodes(tree)
                 for r in _imported_roots(n, aliases_snippet)]
        assert "torch" in roots, snippet
