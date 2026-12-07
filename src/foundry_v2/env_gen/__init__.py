"""Public entry points for spec-grounded generation and cold mounting."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from foundry_v2.env_gen.backend import CodeGenBackend, CodeGenResponse, FakeBackend, OpenAIJSONBackend
    from foundry_v2.env_gen.clinic_adapter import (
        clinic_taskset_digest,
        default_clinic_bench_dir,
        load_clinic_env_package,
        load_clinic_suite,
        verify_clinic_freeze,
    )
    from foundry_v2.env_gen.compiler import compile_environment
    from foundry_v2.env_gen.ingest import GroundingError, ingest_documents, verify_grounding
    from foundry_v2.env_gen.loader import (
        EntitySearchCapability,
        EnvCapabilities,
        LoadedEnvironment,
        WorkspaceCapability,
        load_env_package,
        write_env_manifest,
        write_env_package,
        write_env_toml,
    )
    from foundry_v2.env_gen.qualify import QualificationError, qualify_stage1, qualify_stage2, qualify_stage3

__all__ = [
    "CodeGenBackend", "CodeGenResponse", "EntitySearchCapability", "EnvCapabilities", "FakeBackend",
    "GroundingError", "LoadedEnvironment", "OpenAIJSONBackend", "QualificationError", "WorkspaceCapability",
    "clinic_taskset_digest", "compile_environment", "default_clinic_bench_dir", "ingest_documents",
    "load_clinic_env_package", "load_clinic_suite", "load_env_package",
    "qualify_stage1", "qualify_stage2", "qualify_stage3", "verify_clinic_freeze", "verify_grounding",
    "write_env_manifest", "write_env_package", "write_env_toml",
]


def __getattr__(name: str) -> Any:
    if name in {"CodeGenBackend", "CodeGenResponse", "FakeBackend", "OpenAIJSONBackend"}:
        from foundry_v2.env_gen import backend

        return getattr(backend, name)
    if name in {
        "clinic_taskset_digest", "default_clinic_bench_dir", "load_clinic_env_package",
        "load_clinic_suite", "verify_clinic_freeze",
    }:
        from foundry_v2.env_gen import clinic_adapter

        return getattr(clinic_adapter, name)
    if name == "compile_environment":
        from foundry_v2.env_gen.compiler import compile_environment

        return compile_environment
    if name in {"GroundingError", "ingest_documents", "verify_grounding"}:
        from foundry_v2.env_gen import ingest

        return getattr(ingest, name)
    if name in {
        "EntitySearchCapability", "EnvCapabilities", "LoadedEnvironment", "WorkspaceCapability",
        "load_env_package", "write_env_manifest", "write_env_package", "write_env_toml",
    }:
        from foundry_v2.env_gen import loader

        return getattr(loader, name)
    if name in {"QualificationError", "qualify_stage1", "qualify_stage2", "qualify_stage3"}:
        from foundry_v2.env_gen import qualify

        return getattr(qualify, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
