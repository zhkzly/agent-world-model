#!/usr/bin/env python3
"""Enforce physical Python line budgets and Foundry's downward dependencies."""

import ast
from collections import Counter
from collections.abc import Iterator, Mapping
from importlib.util import resolve_name
from pathlib import Path

RUNTIME = frozenset({"types", "spec_pack", "snapshot", "proxy", "episodes", "verifier", "runner", "mcp"})
LAYERS = ("runtime", "env_gen", "task_spec", "task_gen", "rsi", "entrypoints")
LEGACY_TASK_GEN = ("proposer.py", "synthesizer.py")
LIMITS = {"trust_core": 3000, "env_gen": 2000, "task_gen_v4": 2000, "legacy_task_gen": 520, "rsi": 1000, "entrypoints": 300}
UPWARD = {
    "runtime": {"env_gen", "task_spec", "task_gen", "rsi", "cli"},
    "env_gen": {"task_spec", "task_gen", "rsi", "cli"},
    "task_spec": {"task_gen", "rsi", "cli"},
    "task_gen": {"rsi", "cli"},
    "rsi": {"cli"},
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
    return any(target == name or target.startswith(f"{name}.") for name in LLM_CLIENTS | {
        "foundry_v2.OpenAIChatDriver", "foundry_v2.*",
        "foundry_v2.openai_driver", "foundry_v2.runner.OpenAIChatDriver", "foundry_v2.runner.*",
        "foundry_v2.env_gen.backend", "foundry_v2.env_gen.OpenAIJSONBackend", "foundry_v2.env_gen.*",
        "foundry_v2.env_gen.CodeGenBackend", "foundry_v2.env_gen.CodeGenResponse", "foundry_v2.env_gen.FakeBackend",
    })

def _is_loader_import(node: ast.stmt | ast.expr, target: str, package: str) -> bool:
    loader = "foundry_v2.env_gen.loader"
    if isinstance(node, ast.ImportFrom):
        module = _resolve("." * node.level + (node.module or ""), package)
        return module == loader and not target.endswith(".*")
    return target == loader

def _violations(path: Path, source: bytes, layer: str) -> Iterator[str]:
    tree = ast.parse(source, filename=path.as_posix())
    package = ".".join(("foundry_v2", *path.parts[:-1]))
    cli_scripts = {node for block in tree.body if path == Path("cli.py") and isinstance(block, ast.FunctionDef)
                   and block.name in {"main", "_verify_freeze"} for node in ast.walk(block)}
    legacy_driver = {node for block in tree.body if path == Path("runner.py") and (
        isinstance(block, ast.FunctionDef) and block.name == "__getattr__"
        or isinstance(block, ast.If) and isinstance(block.test, ast.Name) and block.test.id == "TYPE_CHECKING")
        for node in ast.walk(block) if isinstance(node, ast.ImportFrom)}
    provider_free = layer in {"runtime", "task_spec"} or path == Path("env_gen/mechanism_graph.py")
    for node, target in _imports(tree, package):
        if target is None:
            if provider_free:
                yield f"{path}:{node.lineno}: {layer} imports forbidden dependency (unresolved dynamic import)"
            continue
        root, _, submodule = target.partition(".")
        subsystem = submodule.split(".", 1)[0] if root == "foundry_v2" else ""
        if ((root == "scripts" or subsystem == "scripts") and node not in cli_scripts
                or subsystem in UPWARD.get(layer, ())
                or layer == "task_spec" and subsystem == "env_gen" and not _is_loader_import(node, target, package)
                or provider_free and _provider(target)
                and not (node in legacy_driver and target == "foundry_v2.openai_driver.OpenAIChatDriver")):
            yield f"{path}:{node.lineno}: {layer} imports forbidden dependency {target}"


def audit(root: Path) -> tuple[dict[str, int], list[str]]:
    core = root / "src" / "foundry_v2"
    counts: Counter[str] = Counter(dict.fromkeys((*LAYERS, "task_gen_v4", "legacy_task_gen"), 0))
    errors: list[str] = []
    for file in sorted(core.rglob("*.py")):
        relative = file.relative_to(core)
        top = relative.parts[0] if len(relative.parts) > 1 else relative.stem
        layer = "runtime" if top in RUNTIME else top if top in LAYERS else "entrypoints"
        source = file.read_bytes()
        lines = len(source.splitlines())
        counts[layer] += lines
        if layer == "task_gen":
            counts["legacy_task_gen" if tuple(relative.parts) in {
                ("task_gen", filename) for filename in LEGACY_TASK_GEN} else "task_gen_v4"] += lines
        errors.extend(_violations(relative, source, layer))
    counts["core"] = sum(counts[layer] for layer in LAYERS)
    counts["trust_core"] = counts["runtime"] + counts["task_spec"]
    counts["scripts"] = sum(len(p.read_bytes().splitlines()) for p in (root / "scripts").rglob("*.py"))
    counts["production"] = counts["core"] + counts["scripts"]
    if any(not counts[layer] for layer in LAYERS):
        errors.append("missing source files for one or more layers")
    errors.extend(f"{name}: {counts[name]} physical lines exceeds {limit}" for name, limit in LIMITS.items()
                  if counts[name] > limit)
    return dict(counts), errors


def main() -> int:
    counts, errors = audit(Path(__file__).resolve().parents[1])
    for name, value in counts.items():
        limit = f" (limit {LIMITS[name]})" if name in LIMITS else ""
        print(f"{name}: {value} physical lines{limit}")
    print("\n".join(errors) if errors else "AST dependency checks and LOC limits passed")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
