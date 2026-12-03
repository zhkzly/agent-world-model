"""Public entry points for spec-grounded generation and cold mounting."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from foundry_v2.env_gen.backend import CodeGenBackend, CodeGenResponse, FakeBackend, OpenAIJSONBackend
    from foundry_v2.env_gen.compiler import compile_environment
    from foundry_v2.env_gen.ingest import GroundingError, ingest_documents, verify_grounding
    from foundry_v2.env_gen.loader import LoadedEnvironment, load_generated_env
    from foundry_v2.env_gen.qualify import QualificationError, qualify_stage1, qualify_stage2, qualify_stage3

__all__ = [
    "CodeGenBackend", "CodeGenResponse", "FakeBackend", "GroundingError", "LoadedEnvironment",
    "OpenAIJSONBackend", "QualificationError", "compile_environment", "ingest_documents", "load_generated_env",
    "qualify_stage1", "qualify_stage2", "qualify_stage3", "verify_grounding",
]


def __getattr__(name: str) -> Any:
    if name in {"CodeGenBackend", "CodeGenResponse", "FakeBackend", "OpenAIJSONBackend"}:
        from foundry_v2.env_gen import backend

        return getattr(backend, name)
    if name == "compile_environment":
        from foundry_v2.env_gen.compiler import compile_environment

        return compile_environment
    if name in {"GroundingError", "ingest_documents", "verify_grounding"}:
        from foundry_v2.env_gen import ingest

        return getattr(ingest, name)
    if name in {"LoadedEnvironment", "load_generated_env"}:
        from foundry_v2.env_gen import loader

        return getattr(loader, name)
    if name in {"QualificationError", "qualify_stage1", "qualify_stage2", "qualify_stage3"}:
        from foundry_v2.env_gen import qualify

        return getattr(qualify, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
