"""Convert Foundry DerivedDataset (train_sft / train_dpo) into LLaMA-Factory ShareGPT JSON + dataset_info.json."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, cast

import typer

from foundry_v2.publish.cli_util import cli_error, run_cli
from foundry_v2.publish.guards import Row
from foundry_v2.publish.publish import iter_train_rows, verify_derived_dataset


def _parse_tool_call_value(call: Mapping[str, Any]) -> str:
    fn = call["function"]
    raw_args = fn["arguments"]
    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    return json.dumps({"name": fn["name"], "arguments": args}, ensure_ascii=False)


def _to_sharegpt_turns(messages: Sequence[Row]) -> tuple[str, list[dict[str, str]]]:
    system_prompt = ""
    turns: list[dict[str, str]] = []
    for msg in messages:
        role = msg["role"]
        text = str(msg.get("content") or "")
        if role == "system" and not system_prompt and not turns:
            system_prompt = text
        elif role == "user":
            turns.append({"from": "human", "value": text})
        elif role == "tool":
            turns.append({"from": "observation", "value": text})
        elif role == "assistant":
            if text:
                turns.append({"from": "gpt", "value": text})
            for call in msg.get("tool_calls", ()):
                turns.append({"from": "function_call", "value": _parse_tool_call_value(call)})
            if not text and not msg.get("tool_calls"):
                raise ValueError("empty assistant message cannot be encoded in ShareGPT")
        else:
            raise ValueError(f"unsupported ShareGPT message role: {role!r}")
    return system_prompt, turns


def _single_assistant_choice(msg: Row) -> tuple[dict[str, str] | None, str | None]:
    if msg.get("role") != "assistant":
        return None, "non_assistant"
    text = str(msg.get("content") or "").strip()
    calls = list(msg.get("tool_calls", ()))
    if not calls:
        return ({"from": "gpt", "value": str(msg.get("content") or "")}, None) if text else (None, "empty")
    if len(calls) == 1 and not text:
        return {"from": "function_call", "value": _parse_tool_call_value(calls[0])}, None
    return None, "parallel_or_mixed"


def export_llamafactory_dataset(
    dataset_dir: Path,
    out_dir: Path,
    *,
    name: str = "foundry_train",
    max_seq_len: int = 4608,
    strict_single_turn_dpo: bool = True,
) -> dict[str, Any]:
    """Export a verified train DerivedDataset into LLaMA-Factory ShareGPT JSON + dataset_info.json (C-08)."""
    card = verify_derived_dataset(dataset_dir)
    if "train" not in card.get("trainable_splits", ()) or card.get("train_format") not in ("sft", "dpo"):
        raise ValueError(f"{dataset_dir}: DerivedDataset has no trainable 'train' split")
    fmt = str(card["train_format"])
    rows = iter_train_rows(dataset_dir, max_seq_len, expected_format=cast(Any, fmt))

    out_records: list[dict[str, Any]] = []
    skipped = {"multi_turn": 0, "parallel_or_mixed": 0, "empty": 0, "non_assistant": 0}
    if fmt == "sft":
        for row in rows:
            sys_prompt, convs = _to_sharegpt_turns(row["messages"])
            tools = [t.get("function", t) for t in row.get("tools", ())]
            out_records.append({
                "system": sys_prompt,
                "tools": json.dumps(tools, ensure_ascii=False) if tools else "",
                "conversations": convs,
            })
        info_entry: dict[str, Any] = {
            "file_name": f"{name}.json",
            "formatting": "sharegpt",
            "columns": {"messages": "conversations", "system": "system", "tools": "tools"},
        }
    else:
        for row in rows:
            chosen_seq, rejected_seq = row["chosen"], row["rejected"]
            if strict_single_turn_dpo and (len(chosen_seq) != 1 or len(rejected_seq) != 1):
                skipped["multi_turn"] += 1
                continue
            chosen_obj, c_err = _single_assistant_choice(chosen_seq[0])
            rejected_obj, r_err = _single_assistant_choice(rejected_seq[0])
            if chosen_obj is None or rejected_obj is None:
                skipped[str(c_err or r_err)] += 1
                continue
            sys_prompt, convs = _to_sharegpt_turns(row["prompt"])
            tools = [t.get("function", t) for t in row.get("tools", ())]
            out_records.append({
                "system": sys_prompt,
                "tools": json.dumps(tools, ensure_ascii=False) if tools else "",
                "conversations": convs,
                "chosen": chosen_obj,
                "rejected": rejected_obj,
            })
        info_entry = {
            "file_name": f"{name}.json",
            "formatting": "sharegpt",
            "ranking": True,
            "columns": {
                "messages": "conversations",
                "system": "system",
                "tools": "tools",
                "chosen": "chosen",
                "rejected": "rejected",
            },
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    data_path = out_dir / f"{name}.json"
    info_path = out_dir / "dataset_info.json"
    data_path.write_text(json.dumps(out_records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    existing = json.loads(info_path.read_text(encoding="utf-8")) if info_path.is_file() else {}
    existing[name] = info_entry
    info_path.write_text(json.dumps(existing, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "train_format": fmt,
        "dataset_name": name,
        "exported_count": len(out_records),
        "source_count": len(rows),
        "skipped": skipped,
        "data_file": str(data_path),
        "dataset_info": str(info_path),
    }


def _cli_export(
    dataset: Annotated[Path, typer.Option("--dataset")],
    out: Annotated[Path, typer.Option("--out")],
    name: Annotated[str, typer.Option("--name")] = "foundry_train",
    max_seq_len: Annotated[int, typer.Option("--max-seq-len")] = 4608,
    allow_truncated_multi_turn_dpo: Annotated[bool, typer.Option("--allow-truncated-multi-turn-dpo")] = False,
) -> int:
    try:
        res = export_llamafactory_dataset(
            dataset, out, name=name, max_seq_len=max_seq_len,
            strict_single_turn_dpo=not allow_truncated_multi_turn_dpo,
        )
    except (OSError, ValueError) as exc:
        cli_error(f"integrations.llamafactory.export_dataset: {exc}", code=1)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(_cli_export, argv, prog="python -m integrations.llamafactory.export_dataset", help_text=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
