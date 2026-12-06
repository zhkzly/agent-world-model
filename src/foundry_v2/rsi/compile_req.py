"""Translate a deficit into targeted and balanced requests with identical limits."""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

from foundry_v2.env_gen.loader import parse_env_toml
from foundry_v2.rsi.diagnose import TWIN_PAIRS, DeficitSpec, bucket_quotas, check_domains, coupled
from foundry_v2.spec_pack import load_spec_pack
from foundry_v2.task_spec import BUCKETS, Signature, SynthesisRequest


def compile_matched_requests(
    deficit: DeficitSpec, *, domain_bundles: Mapping[str, str | Path],
    seed_overrides: Mapping[str, str | Path] | Iterable[tuple[str, str | Path]] = (),
    rng_seed: int = 0, max_llm_tokens: int = 1_000_000, max_candidates: int = 120,
    exclude_task_ids: Iterable[str] = (), exclude_entities: Iterable[str] = (),
    exclude_4d_signatures: Iterable[Signature] = (), dev_ratio: float = 0.0,
) -> tuple[SynthesisRequest, SynthesisRequest]:
    overrides = dict(seed_overrides)
    check_domains(set(domain_bundles) | overrides.keys(), deficit.allowed_domains)
    for domain, bundle in domain_bundles.items():
        path = Path(bundle)
        path_names = (path.name, path.resolve().name)
        check_domains(path_names, path_names)
        if path.exists():
            meta = parse_env_toml(path / "env.toml")
            if meta.policy_role == "sealed_ood_eval":
                raise ValueError(f"sealed OOD domain forbidden in requests: {domain}")
            check_domains((meta.domain_id, load_spec_pack(path / "spec_pack.json").domain_id), (domain,))
    if overrides.keys() - domain_bundles.keys() or min(max_llm_tokens, max_candidates) < 0 or not 0 <= dev_ratio <= 1:
        raise ValueError("invalid seed override, synthesis limit, or dev ratio")
    balanced = bucket_quotas(deficit.quota_total)
    quotas = {b: deficit.quotas_by_bucket.get(b, 0) for b in BUCKETS} if deficit.quotas_by_bucket else balanced.copy()
    if (set(deficit.quotas_by_bucket) - set(BUCKETS) or any(type(n) is not int or n < 0 for n in quotas.values())
            or sum(quotas.values()) != deficit.quota_total or any(quotas[a] != quotas[b] for a, b in TWIN_PAIRS)):
        raise ValueError("targeted quotas must sum to quota_total and keep twins paired")
    control = SynthesisRequest(
        rng_seed=rng_seed, domain_bundles={key: str(path) for key, path in domain_bundles.items()},
        seed_overrides={key: str(path) for key, path in overrides.items()}, quotas_by_bucket=balanced,
        max_llm_tokens=max_llm_tokens, max_candidates=max_candidates, exclude_task_ids=tuple(exclude_task_ids),
        exclude_entities=tuple(exclude_entities), exclude_4d_signatures=tuple(exclude_4d_signatures), dev_ratio=dev_ratio,
    )
    return replace(control, mode="targeted", quotas_by_bucket=quotas, target_mechanisms=coupled(deficit.target_mechanisms),
                   target_policies=deficit.target_policies, target_write_tools=deficit.target_write_tools,
                   steering_directives=deficit.steering_directives), control
