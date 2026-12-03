"""Compatibility imports for blueprint contracts and synthesis grounding."""

from foundry_v2.task_gen.grounding import bind_fault_recovery, bind_refusal, obligations
from foundry_v2.task_spec.blueprint import *  # noqa: F403
from foundry_v2.task_spec.blueprint import __all__ as _contract_exports

__all__ = [*_contract_exports, "bind_fault_recovery", "bind_refusal", "obligations"]
