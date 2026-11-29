#!/usr/bin/env python3
"""Structured table extraction and conservative cross-page continuation views."""
from __future__ import annotations

import re
from typing import Any

try:
    import pymupdf
except ImportError:
    pymupdf = None  # type: ignore


def compact(value: Any) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def normalized(value: Any) -> str:
    return compact(value).casefold()


def _header_record(table: Any) -> dict[str, Any]:
    header = getattr(table, "header", None)
    if header is None:
        return {"available": False}
    return {
        "available": True,
        "external": bool(header.external),
        "bbox": list(header.bbox) if header.bbox is not None else None,
        "cells": [list(x) if x is not None else None for x in header.cells],
        "names": list(header.names),
        "refined_header_rows": int(getattr(table, "header_rows", 0)),
        "section_rows": list(getattr(table, "section_rows", [])),
    }


def _fallback_cells(table: Any, matrix: list[list[Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    cells: list[dict[str, Any]] = []
    covered: list[dict[str, Any]] = []
    flags = ["spans_not_inferred"]
    for r, row in enumerate(table.rows):
        for c, bbox in enumerate(row.cells):
            value = matrix[r][c] if r < len(matrix) and c < len(matrix[r]) else None
            if bbox is None:
                covered.append({
                    "row_index": r, "col_index": c,
                    "status": "covered_or_irregular_gap_unresolved",
                })
            cells.append({
                "row_index": r, "col_index": c, "index_base": 0,
                "bbox": list(bbox) if bbox is not None else None,
                "raw_text": value, "rowspan": None, "colspan": None,
                "span_status": "covered_or_gap_unresolved" if bbox is None else "not_inferred",
            })
    return cells, covered, flags


def _refined_cells(table: Any, matrix: list[list[Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    placements = getattr(table, "placements", None)
    if placements is None:
        return _fallback_cells(table, matrix)
    cells: list[dict[str, Any]] = []
    covered_slots: list[dict[str, Any]] = []
    flags: list[str] = []
    slot_to_origin: dict[tuple[int, int], int] = {}
    if len(placements) != table.row_count:
        raise ValueError("refined placement row count differs from logical row count")
    for r, compact_row in enumerate(placements):
        c = 0
        for cell in compact_row:
            while (r, c) in slot_to_origin:
                c += 1
            if cell.rowspan < 1 or cell.colspan < 1 or cell.bbox is None:
                raise ValueError("invalid refined cell geometry")
            origin_index = len(cells)
            value = cell.text
            if r >= len(matrix) or c >= len(matrix[r]) or matrix[r][c] != value:
                flags.append("refined_text_matrix_mismatch")
            cells.append({
                "row_index": r, "col_index": c, "index_base": 0,
                "bbox": list(cell.bbox), "raw_text": value,
                "rowspan": int(cell.rowspan), "colspan": int(cell.colspan),
                "tag": cell.tag, "span_status": "resolved_by_pymupdf_refine",
            })
            for dr in range(cell.rowspan):
                for dc in range(cell.colspan):
                    slot = (r + dr, c + dc)
                    if slot in slot_to_origin:
                        raise ValueError(f"overlapping refined placements at {slot}")
                    if r + dr >= table.row_count or c + dc >= table.col_count:
                        raise ValueError(f"refined placement exceeds logical grid at {slot}")
                    slot_to_origin[slot] = origin_index
            c += cell.colspan
    for (r, c), origin_index in sorted(slot_to_origin.items()):
        origin = cells[origin_index]
        if (r, c) == (origin["row_index"], origin["col_index"]):
            continue
        value = matrix[r][c] if r < len(matrix) and c < len(matrix[r]) else "missing"
        if value is not None:
            flags.append("covered_slot_contains_unexpected_text")
        covered_slots.append({
            "row_index": r, "col_index": c,
            "covered_by": {"row_index": origin["row_index"], "col_index": origin["col_index"]},
            "status": "covered_by_resolved_span",
        })
    expected_slots = table.row_count * table.col_count
    if len(slot_to_origin) != expected_slots:
        flags.append("irregular_grid_has_unassigned_slots")
    return cells, covered_slots, sorted(set(flags))


def _x_edges(cells: list[dict[str, Any]]) -> list[float]:
    return sorted({round(float(x), 4) for cell in cells if cell.get("bbox") for x in (cell["bbox"][0], cell["bbox"][2])})


def _clip_check(handle: Any, cells: list[dict[str, Any]]) -> list[str]:
    flags: list[str] = []
    # Clipping is an independent cross-check, not a replacement for table.extract().
    for cell in cells:
        if len(flags) > 20:
            break
        if not cell.get("raw_text") or not cell.get("bbox"):
            continue
        try:
            if pymupdf is None:
                return flags
            clipped = handle.get_text("text", clip=pymupdf.Rect(cell["bbox"]), sort=True).strip()
            if compact(clipped) != compact(cell["raw_text"]):
                cell["clip_text"] = clipped
                cell["clip_match"] = False
                flags.append("cell_clip_text_mismatch")
            else:
                cell["clip_match"] = True
        except Exception:
            cell["clip_match"] = None
    return sorted(set(flags))


def _rejection_reason(matrix: list[list[Any]]) -> str | None:
    if not matrix:
        return "empty_table_candidate"
    col_count = max((len(row) for row in matrix), default=0)
    nonempty_columns = 0
    for col in range(col_count):
        if any(col < len(row) and row[col] not in (None, "") and str(row[col]).strip() for row in matrix):
            nonempty_columns += 1
    if col_count >= 2 and nonempty_columns < 2:
        return "fewer_than_two_nonempty_columns__likely_diagram"
    if len(matrix) == 1 and sum("\n" in str(value) for value in matrix[0] if value) >= 2:
        return "single_row_multiline_axis_text__likely_plot"
    return None


def _fallback_table(table: Any, table_id: str, page_number: int, strategy: str, error: Exception) -> dict[str, Any]:
    matrix = table.extract()
    row_count = len(matrix)
    col_count = max((len(row) for row in matrix), default=0)
    cells: list[dict[str, Any]] = []
    for row_index, row in enumerate(matrix):
        for col_index in range(col_count):
            bbox = None
            try:
                raw_bbox = table.rows[row_index].cells[col_index]
                if raw_bbox is not None:
                    bbox = list(raw_bbox)
            except Exception:
                pass
            value = row[col_index] if col_index < len(row) else None
            cells.append({
                "id": f"{table_id}.r{row_index:03d}c{col_index:03d}",
                "page": page_number, "bbox": bbox, "row_index": row_index, "col_index": col_index,
                "raw_text": value if value is not None else "",
                "rowspan": None, "colspan": None, "tag": None,
                "span_status": "unresolved_refinement_failure",
            })
    try:
        header = _header_record(table)
    except Exception:
        header = {"external": None, "refined_header_rows": 0, "rows": []}
    return {
        "id": table_id, "page": page_number, "bbox": list(table.bbox),
        "row_count": row_count, "col_count": col_count,
        "cells": cells, "covered_slots": [], "raw_matrix": matrix,
        "header": header, "x_edges": _x_edges(cells), "detection_strategy": strategy,
        "review_flags": ["refined_placement_failed", "spans_unresolved"],
        "refinement_error": f"{type(error).__name__}: {error}",
        "merged_cell_policy": "raw detector matrix preserved; spans remain unresolved",
    }


def extract_tables(doc: Any, pages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    tables: list[dict[str, Any]] = []
    errors: list[str] = []
    if doc is None:
        return tables, ["PDF handle unavailable"]
    for page in pages:
        handle = page.get("handle")
        if handle is None or not hasattr(handle, "find_tables"):
            continue
        try:
            found = handle.find_tables(refine=True, use_layout=False)
            strategy = "refined_lines"
            if not found.tables:
                # Borderless tables need the engine's layout/text strategy.
                found = handle.find_tables(refine=True)
                strategy = "refined_layout_fallback"
        except Exception as exc:
            errors.append(f"page {page['page']}: {type(exc).__name__}: {exc}")
            continue
        for ordinal, table in enumerate(found.tables):
            table_id = f"p{page['page']:03d}.tab{ordinal:02d}"
            try:
                matrix = table.extract()
                rejection = _rejection_reason(matrix)
                if rejection:
                    errors.append(f"page {page['page']} table {ordinal}: rejected candidate: {rejection}")
                    continue
                cells, covered, flags = _refined_cells(table, matrix)
                header = _header_record(table)
                if header.get("external") and header.get("refined_header_rows", 0):
                    flags.append("external_header_conflicts_with_internal_header_tags")
                flags.extend(_clip_check(handle, cells))
                tables.append({
                    "id": table_id, "page": page["page"], "bbox": list(table.bbox),
                    "row_count": int(table.row_count), "col_count": int(table.col_count),
                    "cells": cells, "covered_slots": covered, "raw_matrix": matrix,
                    "header": header, "x_edges": _x_edges(cells),
                    "detection_strategy": strategy,
                    "review_flags": sorted(set(flags)),
                    "merged_cell_policy": "origins carry spans; covered slots reference their origin; unresolved gaps are never filled",
                })
            except Exception as exc:
                errors.append(f"page {page['page']} table {ordinal}: {type(exc).__name__}: {exc}")
                try:
                    tables.append(_fallback_table(table, table_id, page["page"], strategy, exc))
                except Exception as fallback_exc:
                    errors.append(f"page {page['page']} table {ordinal} fallback: {type(fallback_exc).__name__}: {fallback_exc}")
    return tables, errors


def _header_signature(table: dict[str, Any]) -> list[list[tuple[str, int, int]]] | None:
    header = table.get("header", {})
    if header.get("external"):
        return None
    count = int(header.get("refined_header_rows", 0))
    if count <= 0:
        return None
    rows: list[list[tuple[str, int, int]]] = []
    for r in range(count):
        row = [
            (normalized(c.get("raw_text")), int(c.get("rowspan") or 0), int(c.get("colspan") or 0))
            for c in table["cells"] if c["row_index"] == r
        ]
        if not row or not any(label and not re.fullmatch(r"[\d.+\-–—]+", label) for label, _, _ in row):
            return None
        rows.append(row)
    return rows


def _geometry_compatible(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left["col_count"] != right["col_count"]:
        return False
    lx, rx = left.get("x_edges", []), right.get("x_edges", [])
    if len(lx) != len(rx) or not lx:
        return False
    scale = max(1.0, abs(lx[-1] - lx[0]), abs(rx[-1] - rx[0]))
    tolerance = max(2.0, scale * 0.01)
    return all(abs(a - b) <= tolerance for a, b in zip(lx, rx))


def merge_cross_page_tables(
    tables: list[dict[str, Any]], pages: list[dict[str, Any]], captions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Create merged logical views only with repeated structured headers and geometry."""
    merged: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] = []
    by_page = {page["page"]: page for page in pages}
    for left in tables:
        candidates = [t for t in tables if t["page"] == left["page"] + 1]
        for right in candidates:
            reasons: list[str] = []
            if not _geometry_compatible(left, right):
                continue
            left_page, right_page = by_page[left["page"]], by_page[right["page"]]
            if abs(left_page["width"] / left_page["height"] - right_page["width"] / right_page["height"]) > 0.02:
                continue
            if left["bbox"][3] < left_page["height"] * 0.55 or right["bbox"][1] > right_page["height"] * 0.45:
                continue
            left_header, right_header = _header_signature(left), _header_signature(right)
            explicit = any(
                c.get("role") == "table_caption" and c.get("page") == right["page"]
                and re.search(r"\b(?:continued|continuation|cont\.)\b|续表", c.get("raw_text", ""), re.I)
                for c in captions
            )
            if left_header is None or left_header != right_header:
                if explicit:
                    reviews.append({
                        "issue": "cross_page_table_header_mismatch", "page": right["page"],
                        "bbox": right["bbox"], "status": "needs_visual_review",
                        "reason": "explicit continuation caption exists, but structured headers do not match",
                    })
                continue
            reasons.append("identical structured repeated header")
            reasons.append("aligned columns on consecutive pages")
            reasons.append("lower-page to upper-page positional continuity")
            if explicit:
                reasons.append("explicit continuation caption")
            # A new non-continuation table caption vetoes automatic merging.
            new_caption = any(
                c.get("role") == "table_caption" and c.get("page") == right["page"]
                and not re.search(r"\b(?:continued|continuation|cont\.)\b|续表", c.get("raw_text", ""), re.I)
                for c in captions
            )
            if new_caption:
                continue
            body_cells: list[dict[str, Any]] = []
            row_offset = 0
            for part_index, part in enumerate((left, right)):
                header_rows = int(part["header"].get("refined_header_rows", 0))
                for cell in part["cells"]:
                    if cell["row_index"] < header_rows:
                        continue
                    body_cells.append({
                        "part_id": part["id"], "part_index": part_index,
                        "source_page": part["page"],
                        "merged_row_index": row_offset + cell["row_index"] - header_rows,
                        **cell,
                    })
                row_offset += part["row_count"] - header_rows
            merged.append({
                "id": f"merge.{left['id']}.{right['id']}",
                "part_ids": [left["id"], right["id"]],
                "source_pages": [left["page"], right["page"]],
                "col_count": left["col_count"], "merged_row_count": row_offset,
                "header": left["header"],
                "header_cells": [c for c in left["cells"] if c["row_index"] < int(left["header"].get("refined_header_rows", 0))],
                "cells": body_cells,
                "merge_evidence": reasons,
                "policy": "original page parts are unchanged; only the repeated logical header is suppressed in this merged body view",
            })
    return merged, reviews
