"""Run Qwen on loopback, or verify the published evidence offline with --verify."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.real_llm.evidence import analyze, require
from scripts.real_llm.experiment import ROOT, collect
from scripts.real_llm.report import render
from scripts.real_llm.worker import MODEL

ARCHIVE = ROOT / "backend/chaos/real_llm_recovery.json"
REPORT = ROOT / "docs/REAL_LLM_RECOVERY_REPORT.md"
STUDY_V3 = ROOT / "backend/chaos/real_llm_outbox.json"


def report_text(data: dict, report: Path) -> str:
    if report == REPORT and STUDY_V3.is_file():
        from scripts.real_llm.payment_audit import analyze as analyze_payments
        from scripts.real_llm.payment_report import combine

        study = json.loads(STUDY_V3.read_text(encoding="utf8"))
        require(study["summary"] == analyze_payments(study), "stale payment evidence")
        return combine(data, study)
    return render(data)


def verify(archive: Path = ARCHIVE, report: Path = REPORT) -> dict:
    data = json.loads(archive.read_text(encoding="utf-8"))
    require(data["summary"] == analyze(data), "published measurements are stale")
    require(
        report.read_text(encoding="utf-8") == report_text(data, report),
        "Markdown does not match evidence",
    )
    return data


def locate(explicit: Path | None, variable: str, fallback: Path) -> Path:
    candidate = explicit or Path(os.environ.get(variable) or fallback)
    if not candidate.is_file():
        raise FileNotFoundError(
            f"Set {variable} or supply the path explicitly. No simulator fallback."
        )
    return candidate.resolve()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--verify", action="store_true", help="offline, no inference or writes")
    action.add_argument("--publish", action="store_true", help="refresh only the two real 7B files")
    parser.add_argument(
        "--output-dir", type=Path, help="experiment directory, also usable with --verify"
    )
    parser.add_argument("--model", type=Path, help="pinned GGUF or AK_QWEN_GGUF")
    parser.add_argument("--server", type=Path, help="llama-server executable or AK_LLAMA_SERVER")
    parser.add_argument("--device", help="llama.cpp device, e.g. Vulkan0 or cpu, defaults to auto")
    args = parser.parse_args()
    if args.publish and args.output_dir:
        parser.error("choose --output-dir or --publish")
    if args.publish or (args.verify and not args.output_dir):
        archive, report = ARCHIVE, REPORT
    else:
        folder = args.output_dir or ROOT / "artifacts/real-llm"
        archive, report = folder / ARCHIVE.name, folder / REPORT.name
    if not args.verify:
        exe = "llama-server.exe" if os.name == "nt" else "llama-server"
        model = locate(args.model, "AK_QWEN_GGUF", ROOT / ".local/models" / (MODEL + ".gguf"))
        server = locate(
            args.server,
            "AK_LLAMA_SERVER",
            Path(shutil.which("llama-server") or ROOT / ".local/llama" / exe),
        )
        data = collect(model, server, args.device)
        try:
            data["summary"] = analyze(data)
        except (ValueError, KeyError, TypeError, IndexError):
            failed = ROOT / "artifacts/real-llm/rejected.json"
            failed.parent.mkdir(parents=True, exist_ok=True)
            failed.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            print("Unverified observations kept in", failed, file=sys.stderr)
            raise
        text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        for path, content in ((archive, text), (report, report_text(data, report))):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
    data = verify(archive, report)
    print(f"Verified {len(data['proxy'])} POSTs, {len(data['runs'])} runs, WAL, slots and fork.")
    print(json.dumps(data["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
