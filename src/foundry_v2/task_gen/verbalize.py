"""Refine complete families with independently metered, public model requests."""

import ast
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from fcntl import LOCK_EX, flock
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter
from typing import Any, Literal, Protocol, cast

from openai import APIError

from foundry_v2.env_gen.backend import CodeGenResponse, strict_json_object
from foundry_v2.env_gen.loader import LoadedEnvironment, workspace_texts
from foundry_v2.episodes import TurnCall
from foundry_v2.openai_driver import OpenAIChatDriver
from foundry_v2.runner import DriverDecision, PolicyDriver, ScriptedDriver
from foundry_v2.spec_pack import SpecPack
from foundry_v2.task_spec import contracts, replay
from foundry_v2.task_spec.blueprint import OutputSpec, ProcessSpec, SynthesisRequest, TaskBlueprint
from foundry_v2.task_spec.screen import DriverFactory, ScreenResult, prompt_is_clean, screen_task
from foundry_v2.types import JSONObject, JSONValue, ToolSpec, canonical_json_bytes

from .admission import Accepted, rewritten_targets_are_unique
from .diversity import FactorPair, Selection, factor_pairs, refill_selection, relevant_seed_rows
from .explore import CLOCK
from .grounding import operand_tokens

DEFAULT_MODEL = "gpt-6.2-sol"
type Role = Literal["verbalizer", "teacher", "blind_auditor"]
ROLES: tuple[Role, ...] = ("verbalizer", "teacher", "blind_auditor")
VERBALIZER = (
    'Rewrite all drafts jointly as ordinary business requests. Return JSON {"viable":bool,"reason":str,"instructions":'
    '{member_id:str}}. If incoherent, use viable=false and an empty instructions object. On success return every member. '
    "Keep all distinguishing natural clues, requested values and reference strings verbatim. Preserve the requested "
    "operation. Omit internal IDs, tool recipes, testing terminology and suggested outcomes. For boundary_twins use "
    "identical words, changing only the contrasted numeric operand (keep digits). For clock twins use identical instructions. "
    "For transfers, describe each location after its role label, or say 'from' the source 'to' the destination."
)
AUDITOR = (
    'Compare every case against its policy, requested operation, prestate, public actions and observed changes. '
    'Pass only if all cases are publicly resolvable and every outcome and durable effect conforms to the request and policy. '
    'Return JSON {"verdict":"pass"|"fail","reason":str,"issues":[str,...]}.'
)
GATEWAY = "Return this JSON object verbatim, preserving every original field name and string value. Output only JSON."
SENSITIVE_IDENTIFIER = re.compile(r"\b(?:request_key|client_ref|idempotency(?:_\w+)?|(?:\w+_)?email(?:_address)?)\b")
EMAIL_LITERAL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
REDACTION = re.compile(r"\[(?:redacted[^\]]*|masked[^\]]*|密钥|邮箱)\]|<redacted[^>]*>", re.I)
BLIND_FIELDS = {"policy_text", "instruction", "seed_db_rows", "seed_workspace_documents", "reset_observation", "turns", "observed_diff"}
_PRIVATE_KEYS = (set(contracts.CandidateTrusted.__dataclass_fields__) | set(contracts.IsolatedRefusalProbe.__dataclass_fields__)
                 | set(ProcessSpec.__dataclass_fields__) | set(OutputSpec.__dataclass_fields__)
                 | {"process_spec", "processspec", "allowed_writes", "state_assertions", "allowed_workspace_writes", "workspace_assertions",
                    "fault_mode", "fault_rules", "output_spec", "signature_4d", "tool_subgraph", "read_write_pattern", "primary_entities"})
# These names are also part of public tool calls or ordinary domain text.
PRIVATE_FIELDS = re.compile(r"\b(?:" + "|".join(sorted(_PRIVATE_KEYS - {"tool_name", "arguments", "mode"})) + r")\b", re.I)
JSON_ESCAPE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')

def _contains_token(value: JSONValue, pattern: re.Pattern[str]) -> bool:
    if isinstance(value, dict):
        return any(_contains_token(k, pattern) or _contains_token(v, pattern) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_token(item, pattern) for item in value)
    # Decode JSON escapes even inside embedded or repeatedly encoded document text.
    while isinstance(value, str):
        if pattern.search(value):
            return True
        decoded = JSON_ESCAPE.sub(lambda match: json.loads(f'"{match[0]}"'), value)
        if decoded == value:
            break
        value = decoded
    return False

class JsonBackend(Protocol):
    def complete_json(self, system: str, user: str, *, max_completion_tokens: int | None = None) -> CodeGenResponse: ...

class RefinementRejected(ValueError):
    """A family failed a live gate."""

@dataclass(slots=True)
class RoleUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    unmetered: bool = False

class TokenBudget:
    """Serialize bounded requests and account for their reported usage by role."""

    def __init__(self, limit: int | None = None) -> None:
        if limit is not None and limit < 0:
            raise ValueError("max_llm_tokens must be nonnegative")
        self.limit = limit
        self.usage = {role: RoleUsage() for role in ROLES}
        self._lock = Lock()

    def call[T: (CodeGenResponse, DriverDecision)](
        self, role: Role, payload: object, send: Callable[[int | None], T], *, maximum: int = 4096,
    ) -> T:
        # UTF-8 bytes plus framing conservatively bound the visible prompt for the chat routes.
        prompt_bound = len(json.dumps(payload, ensure_ascii=False).encode()) + 256
        with self._lock:
            ceiling = None
            if self.limit is not None:
                spent = sum(u.prompt_tokens + u.completion_tokens for u in self.usage.values())
                ceiling = min(maximum, self.limit - spent - prompt_bound)
                if ceiling < 1 or any(u.unmetered for u in self.usage.values()):
                    raise RefinementRejected("token_budget_exhausted")
            usage = self.usage[role]
            usage.calls += 1
            start = perf_counter()
            try:
                result = send(ceiling)
            except BaseException:
                usage.unmetered = True
                raise
            finally:
                usage.latency_s += perf_counter() - start
            if result.prompt_tokens < 0 or result.completion_tokens < 0:
                usage.unmetered = True
                raise RefinementRejected(f"{role}:provider_budget_or_usage")
            usage.prompt_tokens += result.prompt_tokens
            usage.completion_tokens += result.completion_tokens
            usage.unmetered |= not result.metered
            if ceiling is not None and (not result.metered or result.completion_tokens > ceiling
                                        or result.prompt_tokens > prompt_bound):
                usage.unmetered = True
                raise RefinementRejected(f"{role}:provider_budget_or_usage")
            return result

    def report(self) -> dict[Role, dict[str, Any]]:
        with self._lock:
            return {role: asdict(usage) for role, usage in self.usage.items()}

class BudgetTeacher(OpenAIChatDriver):
    def __init__(self, budget: TokenBudget | None = None, **options: Any) -> None:
        super().__init__(**({"max_turns": 8} | options))
        self.budget = budget or TokenBudget()

    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        previous = self._max_tokens

        def send(ceiling: int | None) -> DriverDecision:
            self._max_tokens = ceiling or previous
            try:
                return super(BudgetTeacher, self).next_decision(prior_results)
            finally:
                self._max_tokens = previous

        try:
            return self.budget.call("teacher", [self._messages, self._tools, [asdict(c) for c in prior_results]],
                                    send, maximum=previous)
        except RefinementRejected as exc:
            return DriverDecision(defect_owner="provider", defect_code=str(exc))

def _complete(backend: JsonBackend, role: Role, budget: TokenBudget, recipe: str, payload: JSONObject,
              *, maximum: int = 4096) -> JSONObject:
    user = canonical_json_bytes(payload).decode()
    try:
        response = budget.call(role, [recipe, user],
                               lambda cap: backend.complete_json(recipe, user, max_completion_tokens=cap)
                               if cap is not None else backend.complete_json(recipe, user), maximum=maximum)
    except APIError as exc:
        raise RefinementRejected(f"{role}:provider:{type(exc).__name__}") from exc
    try:
        if response.finish_reason not in (None, "stop"):
            raise ValueError(f"incomplete response ({response.finish_reason})")
        reply = strict_json_object(response.content)
    except (ValueError, RecursionError) as exc:
        code = "audit_failed:gateway_redacted" if _contains_token(response.content, REDACTION) else f"{role}:invalid_json"
        raise RefinementRejected(code) from exc
    if _contains_token(reply, REDACTION):
        raise RefinementRejected("audit_failed:gateway_redacted")
    return reply

@dataclass(frozen=True, slots=True)
class GatewayCheckResult:
    ok: bool
    redacted_tokens: tuple[str, ...] = ()
    error: str | None = None

def gateway_samples(pack: SpecPack, public_text: str = "") -> dict[str, str]:
    """Build an inert probe from public field names and sample address formats."""
    text = json.dumps(pack.to_dict(), ensure_ascii=False, sort_keys=True) + "\n" + public_text
    samples = {field: "foundry-g6@example.test" if "email" in field else f"foundry-g6-{i}"
               for i, field in enumerate(sorted(set(SENSITIVE_IDENTIFIER.findall(text))))}
    samples.update({f"address_example_{i}": email for i, email in enumerate(sorted(set(EMAIL_LITERAL.findall(text)))[:2])})
    return samples

def check_gateway_roundtrip(backend: JsonBackend, samples: Mapping[str, str], *, budget: TokenBudget | None = None,
                            role: Role = "blind_auditor") -> GatewayCheckResult:
    if not samples:
        return GatewayCheckResult(True)
    expected: JSONObject = {**samples, "ordinary_value": "control"}
    try:
        reply = _complete(backend, role, budget or TokenBudget(), GATEWAY, expected, maximum=512)
    except (ValueError, TypeError) as exc:
        return GatewayCheckResult(False, tuple(sorted(samples)), str(exc))
    changed = tuple(key for key in expected if reply.get(key) != expected[key])
    return GatewayCheckResult(True) if reply == expected else GatewayCheckResult(False, changed, "echo mismatch")

def _digest(data: object) -> str:
    return contracts.sha256(canonical_json_bytes(contracts._normalize(data)))

@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        flock(lock, LOCK_EX)
        yield

def _atomic_write(path: Path, data: bytes) -> None:
    with TemporaryDirectory(dir=path.parent) as temp:
        working = Path(temp) / path.name
        working.write_bytes(data)
        working.replace(path)

def _model(backend: JsonBackend | None) -> str | None:
    return getattr(backend, "model", type(backend).__qualname__) if backend is not None else None

def verbalize_family(family: contracts.CandidateFamily, drafts: Mapping[str, str], policies: Mapping[str, str],
                     backend: JsonBackend, *, budget: TokenBudget | None = None, cache_dir: Path | None = None) -> dict[str, str]:
    """Only the public family, its natural drafts and effective policy enter the model request."""
    payload: JSONObject = {"family_id": family.family_id, "source_kind": family.source_kind, "members": [
        {"member_id": m.member_id, "changed_variable": m.changed_variable, "draft": drafts[m.member_id],
         "policy_text": policies[m.member_id]} for m in family.members]}
    key = _digest([_model(backend), VERBALIZER, contracts.artifact_payload(family), dict(drafts), _digest(dict(policies))])

    def instructions(reply: JSONObject) -> dict[str, str]:
        rewritten = reply.get("instructions", {})
        if (reply.keys() - {"viable", "reason", "instructions"} or type(reply.get("viable")) is not bool
                or not isinstance(reply.get("reason"), str) or not isinstance(rewritten, dict)
                or rewritten.keys() != (drafts.keys() if reply["viable"] else set())
                or not all(isinstance(text, str) for text in rewritten.values())):
            raise RefinementRejected("verbalizer:invalid_verdict")
        return cast(dict[str, str], rewritten)

    def complete() -> JSONObject:
        return _complete(backend, "verbalizer", budget or TokenBudget(), VERBALIZER, payload)

    if cache_dir is None:
        result = instructions(complete())
    else:
        cache = cache_dir / "verbalize_cache.json"
        with _exclusive(cache):
            data = strict_json_object(cache.read_bytes()) if cache.exists() else {}
            if key not in data:
                instructions(reply := complete())
                data[key] = reply
                _atomic_write(cache, canonical_json_bytes(data) + b"\n")
            result = instructions(cast(JSONObject, data[key]))
    if not result:
        raise RefinementRejected("verbalizer:not_viable")
    return result

NUMBER = r"[-+]?\d+(?:\.\d+)?"
TOKENS = re.compile(rf"(?<!\w){NUMBER}(?!\w)|\w+|[^\w]")
QUANTITY = {"qty", "quantity"}
def _operands(text: str, field: str, *, action: str) -> dict[int, str]:
    label, exact = (r"(?:qty|quantity)" if field in QUANTITY else r"[\s_-]+".join(map(re.escape, field.split("_")))), r"(?:exactly|precisely|just|only)"
    anchor = rf"{label}\b(?:\s+(?:is|of))?\s*[:=]?\s*(?:{exact}\s+)?"
    if field in QUANTITY:
        anchor += rf"|(?:transfer|move|send|dispatch|reserve|request|{re.escape(action.rsplit('_', 1)[-1] or 'request')})(?:(?:\s+(?:of|(?:a\s+)?total\s+of))?(?:\s+{exact})?|\s+all)\s+"
    return operand_tokens(text, re.compile(rf"\b(?:{anchor})({NUMBER})(?![\w-]|\.\d)", re.I))

def _contrast(family: contracts.CandidateFamily, drafts: Mapping[str, str], rewritten: Mapping[str, str]) -> bool:
    if family.source_kind != "boundary_twin":
        return True
    def difference(texts: Mapping[str, str]) -> list[tuple[re.Match[str], re.Match[str]]] | None:
        first, second = (list(TOKENS.finditer(texts[m.member_id])) for m in family.members)
        return [(a, b) for a, b in zip(first, second, strict=True) if a[0] != b[0]] if len(first) == len(second) else None
    field = family.members[0].changed_variable
    expected, actual = difference(drafts), difference(rewritten)
    if field == CLOCK:
        return expected == actual == []
    if not field or expected is None or actual is None or len(expected) != 1 or len(actual) != 1:
        return False
    for member, before, after in zip(family.members, expected[0], actual[0], strict=True):
        draft, rewrite = drafts[member.member_id], rewritten[member.member_id]
        operands = partial(_operands, action=str(member.metadata.get("action", "")))
        old, new = operands(draft, field), operands(rewrite, field)
        if (old.get(before.start()) != before[0] or new.get(after.start()) != before[0]
                or sorted(old.values()) != sorted(new.values())):
            return False
        if field not in QUANTITY and sorted(operands(draft, "qty").values()) != sorted(operands(rewrite, "qty").values()):
            return False
    return True

class _TapeMeter:
    def __init__(self, driver: PolicyDriver, budget: TokenBudget) -> None:
        self.policy_spec, self.close = driver.policy_spec, driver.close
        self._driver, self._budget = driver, budget

    def start(self, system_prompt: str, instruction: str, reset_obs: JSONValue, tools: tuple[ToolSpec, ...]) -> None:
        self._context: list[object] = [system_prompt, instruction, reset_obs, tools]
        self._driver.start(system_prompt, instruction, reset_obs, tools)
    def next_decision(self, prior_results: tuple[TurnCall, ...]) -> DriverDecision:
        self._context.extend(asdict(c) for c in prior_results)
        try:
            result = self._budget.call("teacher", self._context, lambda _: self._driver.next_decision(prior_results))
        except RefinementRejected as exc:
            return DriverDecision(defect_owner="provider", defect_code=str(exc))
        self._context.append(asdict(result))
        return result

def screen_with_teacher(task: TaskBlueprint, loaded: LoadedEnvironment, factory: DriverFactory,
                        *, budget: TokenBudget | None = None) -> ScreenResult:
    def driver() -> PolicyDriver:
        policy = factory()
        if isinstance(policy, BudgetTeacher):
            if budget is not None:
                policy.budget = budget
        elif budget is not None:
            if isinstance(policy, OpenAIChatDriver):
                policy.close()
                raise ValueError("live screening requires BudgetTeacher for bounded OpenAI calls")
            return _TapeMeter(policy, budget)
        return policy
    return screen_task(task, loaded, driver, strict_public_closure=True, system_prompt=None, capture_effects=True)

def blind_case(task: TaskBlueprint, loaded: LoadedEnvironment, result: ScreenResult | None = None) -> JSONObject:
    seed = replay.effective_seed_path(task, loaded)
    anchors: dict[str, list[JSONObject]] = defaultdict(list)
    for entity in task.primary_entities:
        parts = entity.split("/", 2)
        if len(parts) == 3 and (keys := loaded.primary_keys.get(parts[1])):
            try:
                identifier = json.loads(parts[2])
            except ValueError:
                identifier = ast.literal_eval(parts[2])
            anchors[parts[1]].append(dict(zip(keys, identifier, strict=True)))
    clock = cast(str | None, (task.reset_start or {}).get("clock_utc"))
    workspace = replay.effective_workspace_path(seed, loaded)
    packet: JSONObject = {"policy_text": loaded.spec_pack.policy_text(clock), "instruction": task.instruction,
                          "seed_db_rows": cast(Any, relevant_seed_rows(seed, loaded.primary_keys, anchors)),
                          "seed_workspace_documents": {p.as_posix(): text for p, text in workspace_texts(workspace)} if workspace else {}}
    if result and (episode := result.episode):
        packet.update(reset_observation=episode.reset_observation, turns=episode.to_public_view()["turns"],
                      observed_diff=contracts._normalize({
                          "sql": [asdict(c) for c in result.observed_sql],
                          "workspace": [asdict(c) for c in result.observed_workspace],
                      }))
    else:
        with TemporaryDirectory(prefix="foundry-blind-") as tmp, closing(loaded.env_factory(Path(tmp) / "context.db", seed)) as env:
            packet["reset_observation"] = env.reset(task.reset_start)
    return packet

def blind_audit_family(packets: list[JSONObject], backend: JsonBackend, *, budget: TokenBudget | None = None) -> JSONObject:
    if not packets:
        raise RefinementRejected("audit_failed:empty_family")
    if any(packet.keys() != BLIND_FIELDS or _contains_token(packet, PRIVATE_FIELDS) for packet in packets):
        raise RefinementRejected("audit_failed:invalid_packet")
    if any(_contains_token(packet, REDACTION) for packet in packets):
        raise RefinementRejected("audit_failed:gateway_redacted")
    verdict = _complete(backend, "blind_auditor", budget or TokenBudget(), AUDITOR, {"cases": cast(Any, packets)})
    if (verdict.keys() != {"verdict", "reason", "issues"} or verdict["verdict"] not in ("pass", "fail")
            or not isinstance(verdict["reason"], str) or not verdict["reason"].strip()
            or not isinstance(verdict["issues"], list) or not all(isinstance(item, str) for item in verdict["issues"])
            or _contains_token(verdict, PRIVATE_FIELDS)):
        raise RefinementRejected("audit_failed:invalid_verdict")
    return verdict

def live_request_key(discovery_key: str, verbalizer: JsonBackend | None, teacher: DriverFactory | None,
                     auditor: JsonBackend | None, limit: int | None, gateway: bool) -> str:
    teacher_route: list[object] = []
    if teacher is not None:
        with closing(teacher()) as driver:
            teacher_route = [asdict(driver.policy_spec), type(driver).__qualname__]
            if isinstance(driver, OpenAIChatDriver):
                teacher_route.extend([str(driver._client.base_url), driver._max_tokens, driver._temperature])
    routes = [(_model(b), getattr(b, "route", None)) for b in (verbalizer, auditor)]
    return _digest(["live-refinement/2", discovery_key, routes, teacher_route, limit, gateway, VERBALIZER, AUDITOR, GATEWAY])

def _run_family(family: contracts.CandidateFamily, batch: list[Accepted], loaded: LoadedEnvironment,
                verbalizer: JsonBackend | None, teacher: DriverFactory | None, auditor: JsonBackend | None,
                cache: Path, budget: TokenBudget, trials: list[bool]) -> tuple[dict[str, str], list[JSONObject], JSONObject | None]:
    drafts = {bp.task_id: bp.instruction for _, _, bp, *_ in batch}
    policies = {m.member_id: loaded.spec_pack.policy_text(m.reset_clock_utc) for m in family.members}
    rewritten = verbalize_family(family, drafts, policies, verbalizer, budget=budget, cache_dir=cache) if verbalizer else drafts
    if not _contrast(family, drafts, rewritten):
        raise RefinementRejected("verbalizer:twin_contrast")
    for case in batch:
        text = rewritten[case[2].task_id]
        if (not prompt_is_clean(text) or _contains_token(text, PRIVATE_FIELDS)
                or replay.leaked_internal_ids(text, loaded.seed_db, loaded.primary_keys)):
            raise RefinementRejected("verbalizer:prompt_leak")
        if any(len(pk) >= 4 and pk.casefold() in text.casefold() for pk in replay.seed_id_values(loaded.seed_db, loaded.primary_keys)):
            raise RefinementRejected("verbalizer:seed_pk_substring")
        if not rewritten_targets_are_unique(loaded, case, text):
            raise RefinementRejected("verbalizer:ambiguous_natural_target")
    screens, witnesses = [], []
    for _, _, task, witness, _ in batch:
        task = replace(task, instruction=rewritten[task.task_id])
        result = screen_with_teacher(task, loaded, teacher or partial(replay.replay_driver, witness.to_public_view()),
                                     budget=budget if teacher else None)
        episode = result.episode
        if teacher and episode and episode.reward is not None:
            trials.append(result.rejection is None)
        public = episode.to_public_view() if episode else {}
        if _contains_token(public, REDACTION):
            raise RefinementRejected("audit_failed:gateway_redacted")
        if result.rejection or not episode:
            raise RefinementRejected(result.rejection or "teacher:no_witness")
        screens.append((task, result))
        witnesses.append(public)
    verdict = blind_audit_family([blind_case(task, loaded, result) for task, result in screens], auditor, budget=budget) if auditor else None
    return rewritten, witnesses, verdict

def _checkpoint_head(key: str, records: list[dict[str, Any]]) -> JSONObject:
    return {"schema_version": "live-checkpoint-head/1", "request_sha256": key,
            "count": len(records), "head_sha256": records[-1]["sha256"]}

def _journal(path: Path, key: str, resume: bool) -> list[dict[str, Any]]:
    head_path = path.with_suffix(".head.json")
    if not resume:
        if path.exists() or head_path.exists():
            raise FileExistsError(path)
        return []
    try:
        head = strict_json_object(head_path.read_bytes())
        lines = path.read_bytes().splitlines()
    except (FileNotFoundError, ValueError) as exc:
        raise ValueError("live checkpoint head mismatch") from exc
    if head.get("request_sha256") != key or type(head.get("count")) is not int or head["count"] != len(lines) or not lines:
        raise ValueError("live checkpoint head mismatch")
    records = []
    previous = key
    for line in lines:
        row = strict_json_object(line)
        digest = row.pop("sha256", None)
        if row.get("previous_sha256") != previous or digest != _digest(row):
            raise ValueError("live checkpoint SHA-256 mismatch")
        previous = digest
        records.append(row | {"sha256": digest})
    if head != _checkpoint_head(key, records):
        raise ValueError("live checkpoint head mismatch")
    if "gateway" not in records[0]:
        raise ValueError("live checkpoint header missing")
    return records

def refine_families(
    loaded: LoadedEnvironment, initial: Selection, admitted: Mapping[str, list[Accepted]], feasible: frozenset[FactorPair],
    request: SynthesisRequest, limit: int, weights: Mapping[str, float], directory: Path, *, request_sha256: str,
    verbalizer_backend: JsonBackend | None = None, teacher_factory: DriverFactory | None = None,
    auditor_backend: JsonBackend | None = None, cache_dir: Path | None = None, max_llm_tokens: int | None = None,
    check_gateway: bool = True, resume: bool = False,
) -> tuple[Selection, dict[str, str], list[JSONObject], dict[str, Any]]:
    """Record a hash-chained decision and public witness for each completed family."""
    checkpoint = directory / "live_checkpoint.jsonl"
    budget = TokenBudget(max_llm_tokens)
    with _exclusive(checkpoint):
        journal = _journal(checkpoint, request_sha256, resume)
        def commit(row: dict[str, Any]) -> None:
            row.update(previous_sha256=journal[-1]["sha256"] if journal else request_sha256, usage=budget.report())
            journal.append(row | {"sha256": _digest(row)})
            _atomic_write(checkpoint, b"".join(canonical_json_bytes(r) + b"\n" for r in journal))
            _atomic_write(checkpoint.with_suffix(".head.json"), canonical_json_bytes(_checkpoint_head(request_sha256, journal)) + b"\n")

        sensitive = {}
        tools = {t.name: asdict(t) for t in loaded.spec_pack.tools}
        for candidate in (*initial.selected, *initial.reserve):
            names = {str(m.metadata.get("action")) for m in candidate.members} | {
                call.tool_name for m in candidate.members for g in m.turn_groups for call in g.calls}
            text = json.dumps([*[tools[n] for n in sorted(names) if n in tools],
                               *(bp.instruction for _, _, bp, *_ in admitted[candidate.family_id])], ensure_ascii=False)
            sensitive[candidate.family_id] = text if SENSITIVE_IDENTIFIER.search(text) or EMAIL_LITERAL.search(text) else ""
        if journal:
            budget.usage.update({role: RoleUsage(**journal[-1]["usage"][role]) for role in ROLES})
        else:
            gateway = {}
            if check_gateway and any(sensitive.values()):
                samples = gateway_samples(loaded.spec_pack, "\n".join(sensitive.values()))
                if teacher_factory:
                    with closing(teacher_factory()) as teacher:
                        if isinstance(teacher, BudgetTeacher):
                            gateway["teacher"] = asdict(check_gateway_roundtrip(teacher, samples, budget=budget, role="teacher"))
                        elif not isinstance(teacher, ScriptedDriver):
                            gateway["teacher"] = asdict(GatewayCheckResult(False, tuple(samples), "teacher route has no probe"))
                if auditor_backend:
                    gateway["blind_auditor"] = asdict(check_gateway_roundtrip(auditor_backend, samples, budget=budget))
            commit({"gateway": contracts._normalize(gateway)})

        gateway = journal[0]["gateway"]
        gateway_error = next((result["error"] for result in gateway.values() if not result["ok"]), None)
        retained: list[contracts.CandidateFamily] = []
        reserve = list(initial.reserve)
        pending = iter(initial.selected)
        refills: list[str] = []
        rewrites, episodes, rejections, measured, audit_verdicts = {}, [], Counter[str](), [], {}
        past = (row for row in journal[1:] if "family_id" in row)
        while len(retained) < limit:
            family = next(pending, None)
            if family is None:
                refill = refill_selection(retained, reserve, feasible, request, len(retained) + 1, weights, prefer_boundaries=False)
                if len(refill.selected) == len(retained):
                    break
                family, reserve = refill.selected[-1], list(refill.reserve)
                refills.append(family.family_id)
            fid = family.family_id
            binding = {"family_id": fid, "candidate_sha256": _digest(contracts.artifact_payload(family)),
                       "proof_sha256": _digest([(contracts.artifact_payload(trusted), contracts.artifact_payload(bp),
                                                 witness.to_public_view(), [asdict(entry) for entry in ledger])
                                                for _, trusted, bp, witness, ledger in admitted[fid]])}
            row = next(past, None)
            if row is not None:
                if any(row.get(k) != v for k, v in binding.items()):
                    raise ValueError("live checkpoint family or evidence mismatch")
            else:
                trials: list[bool] = []
                try:
                    if gateway_error and sensitive[fid]:
                        raise RefinementRejected(gateway_error if gateway_error == "token_budget_exhausted" else "audit_failed:gateway_redacted")
                    instructions, witnesses, verdict = _run_family(family, admitted[fid], loaded, verbalizer_backend, teacher_factory,
                                                                   auditor_backend, cache_dir or directory, budget, trials)
                    row = binding | {"trials": trials, "audit_verdict": verdict}
                    if verdict and verdict["verdict"] == "fail":
                        row["rejection"] = "audit_failed:verdict"
                    else:
                        row.update(instructions=instructions, witnesses=witnesses)
                except RefinementRejected as exc:
                    row = binding | {"rejection": str(exc), "trials": trials}
                except BaseException:
                    commit({"interrupted_family": fid})
                    raise
                commit(row)
            measured.extend(row["trials"])
            if verdict := row.get("audit_verdict"):
                audit_verdicts[fid] = verdict
            if "rejection" in row:
                rejections[row["rejection"]] += 1
            else:
                retained.append(family)
                rewrites.update(row["instructions"])
                episodes.extend(row["witnesses"])
        if next(past, None) is not None:
            raise ValueError("live checkpoint contains unexpected family decisions")
    covered = frozenset(p for f in retained for p in factor_pairs(f))
    report = {"schema_version": "live-refinement/1", "request_sha256": request_sha256, "bundle": str(loaded.bundle_dir),
              "usage": budget.report(), "gateway": gateway, "rejections": dict(rejections), "reserve_refills": refills,
              "audit_verdicts": audit_verdicts,
              "pass_at_k": {"k": 1, "trials": len(measured), "passed": sum(measured),
                            "rate": sum(measured) / len(measured)} if measured else "unmeasured"}
    return Selection(tuple(retained), tuple(reserve), covered), rewrites, episodes, report
