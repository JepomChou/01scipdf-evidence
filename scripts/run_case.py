#!/usr/bin/env python3
"""Initialize the case contract early, then parse every real input PDF.

This script does not answer a scientific question by itself.  It creates the
verified evidence store that the agent must use to complete the case-specific
fields in result.json.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scipdf import parse_pdf, utc_now, write_json

SKILL_VERSION = "0.3.0"


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return default


def contract_fields(case: dict[str, Any]) -> list[str]:
    """Extract declared field names without guessing an unseen case schema."""
    contract = case.get("output_contract", {})
    fields: Any = contract
    if isinstance(contract, dict) and isinstance(contract.get("fields"), (dict, list)):
        fields = contract["fields"]
    elif isinstance(contract, dict) and isinstance(contract.get("properties"), dict):
        fields = contract["properties"]
    elif isinstance(contract, dict) and isinstance(contract.get("required_fields"), list):
        fields = contract["required_fields"]
    elif isinstance(contract, dict) and isinstance(contract.get("required"), list):
        fields = contract["required"]
    names: list[str] = []
    if isinstance(fields, dict):
        names.extend(str(k) for k in fields)
    elif isinstance(fields, list):
        for item in fields:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                name = item.get("name") or item.get("field") or item.get("key")
                if name:
                    names.append(str(name))
    return list(dict.fromkeys(names))


def initial_result(case: dict[str, Any], case_id: str) -> dict[str, Any]:
    """Write an honest partial result before any expensive operation."""
    result: dict[str, Any] = {
        "case_id": case_id,
        "status": "partial",
        "documents": [],
        "sources": [],
        "uncertainty": [{
            "code": "not_completed",
            "message": "Case-specific answer fields have not yet been completed from the extracted evidence.",
        }],
        "change_records": [{
            "timestamp": utc_now(), "action": "initialized_partial_result",
            "detail": "Created before PDF processing so an honest partial deliverable survives interruption.",
        }],
        "artifacts": {},
    }
    for name in contract_fields(case):
        result.setdefault(name, None)
    return result


def package_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for package in ("pymupdf", "pypdf", "pdfplumber"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "not installed"
    return versions


def relative_artifacts(doc_output: Path, output: Path) -> dict[str, Any]:
    names = [
        "document.jsonl", "evidence.jsonl", "captions.jsonl", "formulas.jsonl",
        "numbers.jsonl", "review_queue.jsonl", "tables.json", "figures.json", "structure.json",
        "reading_order.txt", "normalized_reading_order.txt", "document_run.json",
    ]
    artifacts = {}
    for name in names:
        path = doc_output / name
        if path.exists():
            artifacts[name] = str(path.relative_to(output))
    review = doc_output / "review"
    if review.exists():
        crops = sorted(str(p.relative_to(output)) for p in review.glob("*.png"))
        if crops:
            artifacts["review_crops"] = crops
    ocr = doc_output / "ocr"
    if ocr.exists():
        images = sorted(str(p.relative_to(output)) for p in ocr.glob("*.png"))
        if images:
            artifacts["ocr_pages"] = images
    return artifacts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("/input"))
    parser.add_argument("--work", type=Path, default=Path("/app/work"))
    parser.add_argument("--output", type=Path, default=Path("/app/output"))
    parser.add_argument("--pdf", type=Path, action="append", help="development-only direct PDF input; repeatable")
    parser.add_argument("--case-id", default=None)
    args = parser.parse_args()

    started = time.monotonic()
    args.output.mkdir(parents=True, exist_ok=True)
    args.work.mkdir(parents=True, exist_ok=True)
    case_path = args.input / "case.json"
    task_path = args.input / "task.md"
    mode = "development" if args.pdf else "platform"
    case: dict[str, Any] = {}
    case_error = None
    if mode == "platform":
        try:
            loaded = json.loads(case_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("case.json must contain a JSON object")
            case = loaded
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            case_error = f"invalid or missing case.json: {type(exc).__name__}: {exc}"
        if not case_error and not (case.get("case_id") or case.get("id")):
            case_error = "case.json has no case_id or id"
        if not case_error and "output_contract" not in case:
            case_error = "case.json has no output_contract"
        if not case_error and case.get("output_contract") and not contract_fields(case):
            case_error = "output_contract has a nonempty but unsupported shape"
    case_id = (
        str(args.case_id or "development") if mode == "development"
        else str(case.get("case_id") or case.get("id") or "")
    )
    pdfs = [Path(p).resolve() for p in args.pdf] if args.pdf else sorted(args.input.rglob("*.pdf"))

    result = initial_result(case, case_id)
    result["sources"] = [{"path": str(p), "kind": "pdf"} for p in pdfs]
    result["artifacts"]["input_case"] = str(case_path) if case_path.exists() else None
    result["artifacts"]["input_task"] = str(task_path) if task_path.exists() else None
    report: dict[str, Any] = {
        "skill_version": SKILL_VERSION, "case_id": case_id, "mode": mode,
        "started_at": utc_now(), "status": "running",
        "input_dir": str(args.input), "work_dir": str(args.work),
        "pdf_count": len(pdfs), "documents": [],
        "versions": package_versions(), "contract_fields": contract_fields(case),
        "official_case_claimed": False,
    }
    if case_error:
        result["status"] = "failed"
        result["uncertainty"] = [{"code": "invalid_case", "message": case_error}]
        result["change_records"].append({"timestamp": utc_now(), "action": "case_validation_failed", "detail": case_error})
        report["status"] = "failed"
        report["finished_at"] = utc_now()
        report["error"] = case_error
        write_json(args.output / "result.json", result)
        write_json(args.output / "run_report.json", report)
        print(json.dumps({"case_id": case_id, "status": "failed", "error": case_error}, ensure_ascii=False, indent=2))
        return 2
    write_json(args.output / "result.json", result)
    write_json(args.output / "run_report.json", report)

    all_reviews: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []
    for index, pdf in enumerate(pdfs):
        safe_stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in pdf.stem)[:80] or f"document_{index}"
        doc_output = args.output / "documents" / f"{index:02d}_{safe_stem}"
        doc_report = parse_pdf(pdf, doc_output)
        write_json(doc_output / "document_run.json", doc_report)
        report["documents"].append(doc_report)
        write_json(args.output / "run_report.json", report)
        record = {
            "input_file": str(pdf), "status": doc_report["status"],
            "reason": doc_report.get("reason"),
            "page_count": doc_report.get("page_count", 0),
            "block_count": doc_report.get("block_count", 0),
            "review_count": doc_report.get("review_count", 0),
            "artifacts": relative_artifacts(doc_output, args.output),
        }
        result["documents"].append(record)
        review_path = doc_output / "review_queue.jsonl"
        if review_path.exists():
            for line in review_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    item = json.loads(line)
                    item["input_file"] = str(pdf)
                    all_reviews.append(item)
        for error in doc_report.get("table_errors", []):
            all_errors.append({
                "code": "table_extraction_unavailable_or_failed",
                "input_file": str(pdf), "message": error,
            })
        if doc_report["status"] == "failed":
            all_errors.append({
                "code": "document_extraction_failed", "input_file": str(pdf),
                "message": doc_report.get("reason", "unknown extraction failure"),
            })
        pending = []
        if contract_fields(case):
            pending.append({
                "code": "case_answer_pending",
                "message": "The evidence extraction is complete for this document, but the original case-specific answer fields still require completion.",
            })
        result["uncertainty"] = all_reviews + all_errors + pending
        result["change_records"].append({
            "timestamp": utc_now(), "action": "parsed_pdf",
            "detail": f"{pdf.name}: {doc_report['status']}; {doc_report.get('review_count', 0)} review item(s)",
        })
        write_json(args.output / "result.json", result)

    if not pdfs:
        result["status"] = "failed"
        result["uncertainty"] = [{"code": "no_pdf", "message": "No PDF was found in the actual input directory."}]
    elif all(d["status"] == "failed" for d in result["documents"]):
        result["status"] = "failed"
    elif (
        any(d["status"] != "success" for d in result["documents"])
        or contract_fields(case) or all_reviews or all_errors
    ):
        result["status"] = "partial"
    else:
        result["status"] = "success"
    if not result["documents"]:
        result["documents"] = []
    result["change_records"].append({
        "timestamp": utc_now(), "action": "extraction_finished",
        "detail": "Extraction and evidence artifacts are ready; complete case-specific answer fields before final verification.",
    })
    write_json(args.output / "result.json", result)

    report["status"] = result["status"]
    report["finished_at"] = utc_now()
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["review_count"] = len(all_reviews)
    report["error_count"] = len(all_errors)
    report["environment_resource_file"] = str(args.work / "environment" / "resources.yaml")
    report["environment_resource_file_present"] = (args.work / "environment" / "resources.yaml").exists()
    write_json(args.output / "run_report.json", report)
    print(json.dumps({
        "case_id": case_id, "status": result["status"], "pdf_count": len(pdfs),
        "review_count": len(all_reviews), "output": str(args.output),
    }, ensure_ascii=False, indent=2))
    return 0 if result["status"] != "failed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
