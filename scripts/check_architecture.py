#!/usr/bin/env python3
"""Enforce AST statement budgets, function complexity caps, and Foundry's downward dependencies."""

import ast
from collections import Counter
from collections.abc import Iterator, Mapping
from importlib.util import resolve_name
from pathlib import Path

RUNTIME = frozenset({"types", "spec_pack", "snapshot", "proxy", "episodes", "run_bundle", "verifier", "runner", "mcp"})
DRIVERS = frozenset({"openai_driver"})
LAYERS = ("runtime", "env_gen", "drivers", "task_spec", "task_gen", "publish", "eval", "entrypoints")
STMT_LIMITS = {
    "trust_core": 4000,
    "env_gen": 2800,
    "drivers": 200,
    "task_gen_discovery": 2200,
    "task_gen_live": 650,
    "publish": 2400,
    "eval": 1200,
    "entrypoints": 450,
    "scripts": 600,
    "integrations": 1500,
}
MAX_FN_STMTS = 120
FN_STMT_ALLOWLIST: dict[tuple[str, str], int] = {}
LIVE_PATH = Path("task_gen/verbalize.py")
LIVE_MODULE = "foundry_v2.task_gen.verbalize"
PROVIDER_FREE_ENV_GEN = frozenset({
    Path("env_gen/mechanism_graph.py"),
    Path("env_gen/loader.py"),
    Path("env_gen/clinic_adapter.py"),
    Path("env_gen/qualify.py"),
    Path("env_gen/discovery.py"),
})
UPWARD = {
    "runtime": {"env_gen", "openai_driver", "task_spec", "task_gen", "publish", "eval", "cli"},
    "env_gen": {"openai_driver", "task_spec", "task_gen", "publish", "eval", "cli"},
    "drivers": {"task_spec", "task_gen", "publish", "eval", "cli"},
    "task_spec": {"openai_driver", "task_gen", "publish", "eval", "cli"},
    "task_gen": {"publish", "eval", "cli"},
    "publish": {"eval", "cli"},
    "eval": {"cli"},
}
LLM_CLIENTS = {
    "anthropic", "cohere", "google.genai", "google.generativeai", "langchain", "langchain_openai",
    "litellm", "mistralai", "ollama", "openai", "transformers",
}


def _argument(node: ast.Call, index: int, name: str) -> ast.expr | None:
    return node.args[index] if index < len(node.args) else next((k.value for k in node.keywords if k.arg == name), None)


def _literal(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _resolve(name: str, package: str | None) -> str | None:
    if not name.startswith("."):
        return name
    try:
        return resolve_name(name, package) if package else None
    except ImportError:
        return None


_SCOPE_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
type Scope = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _scope_nodes(node: ast.AST) -> Iterator[ast.AST]:
    yield node
    for child in ast.iter_child_nodes(node):
        # Defaults, decorators and bases run in the enclosing scope.
        if not isinstance(node, _SCOPE_DEFINITIONS) or child not in node.body:
            yield from _scope_nodes(child)


def _imports(tree: Scope, package: str, inherited: Mapping[str, str] | None = None) -> Iterator[tuple[ast.stmt | ast.expr, str | None]]:
    outer = {"__import__": "builtins.__import__"} if inherited is None else inherited
    aliases = dict(outer)
    nodes = [node for stmt in tree.body for node in _scope_nodes(stmt)]
    if isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for arg in ast.iter_child_nodes(tree.args):
            if isinstance(arg, ast.arg):
                aliases.pop(arg.arg, None)
    for node in nodes:
        if isinstance(node, _SCOPE_DEFINITIONS):
            aliases.pop(node.name, None)
    for node in nodes:
        if isinstance(node, ast.Import):
            for name in node.names:
                aliases[name.asname or name.name.split(".")[0]] = name.name if name.asname else name.name.split(".")[0]
                yield node, name.name
        elif isinstance(node, ast.ImportFrom):
            module = _resolve("." * node.level + (node.module or ""), package)
            for name in node.names:
                target = f"{module}.{name.name}" if module else None
                if target is not None:
                    aliases[name.asname or name.name] = target
                yield node, target

    def qualified(node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return aliases.get(node.id)
        if isinstance(node, ast.Attribute) and (parent := qualified(node.value)):
            return f"{parent}.{node.attr}"
        return None

    for node in nodes:
        if isinstance(node, _SCOPE_DEFINITIONS):
            # Method and nested class bodies close over enclosing functions, not class namespaces.
            yield from _imports(node, package, outer if isinstance(tree, ast.ClassDef) else aliases)
        if isinstance(node, ast.Attribute):
            target = qualified(node)
            if target and _provider(target):
                yield node, target
        if not isinstance(node, ast.Call):
            continue
        func = qualified(node.func)
        if func not in {"builtins.__import__", "importlib.import_module"}:
            continue
        module_name = _literal(_argument(node, 0, "name"))
        if module_name is None:
            yield node, None
        elif func == "importlib.import_module":
            relative_to = _argument(node, 1, "package")
            explicit = package if isinstance(relative_to, ast.Name) and relative_to.id == "__package__" else _literal(relative_to)
            yield node, _resolve(module_name, explicit)
        else:
            level = _argument(node, 4, "level")
            hops = level.value if isinstance(level, ast.Constant) else (0 if level is None else None)
            if type(hops) is not int or hops < 0:
                yield node, None
                continue
            target = _resolve("." * hops + module_name, package)
            yield node, target
            fields = _argument(node, 3, "fromlist")
            if target and isinstance(fields, (ast.List, ast.Tuple)):
                yield from ((node, f"{target}.{part}") for field in fields.elts if (part := _literal(field)) is not None)


def _provider(target: str) -> bool:
    return target.rsplit(".", 1)[-1] in {"OpenAIChatDriver", "OpenAIJSONBackend", "CodeGenBackend", "BudgetTeacher"} or any(
        target == name or target.startswith(f"{name}.") for name in LLM_CLIENTS | {
            "foundry_v2.OpenAIChatDriver", "foundry_v2.*",
            "foundry_v2.openai_driver", "foundry_v2.runner.OpenAIChatDriver", "foundry_v2.runner.*",
            "foundry_v2.env_gen.backend", "foundry_v2.env_gen.OpenAIJSONBackend", "foundry_v2.env_gen.*",
            "foundry_v2.env_gen.CodeGenBackend", "foundry_v2.env_gen.CodeGenResponse", "foundry_v2.env_gen.FakeBackend",
            LIVE_MODULE,
        }
    )


def _is_loader_import(node: ast.stmt | ast.expr, target: str, package: str) -> bool:
    loader = "foundry_v2.env_gen.loader"
    if isinstance(node, ast.ImportFrom):
        module = _resolve("." * node.level + (node.module or ""), package)
        return module == loader and not target.endswith(".*")
    return target == loader


def _pipeline_imports(tree: ast.Module) -> dict[ast.AST, set[str]]:
    """Allow only the pipeline's type hint and its explicitly live-guarded dispatch."""
    allowed: dict[ast.AST, set[str]] = {}
    live_test = ast.dump(ast.parse("any((verbalizer_backend, teacher_factory, auditor_backend))", mode="eval").body)
    type_checking = any(isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module == "typing"
                        and any(alias.name == "TYPE_CHECKING" and alias.asname is None for alias in stmt.names)
                        for stmt in tree.body)
    type_checking &= not any(isinstance(node, ast.Name) and node.id == "TYPE_CHECKING" and isinstance(node.ctx, ast.Store)
                             for node in ast.walk(tree))
    for stmt in tree.body:
        if type_checking and isinstance(stmt, ast.If) and isinstance(stmt.test, ast.Name) and stmt.test.id == "TYPE_CHECKING":
            allowed.update((node, {f"{LIVE_MODULE}.JsonBackend"}) for node in stmt.body if isinstance(node, ast.ImportFrom))
        if isinstance(stmt, ast.FunctionDef) and stmt.name == "run_pipeline":
            for block in stmt.body:
                if not isinstance(block, ast.If):
                    continue
                test = block.test.value if isinstance(block.test, ast.NamedExpr) else block.test
                if ast.dump(test) == live_test:
                    allowed.update((node, {f"{LIVE_MODULE}.live_request_key", f"{LIVE_MODULE}.refine_families"})
                                   for node in block.body if isinstance(node, ast.ImportFrom))
    return allowed


def _violations(path: Path, source: bytes, layer: str, *, tree: ast.Module | None = None) -> Iterator[str]:
    parsed = tree if tree is not None else ast.parse(source, filename=path.as_posix())
    package = ".".join(("foundry_v2", *path.parts[:-1]))
    provider_free = (layer in {"runtime", "task_spec"} or path in PROVIDER_FREE_ENV_GEN
                     or (layer == "task_gen" and path != LIVE_PATH))
    pipeline_imports = _pipeline_imports(parsed) if path == Path("task_gen/pipeline.py") else {}
    for node, target in _imports(parsed, package):
        if target is None:
            if provider_free:
                yield f"{path}:{node.lineno}: {layer} imports forbidden dependency (unresolved dynamic import)"
            continue
        root, _, submodule = target.partition(".")
        subsystem = submodule.split(".", 1)[0] if root == "foundry_v2" else ""
        if (root in {"scripts", "integrations"} or subsystem in {"scripts", "integrations"}
                or subsystem in UPWARD.get(layer, ())
                or layer == "task_spec" and subsystem == "env_gen" and not _is_loader_import(node, target, package)
                or provider_free and _provider(target) and target not in pipeline_imports.get(node, ())):
            yield f"{path}:{node.lineno}: {layer} imports forbidden dependency {target}"


def _count_statements(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue
            count += 1
    return count


def _function_stmt_violations(rel_from_repo: Path, tree: ast.Module) -> list[str]:
    errors: list[str] = []
    rel_posix = rel_from_repo.as_posix()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body_stmts = _count_statements(node) - 1
            limit = FN_STMT_ALLOWLIST.get((rel_posix, node.name), MAX_FN_STMTS)
            if body_stmts > limit:
                errors.append(f"{rel_posix}:{node.lineno}: function {node.name} has {body_stmts} statements (limit {limit})")
    return errors


def _count_tree_dir(root: Path, rel_dir: str, counts: Counter[str], errors: list[str]) -> int:
    total = 0
    target = root / rel_dir
    if target.is_dir():
        for file in sorted(target.rglob("*.py")):
            tree = ast.parse(file.read_bytes(), filename=file.as_posix())
            total += _count_statements(tree)
            errors.extend(_function_stmt_violations(file.relative_to(root), tree))
    counts[rel_dir] = total
    return total


def audit(root: Path) -> tuple[dict[str, int], list[str]]:
    core = root / "src" / "foundry_v2"
    counts: Counter[str] = Counter(dict.fromkeys(LAYERS, 0))
    errors: list[str] = []
    for file in sorted(core.rglob("*.py")):
        relative = file.relative_to(core)
        top = relative.parts[0] if len(relative.parts) > 1 else relative.stem
        layer = (
            "runtime" if top in RUNTIME else
            "drivers" if top in DRIVERS else
            top if top in LAYERS else
            "entrypoints"
        )
        source = file.read_bytes()
        tree = ast.parse(source, filename=relative.as_posix())
        stmts = _count_statements(tree)
        counts[layer] += stmts
        if layer == "task_gen":
            counts["task_gen_live" if relative == LIVE_PATH else "task_gen_discovery"] += stmts
        errors.extend(_violations(relative, source, layer, tree=tree))
        errors.extend(_function_stmt_violations(file.relative_to(root), tree))
    counts["core"] = sum(counts[layer] for layer in LAYERS)
    counts["trust_core"] = counts["runtime"] + counts["task_spec"]
    scripts_stmts = _count_tree_dir(root, "scripts", counts, errors)
    _count_tree_dir(root, "integrations", counts, errors)
    counts["production"] = counts["core"] + scripts_stmts
    if any(not counts[layer] for layer in LAYERS):
        errors.append("missing source files for one or more layers")
    errors.extend(f"{name}: {counts[name]} statements exceeds {limit}" for name, limit in STMT_LIMITS.items()
                  if counts[name] > limit)
    return dict(counts), errors


def main() -> int:
    counts, errors = audit(Path(__file__).resolve().parents[1])
    for name, value in counts.items():
        limit = f" (limit {STMT_LIMITS[name]})" if name in STMT_LIMITS else ""
        print(f"{name}: {value} statements{limit}")
    print("\n".join(errors) if errors else "AST dependency checks and statement limits passed")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
