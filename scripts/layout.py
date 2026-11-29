#!/usr/bin/env python3
"""Deterministic one/two/three-column ordering from line and block geometry."""
from __future__ import annotations

import statistics
from typing import Any


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _vertical_overlap(lines: list[dict[str, Any]], other: list[dict[str, Any]]) -> float:
    total = 0.0
    for left in lines:
        for right in other:
            total += _overlap(left["bbox"][1], left["bbox"][3], right["bbox"][1], right["bbox"][3])
    return total


def _line_clusters(blocks: list[dict[str, Any]], tolerance: float) -> list[dict[str, Any]]:
    lines = [line for block in blocks for line in block.get("lines", []) if line.get("text", "").strip()]
    lines.sort(key=lambda line: (line["bbox"][0], line["bbox"][2], line["bbox"][1], line["id"]))
    clusters: list[dict[str, Any]] = []
    for line in lines:
        x0, _, x1, _ = line["bbox"]
        if not clusters or x0 > clusters[-1]["x1"] + tolerance:
            clusters.append({"x0": x0, "x1": x1, "lines": [line]})
        else:
            clusters[-1]["x1"] = max(clusters[-1]["x1"], x1)
            clusters[-1]["lines"].append(line)
    return clusters


def split_mixed_column_blocks(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Split a raw block only when disjoint multi-line columns are explicit."""
    issues: list[dict[str, Any]] = []
    for page in pages:
        sizes = [
            span["font_size"] for block in page["blocks"] for line in block.get("lines", [])
            for span in line.get("spans", []) if span.get("font_size", 0) > 2
        ]
        body_size = statistics.median(sizes) if sizes else 10.0
        new_blocks: list[dict[str, Any]] = []
        for block in page["blocks"]:
            lines = block.get("lines", [])
            clusters = _line_clusters([block], max(4.0, body_size * 0.4)) if len(lines) >= 4 else []
            if not (2 <= len(clusters) <= 3) or any(len(c["lines"]) < 2 for c in clusters):
                new_blocks.append(block)
                continue
            heights = [line["bbox"][3] - line["bbox"][1] for line in lines]
            min_overlap = 2 * statistics.median(heights) if heights else 10
            if any(_vertical_overlap(clusters[i]["lines"], clusters[i + 1]["lines"]) < min_overlap for i in range(len(clusters) - 1)):
                new_blocks.append(block)
                continue
            for part, cluster in enumerate(clusters):
                suffix = chr(ord("x") + part)
                new_id = block["id"] + suffix
                part_lines = sorted(cluster["lines"], key=lambda line: (line["bbox"][1], line["bbox"][0], line["id"]))
                new_block = dict(block)
                new_block["id"] = new_id
                new_block["source_block_id"] = block["id"]
                new_block["raw_ordinal"] = block["raw_ordinal"] + (part + 1) / 1000.0
                new_block["lines"] = []
                for line_ordinal, old_line in enumerate(part_lines):
                    line = dict(old_line)
                    line["id"] = f"{new_id}.l{line_ordinal:02d}"
                    line["spans"] = []
                    for span_ordinal, old_span in enumerate(old_line["spans"]):
                        span = dict(old_span)
                        span["id"] = f"{line['id']}.s{span_ordinal:02d}"
                        line["spans"].append(span)
                    new_block["lines"].append(line)
                new_block["raw_text"] = "\n".join(line["text"] for line in new_block["lines"])
                new_block["bbox"] = _union([line["bbox"] for line in new_block["lines"]])
                new_block["layout_flags"] = list(block.get("layout_flags", [])) + ["split_mixed_column_raw_block"]
                new_blocks.append(new_block)
        page["blocks"] = new_blocks
    return issues


def _spanning(block: dict[str, Any], content_x0: float, content_x1: float) -> bool:
    x0, _, x1, _ = block["bbox"]
    content_width = max(1.0, content_x1 - content_x0)
    width_fraction = (x1 - x0) / content_width
    left_fraction = max(0.0, x0 - content_x0) / content_width
    right_fraction = max(0.0, content_x1 - x1) / content_width
    if width_fraction >= 0.86 and left_fraction < 0.12 and right_fraction < 0.12:
        return True
    # Centered titles/author lines may occupy only half of the text width but
    # still cross a two-column gutter.  Require both side margins so a wide
    # main column is not mistaken for a page-wide band.
    center = (content_x0 + content_x1) / 2
    block_center = (x0 + x1) / 2
    if (
        block.get("role") in {"title", "authors", "affiliation"}
        and left_fraction > 0.04 and right_fraction > 0.04
        and abs(block_center - center) <= content_width * 0.08
    ):
        return True
    return (
        width_fraction >= 0.45 and (left_fraction > 0.02 or block.get("role") == "abstract")
        and right_fraction > 0.02
        and x0 < center - content_width * 0.12 and x1 > center + content_width * 0.06
    )


def _order_band(blocks: list[dict[str, Any]], page: dict[str, Any], band_index: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    if len(blocks) < 2:
        return list(blocks), issues
    sizes = [
        span["font_size"] for block in blocks for line in block.get("lines", [])
        for span in line.get("spans", []) if span.get("font_size", 0) > 2
    ]
    body_size = statistics.median(sizes) if sizes else 10.0
    clusters = _line_clusters(blocks, max(4.0, body_size * 0.4))
    # More than three x clusters usually reflects indentation, ragged text or a
    # mixed layout.  Conservative vertical order is safer than invented columns.
    if not (2 <= len(clusters) <= 3):
        for block in blocks:
            block["column_index"] = 0
            block["order_confidence"] = "medium"
            block["order_basis"] = "single-column or unresolved mixed band"
        if len(clusters) > 3:
            issues.append({
                "issue": "ambiguous_column_layout", "page": page["page"],
                "bbox": _union([b["bbox"] for b in blocks]),
                "block_ids": [b["id"] for b in blocks], "band_index": band_index,
                "candidate_columns": len(clusters), "status": "needs_visual_review",
            })
        return sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0], b["raw_ordinal"], b["id"])), issues

    heights = [line["bbox"][3] - line["bbox"][1] for c in clusters for line in c["lines"]]
    min_overlap = 2 * statistics.median(heights) if heights else 10
    if any(len(c["lines"]) < 2 for c in clusters) or any(
        _vertical_overlap(clusters[i]["lines"], clusters[i + 1]["lines"]) < min_overlap
        for i in range(len(clusters) - 1)
    ):
        return sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0], b["raw_ordinal"], b["id"])), issues

    column_groups: list[list[dict[str, Any]]] = [[] for _ in clusters]
    fractions: dict[str, float] = {}
    for block in blocks:
        x0, _, x1, _ = block["bbox"]
        scores = [_overlap(x0, x1, cluster["x0"], cluster["x1"]) for cluster in clusters]
        column_index = max(range(len(scores)), key=lambda index: (scores[index], -index))
        best_overlap = scores[column_index]
        if best_overlap <= 0:
            continue
        fraction = best_overlap / max(1.0, x1 - x0)
        fractions[block["id"]] = fraction
        column_groups[column_index].append(block)
        block["column_index"] = column_index
        block["layout_region_id"] = f"p{page['page']:03d}.band{band_index:02d}"
        block["order_confidence"] = "high" if fraction >= 0.7 else "low"
        block["order_basis"] = f"{len(clusters)}-column line-projection clustering"
        if fraction < 0.7:
            block.setdefault("layout_flags", []).append("ambiguous_column_assignment")
            issues.append({
                "issue": "ambiguous_column_assignment", "page": page["page"],
                "block_id": block["id"], "bbox": block["bbox"],
                "status": "needs_visual_review", "overlap_fraction": fraction,
            })
    ordered: list[dict[str, Any]] = []
    for column_blocks in column_groups:
        column_blocks.sort(key=lambda b: (b["bbox"][1], b["bbox"][0], b["raw_ordinal"], b["id"]))
        ordered.extend(column_blocks)
    if len(ordered) != len(blocks) or {b["id"] for b in ordered} != {b["id"] for b in blocks}:
        issues.append({
            "issue": "column_assignment_coverage_error", "page": page["page"],
            "bbox": _union([b["bbox"] for b in blocks]), "status": "needs_visual_review",
        })
        return sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0], b["raw_ordinal"], b["id"])), issues
    return ordered, issues


def order_page(page: dict[str, Any]) -> list[dict[str, Any]]:
    blocks = [b for b in page["blocks"] if b["role"] not in {"header_footer", "table_cell", "figure_text"}]
    if not blocks:
        return []
    content_x0 = min(b["bbox"][0] for b in blocks)
    content_x1 = max(b["bbox"][2] for b in blocks)
    ordered: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    band: list[dict[str, Any]] = []
    band_index = 0
    for block in sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0], b["raw_ordinal"], b["id"])):
        if _spanning(block, content_x0, content_x1):
            if band:
                band_ordered, band_issues = _order_band(band, page, band_index)
                ordered.extend(band_ordered); issues.extend(band_issues)
                band = []
                band_index += 1
            block["column_index"] = 0
            block["layout_region_id"] = f"p{page['page']:03d}.band{band_index:02d}"
            block["order_confidence"] = "high"
            block["order_basis"] = "content-width spanning band separator"
            ordered.append(block)
            band_index += 1
        else:
            band.append(block)
    if band:
        band_ordered, band_issues = _order_band(band, page, band_index)
        ordered.extend(band_ordered); issues.extend(band_issues)
    for position, block in enumerate(ordered):
        block["page_order"] = position
    page["layout_issues"] = issues
    return ordered


def order_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for page in pages:
        order_page(page)
        issues.extend(page.get("layout_issues", []))
    return issues
