#!/usr/bin/env python3
"""Mechanical self-checks for SciPDF-Evidence outputs.

A passing result certifies internal consistency only.  It does not certify that
roles, reading order, table structure, formulas or scientific answers are right.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from run_case import contract_fields
from scipdf import utc_now, write_json


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return default


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("/input"))
    parser.add_argument("--output", type=Path, default=Path("/app/output"))
    args = parser.parse_args()
    output = args.output
    result = load_json(output / "result.json", {})
    run_report = load_json(output / "run_report.json", {})
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any, severity: str = "error") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "severity": severity})

    check("result_status", result.get("status") in {"success", "partial", "failed", "stuck"}, result.get("status"))
    mode = run_report.get("mode")
    check("run_mode_recorded", mode in {"platform", "development"}, mode)
    required: list[str] = []
    if mode == "platform":
        case = load_json(args.input / "case.json", None)
        case_valid = isinstance(case, dict) and bool(case.get("case_id") or case.get("id")) and "output_contract" in case
        check("original_case_contract_readable", case_valid, str(args.input / "case.json"))
        if case_valid:
            expected_id = str(case.get("case_id") or case.get("id"))
            check("result_case_id_exact", result.get("case_id") == expected_id, {"expected": expected_id, "actual": result.get("case_id")})
            required = contract_fields(case)
            check(
                "original_output_contract_shape_supported",
                not case.get("output_contract") or bool(required),
                {"required": required},
            )
        else:
            check("result_case_id_exact", False, "cannot compare without the original case")
    else:
        check("development_case_id_nonempty", bool(result.get("case_id")), result.get("case_id"))
        reported = run_report.get("contract_fields")
        check("development_contract_field_list_recorded", isinstance(reported, list), reported)
        required = reported if isinstance(reported, list) else []
    missing = [name for name in required if name not in result]
    check("original_output_contract_fields_present", not missing, {"required": required, "missing": missing})
    null_fields = [name for name in required if result.get(name) is None]
    check(
        "successful_result_has_no_null_contract_fields",
        result.get("status") != "success" or not null_fields,
        {"null_fields": null_fields},
    )

    total_blocks = 0
    total_reviews = 0
    documents = result.get("documents", [])
    check("documents_is_list", isinstance(documents, list), type(documents).__name__)
    if not isinstance(documents, list):
        documents = []
    reported_pdf_count = run_report.get("pdf_count")
    check(
        "reported_pdf_count_valid",
        isinstance(reported_pdf_count, int) and reported_pdf_count >= 0,
        reported_pdf_count,
    )
    if isinstance(reported_pdf_count, int):
        check("result_document_count_matches_run", len(documents) == reported_pdf_count, {
            "result_documents": len(documents), "run_pdf_count": reported_pdf_count,
        })
    if mode == "platform":
        actual_pdf_count = len(list(args.input.rglob("*.pdf")))
        check("run_pdf_count_matches_actual_input", reported_pdf_count == actual_pdf_count, {
            "run_pdf_count": reported_pdf_count, "actual_input_pdfs": actual_pdf_count,
        })
    run_documents = run_report.get("documents")
    check("run_documents_is_list", isinstance(run_documents, list), type(run_documents).__name__)
    if isinstance(run_documents, list):
        expected_states = Counter((d.get("input_file"), d.get("status")) for d in run_documents)
        actual_states = Counter((d.get("input_file"), d.get("status")) for d in documents)
        check("document_states_match_run_report", actual_states == expected_states, {
            "result": [f"{path}|{status}" for path, status in actual_states.elements()],
            "run_report": [f"{path}|{status}" for path, status in expected_states.elements()],
        })
    check(
        "successful_result_has_only_successful_documents",
        result.get("status") != "success" or bool(documents) and all(d.get("status") == "success" for d in documents),
        [d.get("status") for d in documents],
    )
    for document in documents:
        name = str(document.get("input_file"))
        if document.get("status") == "failed":
            check(f"failed_document_has_reason:{name}", bool(document.get("reason")), document.get("reason"), severity="warning")
            continue
        artifacts = document.get("artifacts", {})
        required_artifacts = [
            "document.jsonl", "evidence.jsonl", "numbers.jsonl", "tables.json",
            "review_queue.jsonl", "document_run.json",
        ]
        absent = [a for a in required_artifacts if a not in artifacts or not (output / artifacts[a]).is_file()]
        check(f"required_artifacts_exist:{name}", not absent, absent)
        if absent:
            continue
        try:
            blocks = load_jsonl(output / artifacts["document.jsonl"])
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            check(f"document_jsonl_readable:{name}", False, str(exc))
            continue
        total_blocks += len(blocks)
        ids = [b.get("id") for b in blocks]
        check(f"unique_block_ids:{name}", len(ids) == len(set(ids)) and None not in ids, len(ids))
        check(
            f"block_evidence_complete:{name}",
            all(b.get("evidence", {}).get("quote") == b.get("raw_text") and b.get("evidence", {}).get("bbox") for b in blocks),
            "each block must retain its raw text and bounding box",
        )
        narrative = [b for b in blocks if b.get("reading_index") is not None]
        indices = sorted(b["reading_index"] for b in narrative)
        check(f"narrative_indices_contiguous:{name}", indices == list(range(len(indices))), {"count": len(indices)})
        leaked = [b["id"] for b in narrative if b.get("role") in {"figure_caption", "table_caption", "table_note", "table_cell", "reference", "header_footer", "footnote"}]
        check(f"no_non_narrative_roles_in_reading_order:{name}", not leaked, leaked)

        try:
            evidence_rows = load_jsonl(output / artifacts["evidence.jsonl"])
            by_id = {b["id"]: b for b in blocks}
            evidence_ids = [row.get("block_id") for row in evidence_rows]
            coverage_ok = Counter(evidence_ids) == Counter(ids)
            bad_evidence = []
            for row in evidence_rows:
                source = by_id.get(row.get("block_id"))
                if source is None or source.get("raw_text") != row.get("quote"):
                    bad_evidence.append(row.get("block_id"))
            check(f"evidence_id_coverage_exact:{name}", coverage_ok, {"blocks": len(ids), "evidence_rows": len(evidence_rows)})
            check(f"evidence_quotes_match_raw_blocks:{name}", not bad_evidence, bad_evidence)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            check(f"evidence_jsonl_readable:{name}", False, str(exc))

        numbers = load_jsonl(output / artifacts["numbers.jsonl"])
        bad_numbers = []
        for number in numbers:
            try:
                normalized = Decimal(number["normalized_text"])
                exact = Decimal(number["exact_value"])
                if normalized != exact:
                    bad_numbers.append(number.get("normalized_text"))
            except (InvalidOperation, KeyError, TypeError):
                bad_numbers.append(number.get("normalized_text"))
        check(f"scientific_notation_arithmetic_consistent:{name}", not bad_numbers, bad_numbers)

        tables = load_json(output / artifacts["tables.json"], {})
        bad_cells = []
        for table in tables.get("tables", []):
            for cell in table.get("cells", []):
                if not (0 <= cell["row_index"] < table["row_count"] and 0 <= cell["col_index"] < table["col_count"]):
                    bad_cells.append({"table": table.get("id"), "cell": cell})
        check(f"table_cell_indices_in_bounds:{name}", not bad_cells, bad_cells)
        bad_spans = []
        bad_covered = []
        for table in tables.get("tables", []):
            origins = {(c["row_index"], c["col_index"]) for c in table.get("cells", [])}
            for cell in table.get("cells", []):
                if cell.get("span_status") == "resolved_by_pymupdf_refine":
                    rowspan, colspan = cell.get("rowspan"), cell.get("colspan")
                    if not (
                        isinstance(rowspan, int) and isinstance(colspan, int)
                        and rowspan >= 1 and colspan >= 1
                        and cell["row_index"] + rowspan <= table["row_count"]
                        and cell["col_index"] + colspan <= table["col_count"]
                    ):
                        bad_spans.append({"table": table["id"], "cell": cell})
            for slot in table.get("covered_slots", []):
                origin = slot.get("covered_by", {})
                if (origin.get("row_index"), origin.get("col_index")) not in origins:
                    bad_covered.append({"table": table["id"], "slot": slot})
        check(f"table_spans_in_bounds:{name}", not bad_spans, bad_spans)
        check(f"covered_slots_have_origins:{name}", not bad_covered, bad_covered)
        bad_merged = []
        for merged in tables.get("merged_tables", []):
            seen = set()
            for cell in merged.get("cells", []):
                key = (cell.get("merged_row_index"), cell.get("col_index"))
                if (
                    not isinstance(key[0], int) or not 0 <= key[0] < merged.get("merged_row_count", 0)
                    or not isinstance(key[1], int) or not 0 <= key[1] < merged.get("col_count", 0)
                    or key in seen
                ):
                    bad_merged.append({"merged": merged.get("id"), "cell": key})
                seen.add(key)
        check(f"merged_table_slots_unique_and_bounded:{name}", not bad_merged, bad_merged)

        reviews = load_jsonl(output / artifacts["review_queue.jsonl"])
        total_reviews += len(reviews)
        check(
            f"review_items_have_location:{name}",
            all(r.get("page") and (r.get("bbox") or r.get("crop")) for r in reviews),
            f"{len(reviews)} item(s) require visual review; this is not an extraction failure",
            severity="warning",
        )

    verification = {
        "checked_at": utc_now(),
        "mechanical_ok": all(c["ok"] for c in checks if c["severity"] == "error"),
        "block_count": total_blocks,
        "review_count": total_reviews,
        "checks": checks,
        "not_certified": [
            "verbatim correctness against the rendered paper",
            "semantic role and reading-order correctness",
            "merged-table and formula accuracy",
            "scientific answer correctness",
            "quality or efficiency gains over a baseline agent",
        ],
    }
    write_json(output / "verification.json", verification)
    print(json.dumps({
        "mechanical_ok": verification["mechanical_ok"],
        "block_count": total_blocks, "review_count": total_reviews,
        "failed_checks": [c["name"] for c in checks if not c["ok"] and c["severity"] == "error"],
    }, ensure_ascii=False, indent=2))
    return 0 if verification["mechanical_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
