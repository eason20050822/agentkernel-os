"""Verify the six process kills in Study v3, or explicitly capture them on loopback.

--check never launches inference. --collect NEW_DIR keeps the original HTTP and
ledger evidence before computing metrics. --publish DIR accepts a checked run only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path

from backend.chaos.ledger_audit import require
from scripts.real_llm.evidence import analyze as analyze_legacy
from scripts.real_llm.experiment import ROOT
from scripts.real_llm.payment_audit import analyze
from scripts.real_llm.payment_experiment import collect
from scripts.real_llm.payment_report import combine
from scripts.real_llm.worker import MODEL
from scripts.run_real_llm_recovery import ARCHIVE, REPORT, STUDY_V3, locate


def serialize(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def verify(archive: Path = STUDY_V3, *, publish: bool = False) -> dict:
    raw = archive.read_text(encoding="utf8")
    data = json.loads(raw)
    result = analyze(data)
    require(serialize(data) == raw and result == data["summary"], "stale payment archive")
    if publish or archive == STUDY_V3:
        previous = json.loads(ARCHIVE.read_text(encoding="utf8"))
        require(previous["summary"] == analyze_legacy(previous), "old capture drift")
        text = combine(previous, data)
        if publish:
            STUDY_V3.write_text(raw, encoding="utf8", newline="\n")
            REPORT.write_text(text, encoding="utf8", newline="\n")
        require(STUDY_V3.read_text(encoding="utf8") == raw, "outbox capture drift")
        require(REPORT.read_text(encoding="utf8") == text, "payment report drift")
    print(
        f"Verified {result['kills']} {result['method']} kills, {result['model_posts']} Qwen "
        f"POSTs and {result['gateway_posts']} payment POSTs against both WALs."
    )
    return data


def capture(folder: Path, model: Path, server: Path, device: str) -> Path:
    folder.mkdir(parents=True, exist_ok=False)
    data = collect(model, server, device)
    # Even a failed consistency check retains the unedited observations locally.
    (folder / "raw.json").write_text(serialize(data), encoding="utf8", newline="\n")
    data["summary"] = analyze(data)
    path = folder / STUDY_V3.name
    path.write_text(serialize(data), encoding="utf8", newline="\n")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="offline checks (default)")
    group.add_argument("--collect", type=Path, metavar="NEW_DIR")
    group.add_argument("--publish", type=Path, metavar="DIR")
    parser.add_argument("--from-dir", type=Path, help="check a local capture")
    parser.add_argument("--model", type=Path, help="pinned Qwen 7B GGUF or AK_QWEN_GGUF")
    parser.add_argument("--server", type=Path, help="local llama-server or AK_LLAMA_SERVER")
    parser.add_argument("--device", default="Vulkan0")
    args = parser.parse_args()
    if args.from_dir and (args.collect or args.publish):
        parser.error("--from-dir applies only to offline verification")
    if args.collect:
        exe = "llama-server.exe" if os.name == "nt" else "llama-server"
        model = locate(args.model, "AK_QWEN_GGUF", ROOT / ".local/models" / (MODEL + ".gguf"))
        server = locate(
            args.server,
            "AK_LLAMA_SERVER",
            Path(shutil.which("llama-server") or ROOT / ".local/llama" / exe),
        )
        verify(capture(args.collect, model, server, args.device))
    else:
        folder = args.publish or args.from_dir
        verify(folder / STUDY_V3.name if folder else STUDY_V3, publish=bool(args.publish))


if __name__ == "__main__":
    main()
