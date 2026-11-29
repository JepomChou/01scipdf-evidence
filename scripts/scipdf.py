#!/usr/bin/env python3
"""Layout-aware scientific PDF extraction with block-level provenance.

The extractor deliberately keeps raw text separate from normalized text.  It
classifies content before constructing the narrative reading order, so figure
captions, table notes, references, footnotes and running headers do not silently
become body paragraphs.  It is a baseline, not a universal PDF parser.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

from layout import order_pages, split_mixed_column_blocks
from tables import extract_tables as extract_tables_structured, merge_cross_page_tables

try:
    import pymupdf as fitz
except ImportError:  # older package name
    try:
        import fitz  # type: ignore
    except ImportError:
        fitz = None  # type: ignore


CAPTION_RE = re.compile(
    r"^\s*(?:fig(?:ure)?\.?|table|图|表)\s*[:.]?\s*(?:[ivxlcdm]+|\d+|[A-Z]?\d+)\b",
    re.IGNORECASE,
)
HEADING_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)(?:[.)]|\s+)\s*(\S.*)")
REFERENCE_HEADING_RE = re.compile(r"^\s*(?:references|bibliography|参考文献)\s*$", re.I)
APPENDIX_HEADING_RE = re.compile(
    r"^\s*(?i:appendix|appendices|supplementary materials?|附录)(?:\s+[A-Z0-9]+)?\s*(?:[:.-]\s*\S.*)?$"
)
BODY_REFERENCE_RE = re.compile(
    r"^\s*(?:fig(?:ure)?\.?|table|图|表)\s*[:.]?\s*(?:[ivxlcdm]+|\d+|[A-Z]?\d+)\s+"
    r"(?:shows?|demonstrates?|illustrates?|presents?|depicts?|indicates?|reports?|summarizes?|显示|表明|给出|展示)\b",
    re.I,
)
POST_REFERENCE_HEADING_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*[.)]?\s+)?(?i:appendix|appendices|supplementary materials?|附录)(?:\s+[A-Z0-9]+)?\s*(?:[:.-]\s*\S.*)?$"
)
ABSTRACT_RE = re.compile(r"^\s*(?:abstract|摘要)\s*[:.]?\s*(.*)$", re.I)
KEYWORDS_RE = re.compile(r"^\s*(?:key\s*words?|keywords?|关键词)\s*[:：]", re.I)
EQUATION_NUMBER_RE = re.compile(r"\(\s*([A-Za-z]?\d+(?:[.-]\d+)*)\s*\)\s*$")
TABLE_NOTE_RE = re.compile(r"^\s*(?:note|notes|source|注|说明|数据来源)\s*[:：.]", re.I)
PAGE_NUMBER_RE = re.compile(r"^\s*(?:page\s+)?\d+(?:\s*(?:of|/)\s*\d+)?\s*$", re.I)
AFFILIATION_RE = re.compile(
    r"\b(?:university|institute|institution|college|school|department|laboratory|academy|hospital|center|centre|research|microsoft|google|deepmind|openai)\b|大学|学院|研究院|实验室|医院|中心",
    re.I,
)
CONTACT_RE = re.compile(r"(?:[\w.+-]+@[\w.-]+|https?://|www\.)", re.I)
TERMINAL_RE = re.compile(r"[.!?。！？；;:：)\]}]$")
SUPERSCRIPT_TRANS = str.maketrans({
    "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
    "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
    "⁻": "-", "⁺": "+", "−": "-", "–": "-", "—": "-",
})
SUPERSCRIPT_CHARS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺"
UNICODE_SCI_RE = re.compile(
    r"(?P<mantissa>[+-]?(?:\d+(?:\.\d*)?|\.\d+))?\s*[×x]\s*10\s*(?P<exp>[" + SUPERSCRIPT_CHARS + "]+)"
)
FLATTENED_SCI_RE = re.compile(
    r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)?\s*[×x]\s*10\s*(?:[-+−–]\s*)?\d+"
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def normalized_for_repeat(text: str) -> str:
    text = compact(text).casefold()
    text = re.sub(r"\d+", "#", text)
    return text[:180]


def bbox_union(boxes: list[list[float]]) -> list[float]:
    if not boxes:
        return [0.0, 0.0, 0.0, 0.0]
    return [
        min(b[0] for b in boxes), min(b[1] for b in boxes),
        max(b[2] for b in boxes), max(b[3] for b in boxes),
    ]


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def write_json(path: Path, value: Any) -> None:
    write_text_atomic(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    write_text_atomic(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def empty_pdf_result(path: Path, status: str, reason: str) -> dict[str, Any]:
    return {
        "input_file": str(path), "status": status, "reason": reason,
        "blocks": [], "pages": [], "tables": [], "captions": [],
        "formulas": [], "numbers": [], "review_queue": [],
    }


def extract_with_pdftotext(pdf_path: Path) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
    """Fallback to Poppler's word/line/block bounding boxes when PyMuPDF is absent."""
    import xml.etree.ElementTree as ET
    if not shutil.which("pdftotext"):
        raise RuntimeError("neither PyMuPDF nor pdftotext is available")
    proc = subprocess.run(
        ["pdftotext", "-bbox-layout", str(pdf_path), "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError("pdftotext failed: " + proc.stderr.decode("utf-8", "replace")[:500])

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    root = ET.fromstring(proc.stdout)
    pages: list[dict[str, Any]] = []
    for page_index, page_el in enumerate(e for e in root.iter() if local(e.tag) == "page"):
        page_blocks: list[dict[str, Any]] = []
        for block_ordinal, block_el in enumerate(e for e in page_el.iter() if local(e.tag) == "block"):
            lines: list[dict[str, Any]] = []
            block_id = f"p{page_index + 1:03d}.b{block_ordinal:03d}"
            for line_ordinal, line_el in enumerate(e for e in block_el.iter() if local(e.tag) == "line"):
                words = [e for e in line_el.iter() if local(e.tag) == "word"]
                spans = []
                for word_ordinal, word in enumerate(words):
                    text = "".join(word.itertext())
                    if not text:
                        continue
                    x0 = float(word.attrib["xMin"]); y0 = float(word.attrib["yMin"])
                    x1 = float(word.attrib["xMax"]); y1 = float(word.attrib["yMax"])
                    spans.append({
                        "id": f"{block_id}.l{line_ordinal:02d}.s{word_ordinal:02d}",
                        "text": text, "bbox": [x0, y0, x1, y1],
                        "font_size": y1 - y0, "font": "pdftotext", "flags": 0,
                        "char_count": len(text),
                    })
                if spans:
                    lines.append({
                        "id": f"{block_id}.l{line_ordinal:02d}",
                        "text": " ".join(s["text"] for s in spans),
                        "bbox": bbox_union([s["bbox"] for s in spans]), "spans": spans,
                    })
            if lines:
                page_blocks.append({
                    "id": block_id, "page": page_index + 1, "raw_ordinal": block_ordinal,
                    "bbox": bbox_union([line["bbox"] for line in lines]), "lines": lines,
                    "raw_text": "\n".join(line["text"] for line in lines),
                    "role": "unclassified", "role_confidence": "low",
                    "reading_index": None, "section_path": [],
                    "extraction_method": "pdftotext_bbox_layout",
                })
        pages.append({
            "page": page_index + 1, "width": float(page_el.attrib["width"]),
            "height": float(page_el.attrib["height"]), "blocks": page_blocks,
        })
    return None, pages, []


def extract_raw_pages(pdf_path: Path) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract text spans and image rectangles without changing glyph text."""
    if fitz is None or os.environ.get("SCIPDF_FORCE_PDFTOTEXT") == "1":
        return extract_with_pdftotext(pdf_path)
    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        raise RuntimeError(f"PDF open failed: {type(exc).__name__}: {exc}") from exc
    if getattr(doc, "needs_pass", False):
        doc.close()
        raise PermissionError("encrypted PDF requires a password; no bypass is attempted")

    pages: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    for page_index, page in enumerate(doc):
        raw = page.get_text("rawdict", sort=False)
        width, height = float(page.rect.width), float(page.rect.height)
        blocks: list[dict[str, Any]] = []
        text_ordinal = 0
        for raw_ordinal, raw_block in enumerate(raw.get("blocks", [])):
            if raw_block.get("type") == 1:
                image_id = f"p{page_index + 1:03d}.img{len(images) + 1:03d}"
                images.append({
                    "id": image_id, "page": page_index + 1,
                    "bbox": [float(x) for x in raw_block.get("bbox", (0, 0, 0, 0))],
                    "kind": "embedded_image",
                })
                continue
            if raw_block.get("type") != 0:
                continue
            block_id = f"p{page_index + 1:03d}.b{text_ordinal:03d}"
            text_ordinal += 1
            lines: list[dict[str, Any]] = []
            for line_ordinal, raw_line in enumerate(raw_block.get("lines", [])):
                line_id = f"{block_id}.l{line_ordinal:02d}"
                spans: list[dict[str, Any]] = []
                for span_ordinal, raw_span in enumerate(raw_line.get("spans", [])):
                    chars = raw_span.get("chars", [])
                    text = "".join(c.get("c", "") for c in chars)
                    if not text and raw_span.get("text"):
                        text = raw_span["text"]
                    if not text:
                        continue
                    origins = [
                        float(c["origin"][1]) for c in chars
                        if isinstance(c.get("origin"), (list, tuple)) and len(c["origin"]) >= 2
                    ]
                    spans.append({
                        "id": f"{line_id}.s{span_ordinal:02d}",
                        "text": text,
                        "bbox": [float(x) for x in raw_span.get("bbox", (0, 0, 0, 0))],
                        "font_size": float(raw_span.get("size", 0.0)),
                        "font": raw_span.get("font"),
                        "flags": int(raw_span.get("flags", 0)),
                        "char_count": len(chars) if chars else len(text),
                        "baseline": statistics.median(origins) if origins else None,
                    })
                if not spans:
                    continue
                lines.append({
                    "id": line_id,
                    "text": "".join(s["text"] for s in spans),
                    "bbox": bbox_union([s["bbox"] for s in spans]),
                    "spans": spans,
                })
            if not lines:
                continue
            blocks.append({
                "id": block_id, "page": page_index + 1,
                "raw_ordinal": raw_ordinal,
                "bbox": bbox_union([line["bbox"] for line in lines]),
                "lines": lines,
                "raw_text": "\n".join(line["text"] for line in lines),
                "role": "unclassified", "role_confidence": "low",
                "reading_index": None, "section_path": [],
                "extraction_method": "pdf_text_layer_rawdict",
            })
        pages.append({
            "page": page_index + 1, "width": width, "height": height,
            "blocks": blocks,
        })
    return doc, pages, images


def merge_split_heading_blocks(pages: list[dict[str, Any]]) -> None:
    """Join a number-only PDF block to an adjacent same-baseline heading title."""
    number_only = re.compile(r"^\d+(?:\.\d+)*[.)]?$")
    for page in pages:
        used: set[str] = set()
        merged_blocks: list[dict[str, Any]] = []
        for block in page["blocks"]:
            if block["id"] in used:
                continue
            if block.get("role") == "table_cell":
                merged_blocks.append(block)
                continue
            text = compact(block["raw_text"])
            if not number_only.fullmatch(text):
                merged_blocks.append(block)
                continue
            x0, y0, x1, y1 = block["bbox"]
            candidates = []
            for other in page["blocks"]:
                if other["id"] == block["id"] or other["id"] in used or other.get("role") == "table_cell":
                    continue
                ox0, oy0, ox1, oy1 = other["bbox"]
                gap = ox0 - x1
                overlap = max(0.0, min(y1, oy1) - max(y0, oy0))
                size = _block_font_size(block)
                other_size = _block_font_size(other)
                if (
                    -2 <= gap <= 72 and overlap >= min(y1 - y0, oy1 - oy0) * 0.7
                    and other_size and abs(other_size - size) <= max(size, other_size) * 0.2
                    and len(compact(other["raw_text"])) < 200
                    and re.search(r"[A-Za-z\u4e00-\u9fff]", other["raw_text"])
                    and any(span["flags"] & 16 for line in other["lines"] for span in line["spans"])
                ):
                    candidates.append((max(gap, 0), other["raw_ordinal"], other))
            if not candidates:
                merged_blocks.append(block)
                continue
            other = min(candidates, key=lambda item: (item[0], item[1]))[2]
            merged = dict(block)
            merged["raw_text"] = text + " " + compact(other["raw_text"])
            merged["bbox"] = bbox_union([block["bbox"], other["bbox"]])
            merged["lines"] = block["lines"] + other["lines"]
            merged["source_block_ids"] = [block["id"], other["id"]]
            merged["source_quotes"] = [block["raw_text"], other["raw_text"]]
            merged["layout_flags"] = list(block.get("layout_flags", [])) + ["merged_number_and_heading_title"]
            merged["role"] = "unclassified"
            merged_blocks.append(merged)
            used.add(other["id"])
        page["blocks"] = merged_blocks


def merge_display_equation_blocks(pages: list[dict[str, Any]]) -> None:
    """Collect same-line equation fragments only around a terminal equation number."""
    for page in pages:
        used: set[str] = set()
        result: list[dict[str, Any]] = []
        for block in page["blocks"]:
            if block["id"] in used:
                continue
            if block.get("role") in {"header_footer", "table_cell"} or not EQUATION_NUMBER_RE.search(compact(block["raw_text"])):
                result.append(block)
                continue
            x0, y0, x1, y1 = block["bbox"]
            group = [block]
            for other in page["blocks"]:
                if other["id"] == block["id"] or other["id"] in used:
                    continue
                if other.get("role") in {"header_footer", "table_cell"}:
                    continue
                other_text = compact(other["raw_text"])
                if EQUATION_NUMBER_RE.search(other_text) or len(other_text) > 300:
                    continue
                ox0, oy0, ox1, oy1 = other["bbox"]
                overlap = max(0.0, min(y1, oy1) - max(y0, oy0))
                min_height = max(0.1, min(y1 - y0, oy1 - oy0))
                if overlap >= min_height * 0.3 and ox0 < x1 + 5 and ox1 > x0 - 5:
                    group.append(other)
            combined = "\n".join(compact(b["raw_text"]) for b in sorted(group, key=lambda b: (b["bbox"][0], b["bbox"][1], b["raw_ordinal"])))
            math_density = sum(combined.count(c) for c in "=±×÷∑∫√∞αβγδθλμπσφω²³⁻")
            if len(group) == 1 or math_density < 1:
                result.append(block)
                continue
            group.sort(key=lambda b: (b["bbox"][0], b["bbox"][1], b["raw_ordinal"]))
            merged = dict(block)
            merged["raw_text"] = combined
            merged["bbox"] = bbox_union([b["bbox"] for b in group])
            merged["lines"] = [line for b in group for line in b["lines"]]
            merged["source_block_ids"] = [b["id"] for b in group]
            merged["source_quotes"] = [b["raw_text"] for b in group]
            merged["layout_flags"] = list(block.get("layout_flags", [])) + ["merged_display_equation_fragments"]
            merged["role"] = "unclassified"
            result.append(merged)
            used.update(b["id"] for b in group if b["id"] != block["id"])
        page["blocks"] = result


def body_font_size(pages: list[dict[str, Any]]) -> float:
    sizes: list[float] = []
    for page in pages:
        for block in page["blocks"]:
            text = compact(block["raw_text"])
            if len(text) < 20:
                continue
            for line in block["lines"]:
                for span in line["spans"]:
                    if span["font_size"] > 2 and len(span["text"].strip()) >= 3:
                        sizes.append(span["font_size"])
    return statistics.median(sizes) if sizes else 10.0


def mark_running_headers(pages: list[dict[str, Any]]) -> None:
    """Mark, never delete, recurring top/bottom lines and isolated page numbers."""
    counts: Counter[str] = Counter()
    for page in pages:
        seen = set()
        for block in page["blocks"]:
            y0, y1 = block["bbox"][1], block["bbox"][3]
            if y0 < page["height"] * 0.12 or y1 > page["height"] * 0.88:
                seen.add(normalized_for_repeat(block["raw_text"]))
        counts.update(seen)
    threshold = max(2, math.ceil(len(pages) * 0.5)) if len(pages) > 1 else 2
    for page in pages:
        for block in page["blocks"]:
            text = compact(block["raw_text"])
            key = normalized_for_repeat(text)
            y0, y1 = block["bbox"][1], block["bbox"][3]
            marginal = y0 < page["height"] * 0.12 or y1 > page["height"] * 0.88
            repeated = counts[key] >= threshold and 0 < len(text) <= 180
            page_number = marginal and bool(PAGE_NUMBER_RE.match(text))
            if repeated or page_number:
                block["role"] = "header_footer"
                block["role_confidence"] = "high" if repeated or page_number else "medium"
                block["role_basis"] = "cross-page repetition and margin position" if repeated else "isolated margin page number"
            if page_number:
                page["printed_page"] = text
        for block in page["blocks"]:
            block["printed_page"] = page.get("printed_page")


def _retag_block(block: dict[str, Any], new_id: str, lines: list[dict[str, Any]], part: int) -> dict[str, Any]:
    retagged = dict(block)
    retagged["id"] = new_id
    retagged["lines"] = []
    retagged["raw_ordinal"] = block["raw_ordinal"] + part / 100.0
    for line_ordinal, old_line in enumerate(lines):
        line = dict(old_line)
        line["id"] = f"{new_id}.l{line_ordinal:02d}"
        line["spans"] = []
        for span_ordinal, old_span in enumerate(old_line["spans"]):
            span = dict(old_span)
            span["id"] = f"{line['id']}.s{span_ordinal:02d}"
            line["spans"].append(span)
        retagged["lines"].append(line)
    retagged["raw_text"] = "\n".join(line["text"] for line in retagged["lines"])
    retagged["bbox"] = bbox_union([line["bbox"] for line in retagged["lines"]])
    retagged["role"] = "unclassified"
    retagged["role_confidence"] = "low"
    return retagged


def split_structural_blocks(pages: list[dict[str, Any]]) -> None:
    """Split mixed extractor blocks at headings, captions, notes and abstracts.

    PDF text blocks are visual groupings, not reliable semantic paragraphs.  A
    heading at the end of an abstract block must never inherit the abstract role.
    """
    for page in pages:
        new_blocks: list[dict[str, Any]] = []
        for block in page["blocks"]:
            if block["role"] == "header_footer":
                new_blocks.append(block)
                continue
            segments: list[list[dict[str, Any]]] = []
            current: list[dict[str, Any]] = []
            for line in block["lines"]:
                text = compact(line["text"])
                is_heading = bool(HEADING_RE.match(text) or REFERENCE_HEADING_RE.match(text) or APPENDIX_HEADING_RE.match(text))
                is_boundary = bool(CAPTION_RE.match(text) or ABSTRACT_RE.match(text) or TABLE_NOTE_RE.match(text))
                is_arxiv_stamp = page["page"] == 1 and bool(re.match(r"arXiv:\s*\d", text, re.I))
                is_front_affiliation = (
                    page["page"] == 1 and line["bbox"][1] < page["height"] * 0.55
                    and len(text) <= 180 and not re.match(r"(?:we|this|the|our)\b", text, re.I)
                    and bool(AFFILIATION_RE.search(text) or CONTACT_RE.search(text))
                )
                if is_arxiv_stamp:
                    if current:
                        segments.append(current)
                        current = []
                    segments.append([line])
                elif is_heading:
                    if current:
                        segments.append(current)
                        current = []
                    segments.append([line])
                elif is_boundary or is_front_affiliation:
                    if current:
                        segments.append(current)
                    current = [line]
                else:
                    current.append(line)
            if current:
                segments.append(current)
            for part, lines in enumerate(segments):
                suffix = "" if part == 0 else chr(ord("a") + part - 1)
                new_blocks.append(_retag_block(block, block["id"] + suffix, lines, part))
        page["blocks"] = new_blocks


def _block_font_size(block: dict[str, Any]) -> float:
    sizes = [s["font_size"] for line in block["lines"] for s in line["spans"] if s["text"].strip()]
    return max(sizes) if sizes else 0.0


def _heading_style(block: dict[str, Any], body_size: float) -> bool:
    font_size = _block_font_size(block)
    bold = any(span["flags"] & 16 for line in block["lines"] for span in line["spans"])
    enlarged = font_size >= body_size * 1.08
    return font_size >= body_size * 0.85 and (bold or enlarged)


def _update_section_stack(stack: list[str], heading: str, level: int) -> list[str]:
    level = max(1, min(level, 8))
    stack = stack[: level - 1]
    stack.append(heading)
    return stack


def _caption_owner_candidates(
    page: dict[str, Any], block: dict[str, Any], is_table: bool,
    objects: list[dict[str, Any]], tables: list[dict[str, Any]],
) -> list[tuple[float, dict[str, Any]]]:
    """Return geometrically plausible owners, never merely any same-page object."""
    source = tables if is_table else objects
    x0, y0, x1, y1 = block["bbox"]
    candidates: list[tuple[float, dict[str, Any]]] = []
    for item in source:
        if item.get("page") != page["page"]:
            continue
        ox0, oy0, ox1, oy1 = item["bbox"]
        overlap = max(0.0, min(x1, ox1) - max(x0, ox0))
        centered = ox0 <= (x0 + x1) / 2 <= ox1 or x0 <= (ox0 + ox1) / 2 <= x1
        if overlap <= 0 and not centered:
            continue
        above_gap = y0 - oy1  # object above caption
        below_gap = oy0 - y1  # object below caption
        if above_gap >= -6:
            distance = max(0.0, above_gap)
        elif below_gap >= -6:
            distance = max(0.0, below_gap)
        else:
            continue  # vertical overlap is not reliable ownership evidence
        if distance <= 300:
            candidates.append((distance, item))
    return sorted(candidates, key=lambda pair: pair[0])


def classify_blocks(
    pages: list[dict[str, Any]], objects: list[dict[str, Any]], tables: list[dict[str, Any]]
) -> None:
    """Conservative role classification; ambiguous cases remain reviewable."""
    size = body_font_size(pages)
    in_references = False
    in_abstract = False
    section_stack: list[str] = []
    previous: dict[str, Any] | None = None

    for page in pages:
        for block in sorted(page["blocks"], key=lambda b: (b["bbox"][1], b["bbox"][0])):
            if block["role"] in {"header_footer", "table_cell"}:
                # Marginal stamps and table cells do not terminate front-matter state.
                continue
            text = compact(block["raw_text"])
            if not text:
                previous = block
                continue
            block["font_size"] = _block_font_size(block)
            block["heading_style"] = _heading_style(block, size)
            y0, y1 = block["bbox"][1], block["bbox"][3]
            first_page = page["page"] == 1
            abstract_match = ABSTRACT_RE.match(text)
            heading_match = HEADING_RE.match(text)
            caption_match = CAPTION_RE.match(text)

            if first_page and re.match(r"arXiv:\s*\d", text, re.I):
                block["role"] = "header_footer"
                block["role_confidence"] = "high"
                block["role_basis"] = "first-page arXiv identifier/date stamp"
            elif REFERENCE_HEADING_RE.match(text):
                block["role"] = "section_heading"
                block["role_confidence"] = "high"
                block["role_basis"] = "references heading"
                in_references = True
                in_abstract = False
                section_stack = _update_section_stack(section_stack, text, 1)
            elif in_references and not POST_REFERENCE_HEADING_RE.match(text):
                block["role"] = "reference"
                block["role_confidence"] = "high"
                block["role_basis"] = "after references heading"
            elif re.match(r"^[*∗†‡§¶]+\s*\S+", text):
                block["role"] = "footnote"
                block["role_confidence"] = "medium"
                block["role_basis"] = "explicit symbolic footnote marker"
                in_abstract = False
            elif abstract_match:
                block["role"] = "abstract"
                block["role_confidence"] = "high"
                block["role_basis"] = "abstract label"
                in_abstract = True
            elif in_abstract and not heading_match and not caption_match:
                block["role"] = "abstract"
                block["role_confidence"] = "medium"
                block["role_basis"] = "continuation after abstract label"
                if KEYWORDS_RE.match(text):
                    in_abstract = False
            elif caption_match and not BODY_REFERENCE_RE.match(text):
                label = caption_match.group(0)
                is_table = bool(re.match(r"^\s*(?:table|表)", label, re.I))
                owners = _caption_owner_candidates(page, block, is_table, objects, tables)
                smaller_type = 0 < block["font_size"] <= size * 0.98
                if owners or smaller_type:
                    block["role"] = "table_caption" if is_table else "figure_caption"
                    block["role_confidence"] = "high" if owners else "medium"
                    block["role_basis"] = "caption label with geometric owner evidence" if owners else "caption label and smaller caption typography"
                else:
                    # Retain uncorroborated candidates in the narrative rather than dropping body text.
                    block["role"] = "body"
                    block["role_confidence"] = "low"
                    block["role_basis"] = "uncorroborated caption-like opening; retained as body pending review"
                    block["caption_candidate"] = "table_caption" if is_table else "figure_caption"
                in_abstract = False
            elif (
                previous and previous.get("role") in {"figure_caption", "table_caption"}
                and 0 <= y0 - previous["bbox"][3] < size * 4
                and abs(block["bbox"][0] - previous["bbox"][0]) < size * 4
                and block["font_size"] <= previous.get("font_size", size) * 1.05
                and block["font_size"] <= size * 0.98
                and not heading_match and not BODY_REFERENCE_RE.match(text)
            ):
                block["role"] = previous["role"]
                block["role_confidence"] = "medium"
                block["role_basis"] = "caption continuation by proximity, alignment and font size"
                block["continues_caption"] = previous["id"]
            elif TABLE_NOTE_RE.match(text):
                block["role"] = "table_note"
                block["role_confidence"] = "medium"
                block["role_basis"] = "table note label; ownership still needs geometric association"
            elif first_page and not heading_match and y0 < page["height"] * 0.36 and block["font_size"] >= size * 1.25:
                block["role"] = "title"
                block["role_confidence"] = "medium"
                block["role_basis"] = "first-page upper region and enlarged font"
                in_abstract = False
            elif (
                first_page and previous and (
                    previous.get("role") in {"title", "authors"}
                    or (previous.get("role") == "affiliation" and len(block["lines"]) <= 2)
                )
                and y0 < page["height"] * 0.48 and len(text) < 300
                and not AFFILIATION_RE.search(text)
                and not CONTACT_RE.search(text)
                and not ABSTRACT_RE.match(text) and not KEYWORDS_RE.match(text)
                and not re.search(r"[.!?。！？]$", text)
            ):
                block["role"] = "authors"
                block["role_confidence"] = "low"
                block["role_basis"] = "between title and abstract/affiliation; author identity is not inferred beyond text position"
            elif (
                first_page and previous and previous.get("role") in {"title", "authors", "affiliation"}
                and (AFFILIATION_RE.search(text) or CONTACT_RE.search(text))
                and y0 < page["height"] * 0.55
            ):
                block["role"] = "affiliation"
                block["role_confidence"] = "medium"
                block["role_basis"] = "first-page affiliation keywords"
            elif (
                (heading_match or APPENDIX_HEADING_RE.match(text))
                and len(text) < 240
                and block["heading_style"]
                and (not heading_match or re.search(r"[A-Za-z\u4e00-\u9fff]", heading_match.group(2)))
            ):
                number = heading_match.group(1) if heading_match else None
                level = number.count(".") + 1 if number else 1
                block["role"] = "section_heading"
                block["role_confidence"] = "high"
                block["role_basis"] = "explicit section numbering" if number else "appendix/supplementary heading"
                if number:
                    block["section_number"] = number
                section_stack = _update_section_stack(section_stack, text, level)
                in_abstract = False
                in_references = False
            elif y0 > page["height"] * 0.78 and block["font_size"] < size * 0.9 and len(text) < 400:
                block["role"] = "footnote"
                block["role_confidence"] = "low"
                block["role_basis"] = "bottom margin and smaller font; marker evidence not established"
            else:
                equation_number = EQUATION_NUMBER_RE.search(text)
                math_density = sum(text.count(c) for c in "=±×÷∑∫√∞αβγδθλμπσφω²³⁻")
                prose_words = re.findall(r"[A-Za-z]{3,}", text)
                display_layout = len(block["lines"]) <= 3 or "merged_display_equation_fragments" in block.get("layout_flags", [])
                numbered_math = bool(equation_number and math_density >= 1 and display_layout)
                unnumbered_math = (
                    math_density >= 2 and len(prose_words) <= 12 and display_layout
                    and bool(re.search(r"[=∑∫√]|\b(?:lim|exp|log)\b", text, re.I))
                )
                if numbered_math or unnumbered_math:
                    block["role"] = "equation"
                    block["role_confidence"] = "medium" if numbered_math else "low"
                    block["role_basis"] = "display math with separated equation number" if numbered_math else "low-prose display mathematical-symbol density"
                    if equation_number:
                        block["equation_number"] = equation_number.group(1)
                else:
                    block["role"] = "body"
                    block["role_confidence"] = "medium"
                    block["role_basis"] = "default narrative role"

            if block["role"] not in {"title", "affiliation", "abstract"}:
                block["section_path"] = list(section_stack)
            if block["role"] not in {"header_footer", "table_cell"}:
                previous = block


def _is_cross_column(block: dict[str, Any], width: float) -> bool:
    x0, _, x1, _ = block["bbox"]
    span = x1 - x0
    return span > width * 0.58 or (x0 < width * 0.15 and x1 > width * 0.85)


def _order_band(blocks: list[dict[str, Any]], width: float) -> list[dict[str, Any]]:
    midpoint = width / 2
    left, right, center = [], [], []
    for block in blocks:
        x0, _, x1, _ = block["bbox"]
        if _is_cross_column(block, width):
            center.append(block)
        elif (x0 + x1) / 2 < midpoint:
            left.append(block)
        else:
            right.append(block)
    if left and right:
        ordered = sorted(left, key=lambda b: (b["bbox"][1], b["bbox"][0]))
        ordered += sorted(right, key=lambda b: (b["bbox"][1], b["bbox"][0]))
        if center:
            ordered += sorted(center, key=lambda b: (b["bbox"][1], b["bbox"][0]))
        for block in ordered:
            block["order_method"] = "two-column band: left then right"
        return ordered
    for block in blocks:
        block["order_method"] = "single-column or mixed band: vertical order"
    return sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0]))


def assign_reading_order(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assign page order from inferred one/two/three-column geometry."""
    order_pages(pages)
    narrative_roles = {"title", "authors", "affiliation", "abstract", "section_heading", "body", "equation"}
    narrative: list[dict[str, Any]] = []
    for page in pages:
        ordered = sorted(
            (b for b in page["blocks"] if b.get("page_order") is not None),
            key=lambda b: b["page_order"],
        )
        for block in ordered:
            if block["role"] in narrative_roles:
                block["reading_index"] = len(narrative)
                narrative.append(block)
    return narrative


def reassign_reference_roles(pages: list[dict[str, Any]]) -> None:
    """Apply reference-section state in column-aware order after page ordering."""
    in_references = False
    for page in pages:
        ordered = sorted(
            page["blocks"],
            key=lambda b: (b.get("page_order", 10**6), b.get("raw_ordinal", 0)),
        )
        for block in ordered:
            if block["role"] in {"header_footer", "table_cell", "figure_text"}:
                continue
            text = compact(block["raw_text"])
            if REFERENCE_HEADING_RE.match(text):
                block["role"] = "section_heading"
                block["role_confidence"] = "high"
                block["role_basis"] = "references heading in reading order"
                in_references = True
                continue
            if in_references and POST_REFERENCE_HEADING_RE.match(text):
                block["role"] = "section_heading"
                block["role_confidence"] = "high"
                block["role_basis"] = "post-reference appendix/supplementary heading in reading order"
                in_references = False
                continue
            if in_references:
                block["role"] = "reference"
                block["role_confidence"] = "high"
                block["role_basis"] = "inside references section in column-aware reading order"
            elif block["role"] == "reference":
                heading = HEADING_RE.match(text)
                if heading and block.get("heading_style", True):
                    block["role"] = "section_heading"
                    block["section_number"] = heading.group(1)
                    block["role_confidence"] = "high"
                    block["role_basis"] = "numbered heading restored outside references in reading order"
                else:
                    block["role"] = "body"
                    block["role_confidence"] = "medium"
                    block["role_basis"] = "outside references section after reading-order reconciliation"


def reconcile_abstract_roles(pages: list[dict[str, Any]]) -> None:
    """Continue abstracts only within the same reading-order layout context."""
    active = False
    context: tuple[Any, ...] | None = None
    for page in pages:
        ordered = sorted(
            (b for b in page["blocks"] if b.get("page_order") is not None),
            key=lambda b: b["page_order"],
        )
        for block in ordered:
            text = compact(block["raw_text"])
            if not text:
                continue
            if ABSTRACT_RE.match(text):
                block["role"] = "abstract"
                block["role_confidence"] = "high"
                block["role_basis"] = "abstract label in reading order"
                active = True
                spanning = block.get("order_basis") == "content-width spanning band separator"
                context = ("spanning", page["page"]) if spanning else (
                    "column", page["page"], block.get("layout_region_id"), block.get("column_index")
                )
                continue
            if not active:
                if block["role"] == "abstract":
                    block["role"] = "body"
                    block["role_confidence"] = "medium"
                    block["role_basis"] = "not inside an active abstract in reading order"
                continue
            is_heading = bool(HEADING_RE.match(text) or REFERENCE_HEADING_RE.match(text) or POST_REFERENCE_HEADING_RE.match(text))
            if block["role"] in {"section_heading", "figure_caption", "table_caption", "table_note", "reference", "footnote", "authors", "affiliation"} or is_heading:
                active = False
                context = None
                continue
            spanning = block.get("order_basis") == "content-width spanning band separator"
            current_context = ("spanning", page["page"]) if spanning else (
                "column", page["page"], block.get("layout_region_id"), block.get("column_index")
            )
            if context and context[0] == "column" and context[2] is None:
                # An isolated abstract label forms its own one-block band; adopt
                # the following block's concrete layout context.
                context = current_context
            if current_context != context:
                active = False
                context = None
                if block["role"] == "abstract":
                    block["role"] = "body"
                    block["role_confidence"] = "medium"
                    block["role_basis"] = "outside abstract layout context after reading-order reconciliation"
                continue
            block["role"] = "abstract"
            block["role_confidence"] = "medium"
            block["role_basis"] = "abstract continuation in the same reading-order layout context"
            if KEYWORDS_RE.match(text):
                active = False
                context = None


def rebuild_narrative(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    narrative_roles = {"title", "authors", "affiliation", "abstract", "section_heading", "body", "equation"}
    narrative: list[dict[str, Any]] = []
    for page in pages:
        for block in page["blocks"]:
            block["reading_index"] = None
    for page in pages:
        ordered = sorted(
            (b for b in page["blocks"] if b.get("page_order") is not None),
            key=lambda b: b["page_order"],
        )
        for block in ordered:
            if block["role"] in narrative_roles:
                block["reading_index"] = len(narrative)
                narrative.append(block)
    return narrative


def assign_section_paths(pages: list[dict[str, Any]]) -> None:
    """Assign hierarchy in column-aware reading order, not raw geometric order."""
    stack: list[str] = []
    for page in pages:
        ordered = sorted(
            page["blocks"],
            key=lambda b: (b.get("page_order", 10**6), b.get("raw_ordinal", 0)),
        )
        for block in ordered:
            if block["role"] == "section_heading":
                number = block.get("section_number")
                level = number.count(".") + 1 if number else 1
                stack = _update_section_stack(stack, compact(block["raw_text"]), level)
            if block["role"] in {"title", "authors", "affiliation", "abstract", "header_footer"}:
                block["section_path"] = []
            else:
                block["section_path"] = list(stack)


def mark_cross_page_continuations(narrative: list[dict[str, Any]]) -> None:
    for previous, current in zip(narrative, narrative[1:]):
        if current["page"] != previous["page"] + 1 or previous["role"] != "body" or current["role"] != "body":
            continue
        left = compact(previous["raw_text"])
        right = compact(current["raw_text"])
        if not left or not right or TERMINAL_RE.search(left):
            continue
        if right[0].islower() or right[0] in ",;:)].，；：" or re.match(r"^(?:and|or|but|which|that|with|from|to)\b", right, re.I):
            previous["continues_to"] = current["id"]
            current["continues_from"] = previous["id"]
            current["continuation_basis"] = "previous page has no terminal punctuation and next page begins as a continuation"


def normalized_narrative_text(block: dict[str, Any]) -> str:
    """Conservative display normalization; raw_text remains the evidence source."""
    lines = [line["text"] for line in block["lines"]]
    out = ""
    for line in lines:
        stripped = line.strip()
        if out.endswith("\u00ad"):
            # A soft hyphen is an explicit discretionary line-break marker.
            out = out[:-1] + stripped
        elif out.endswith("-") and not out.endswith(" -"):
            # Preserve lexical hyphens; never convert "well-known" to "wellknown".
            out += stripped
        else:
            out += (" " if out else "") + stripped
    return compact(out)


def superscript_evidence(previous: dict[str, Any], current: dict[str, Any]) -> tuple[bool, str]:
    flagged = bool(current["flags"] & 1)
    smaller = current["font_size"] > 0 and current["font_size"] <= previous["font_size"] * 0.88
    raised = current["bbox"][1] < previous["bbox"][1] - previous["font_size"] * 0.08
    if flagged and smaller and raised:
        return True, "PDF superscript flag, smaller font and raised baseline"
    if flagged:
        return True, "PDF superscript flag"
    if smaller and raised:
        return True, "smaller font and raised baseline"
    return False, "no superscript flag or raised smaller-font geometry"


def decimal_value(mantissa: str | None, exponent: str) -> str | None:
    try:
        exp = int(exponent)
        if abs(exp) > 1000:
            return None
        with localcontext() as ctx:
            ctx.prec = 100
            value = Decimal(mantissa or "1") * (Decimal(10) ** exp)
            return format(value, "f")
    except (InvalidOperation, ValueError, OverflowError):
        return None


def extract_numbers(pages: list[dict[str, Any]], output_dir: Path, review_queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recover scientific notation across spans without losing a split mantissa."""
    records: list[dict[str, Any]] = []
    for page in pages:
        for block in page["blocks"]:
            for line in block["lines"]:
                spans = line["spans"]
                records_before_line = len(records)
                for span_index, span in enumerate(spans):
                    text = span["text"]
                    for match in UNICODE_SCI_RE.finditer(text):
                        mantissa = match.group("mantissa")
                        if mantissa is None and "x" in match.group(0) and "×" not in match.group(0):
                            review_queue.append({
                                "issue": "ambiguous_variable_x_scientific_notation",
                                "page": page["page"], "block_id": block["id"],
                                "line_id": line["id"], "bbox": span["bbox"],
                                "candidate": match.group(0), "status": "needs_visual_review",
                                "reason": "x10 with no numeric mantissa may contain a variable, not an implicit coefficient 1",
                            })
                            continue
                        mantissa = mantissa or "1"
                        exponent = match.group("exp").translate(SUPERSCRIPT_TRANS)
                        records.append({
                            "raw_text": match.group(0),
                            "normalized_text": f"{mantissa}e{int(exponent)}",
                            "mantissa": mantissa, "exponent": exponent,
                            "exact_value": decimal_value(mantissa, exponent),
                            "page": page["page"], "block_id": block["id"],
                            "line_id": line["id"], "bbox": span["bbox"],
                            "confidence": "high",
                            "basis": "Unicode superscript characters preserved by the text layer",
                        })
                    if span_index == 0:
                        continue
                    previous = spans[span_index - 1]
                    exponent_match = re.fullmatch(
                        r"\s*([+\-−–⁺⁻]?(?:\d+|[" + SUPERSCRIPT_CHARS + r"]+))\s*", text
                    )
                    # Font changes may split "1.25", " × 10" and "-6" into three spans.
                    prefix_text = "".join(s["text"] for s in spans[:span_index])
                    base_match = re.search(
                        r"(?P<prefix>(?P<mantissa>[+-]?(?:\d+(?:\.\d*)?|\.\d+))?\s*[×x]\s*10)\s*$",
                        prefix_text,
                    )
                    if not exponent_match or not base_match:
                        continue
                    is_super, basis = superscript_evidence(previous, span)
                    unicode_exponent = any(c in SUPERSCRIPT_CHARS for c in exponent_match.group(1))
                    if not is_super and not unicode_exponent:
                        continue
                    if unicode_exponent:
                        basis = "Unicode superscript characters in a separate span"
                    exponent = exponent_match.group(1).translate(SUPERSCRIPT_TRANS)
                    mantissa = base_match.group("mantissa")
                    if mantissa is None and "x" in base_match.group("prefix") and "×" not in base_match.group("prefix"):
                        review_queue.append({
                            "issue": "ambiguous_variable_x_scientific_notation",
                            "page": page["page"], "block_id": block["id"],
                            "line_id": line["id"], "bbox": bbox_union([previous["bbox"], span["bbox"]]),
                            "candidate": base_match.group("prefix") + text,
                            "status": "needs_visual_review",
                            "reason": "x10 with no numeric mantissa may contain a variable, not an implicit coefficient 1",
                        })
                        continue
                    mantissa = mantissa or "1"
                    token_spans = [span]
                    remaining = len(base_match.group("prefix"))
                    for prior in reversed(spans[:span_index]):
                        token_spans.insert(0, prior)
                        remaining -= len(prior["text"])
                        if remaining <= 0:
                            break
                    records.append({
                        "raw_text": base_match.group("prefix") + text,
                        "normalized_text": f"{mantissa}e{int(exponent)}",
                        "mantissa": mantissa, "exponent": exponent,
                        "exact_value": decimal_value(mantissa, exponent),
                        "page": page["page"], "block_id": block["id"],
                        "line_id": line["id"], "bbox": bbox_union([s["bbox"] for s in token_spans]),
                        "confidence": "high" if unicode_exponent or span["flags"] & 1 else "medium", "basis": basis,
                    })
                # Scan the whole line because fallback extractors may make every word
                # a separate span.  Do not review a token already recovered with
                # independent superscript evidence.
                recovered = {re.sub(r"\s+", "", r["raw_text"]) for r in records[records_before_line:]}
                for flat_index, flat in enumerate(FLATTENED_SCI_RE.finditer(line["text"])):
                    if re.sub(r"\s+", "", flat.group(0)) in recovered:
                        continue
                    item = {
                        "issue": "possible_flattened_scientific_exponent",
                        "page": page["page"], "block_id": block["id"],
                        "line_id": line["id"], "bbox": line["bbox"],
                        "candidate": flat.group(0), "status": "needs_visual_review",
                        "reason": "the exponent is not marked by Unicode, a superscript flag or raised smaller-font geometry",
                    }
                    review_queue.append(item)
                    crop = render_crop(
                        page, line["bbox"], output_dir / "review" / f"{line['id']}.flat{flat_index}.png"
                    )
                    if crop:
                        item["crop"] = crop
    return records


def render_crop(page: dict[str, Any], bbox: list[float], path: Path) -> str | None:
    """Render a real review crop using the still-open PyMuPDF page handle."""
    handle = page.get("handle")
    if handle is None:
        return None
    try:
        rect = fitz.Rect(bbox)
        rect.x0 = max(0, rect.x0 - 12)
        rect.y0 = max(0, rect.y0 - 8)
        rect.x1 = min(page["width"], rect.x1 + 12)
        rect.y1 = min(page["height"], rect.y1 + 8)
        pix = handle.get_pixmap(matrix=fitz.Matrix(3, 3), clip=rect, alpha=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        pix.save(path)
        return str(path)
    except Exception:
        return None


def ocr_empty_pages(
    doc: Any, pages: list[dict[str, Any]], images: list[dict[str, Any]], output_dir: Path
) -> None:
    """OCR only image-only pages; never overwrite an existing PDF text layer."""
    for page in pages:
        page_images = [i for i in images if i["page"] == page["page"]]
        if page["blocks"]:
            text_chars = sum(len(compact(b["raw_text"])) for b in page["blocks"])
            page_area = max(1.0, page["width"] * page["height"])
            large_image = any(
                max(0.0, i["bbox"][2] - i["bbox"][0]) * max(0.0, i["bbox"][3] - i["bbox"][1]) > page_area * 0.5
                for i in page_images
            )
            if large_image:
                page["ocr_status"] = (
                    "mixed_sparse_text_over_large_image_requires_review" if text_chars < 500
                    else "large_image_text_layer_coverage_not_verified"
                )
            continue
        if not page_images:
            page["ocr_status"] = (
                "content_coverage_unknown_no_image_inventory" if doc is None else "blank_or_no_text"
            )
            continue
        if not shutil.which("tesseract"): 
            page["ocr_status"] = "unavailable"
            continue
        try:
            handle = page["handle"]
            dpi = 200
            pix = handle.get_pixmap(dpi=dpi, alpha=False)
            image_path = output_dir / "ocr" / f"page_{page['page']:03d}.png"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            pix.save(image_path)
            command = ["tesseract", str(image_path), "stdout", "--psm", "3"]
            if os.environ.get("SCIPDF_OCR_LANG"):
                command += ["-l", os.environ["SCIPDF_OCR_LANG"]]
            command += ["tsv"]
            proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
            if proc.returncode != 0:
                page["ocr_status"] = "failed: " + proc.stderr.decode("utf-8", "replace")[:300]
                continue
            rows = list(csv.DictReader(proc.stdout.decode("utf-8", "replace").splitlines(), delimiter="\t"))
            grouped: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
            def tsv_int(row: dict[str, Any], key: str) -> int:
                try:
                    return int(row.get(key, "0"))
                except (TypeError, ValueError):
                    return 0
            for row in rows:
                text = (row.get("text") or "").strip()
                if not text:
                    continue
                try:
                    confidence = float(row.get("conf", "-1"))
                except ValueError:
                    confidence = -1
                if confidence < 0:
                    continue
                key = (tsv_int(row, "block_num"), tsv_int(row, "par_num"), tsv_int(row, "line_num"))
                grouped.setdefault(key, []).append(row)
            by_paragraph: dict[tuple[int, int], list[tuple[tuple[int, int, int], list[dict[str, Any]]]]] = {}
            for key, words in grouped.items():
                by_paragraph.setdefault((key[0], key[1]), []).append((key, words))
            scale = 72.0 / dpi
            new_blocks: list[dict[str, Any]] = []
            for block_ordinal, (paragraph, line_groups) in enumerate(sorted(by_paragraph.items())):
                block_id = f"p{page['page']:03d}.o{block_ordinal:03d}"
                lines = []
                confidences = []
                for line_ordinal, (_, words) in enumerate(sorted(line_groups)):
                    spans = []
                    for word_ordinal, word in enumerate(sorted(words, key=lambda w: int(w["left"]))):
                        x0 = int(word["left"]) * scale; y0 = int(word["top"]) * scale
                        x1 = x0 + int(word["width"]) * scale; y1 = y0 + int(word["height"]) * scale
                        confidences.append(float(word["conf"]))
                        spans.append({
                            "id": f"{block_id}.l{line_ordinal:02d}.s{word_ordinal:02d}",
                            "text": word["text"], "bbox": [x0, y0, x1, y1],
                            "font_size": y1 - y0, "font": "tesseract", "flags": 0,
                            "char_count": len(word["text"]),
                        })
                    lines.append({
                        "id": f"{block_id}.l{line_ordinal:02d}",
                        "text": " ".join(s["text"] for s in spans),
                        "bbox": bbox_union([s["bbox"] for s in spans]), "spans": spans,
                    })
                new_blocks.append({
                    "id": block_id, "page": page["page"], "raw_ordinal": block_ordinal,
                    "bbox": bbox_union([line["bbox"] for line in lines]), "lines": lines,
                    "raw_text": "\n".join(line["text"] for line in lines),
                    "role": "unclassified", "role_confidence": "low",
                    "reading_index": None, "section_path": [],
                    "extraction_method": "ocr_tesseract",
                    "ocr_mean_confidence": sum(confidences) / len(confidences) if confidences else 0,
                })
            page["blocks"] = new_blocks
            page["ocr_status"] = "success" if new_blocks else "empty"
        except Exception as exc:
            page["ocr_status"] = f"failed: {type(exc).__name__}: {exc}"


def associate_captions(pages: list[dict[str, Any]], images: list[dict[str, Any]], tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captions: list[dict[str, Any]] = []
    for page in pages:
        for block in page["blocks"]:
            if block["role"] not in {"figure_caption", "table_caption"}:
                continue
            caption_id = block["id"].replace(".b", ".cap")
            is_table = block["role"] == "table_caption"
            candidates = _caption_owner_candidates(page, block, is_table, images, tables)
            ambiguous = len(candidates) > 1 and candidates[1][0] - candidates[0][0] < 30
            selected = None if ambiguous or not candidates else candidates[0][1]
            owner = selected if selected is not None and not is_table else None
            owner_table = selected if selected is not None and is_table else None
            captions.append({
                "id": caption_id, "role": block["role"], "page": page["page"],
                "bbox": block["bbox"], "raw_text": block["raw_text"],
                "owner_image_id": owner["id"] if owner else None,
                "owner_table_id": owner_table["id"] if owner_table else None,
                "owner_status": (
                    "ambiguous" if ambiguous else
                    "geometrically_associated_image" if owner else
                    "geometrically_associated_table" if owner_table else "not_resolved"
                ),
                "candidate_owner_ids": [item["id"] for _, item in candidates],
                "basis": block.get("role_basis"),
            })
    return captions


def mark_figure_text(pages: list[dict[str, Any]], captions: list[dict[str, Any]]) -> None:
    """Separate small labels inside a geometrically supported figure region."""
    size = body_font_size(pages)
    for caption in captions:
        if caption.get("role") != "figure_caption" or not caption.get("candidate_owner_ids"):
            continue
        page = pages[caption["page"] - 1]
        cx0, cy0, cx1, cy1 = caption["bbox"]
        for block in page["blocks"]:
            if block["role"] not in {"body", "abstract", "unclassified"}:
                continue
            x0, y0, x1, y1 = block["bbox"]
            center_x = (x0 + x1) / 2
            text = compact(block["raw_text"])
            small_type = 0 < block.get("font_size", 0) <= size * 0.9
            short_label = len(text) <= 80
            if (
                cx0 - 12 <= center_x <= cx1 + 12
                and cy0 - 220 <= y1 <= cy0 + 2
                and small_type and short_label
            ):
                block["role"] = "figure_text"
                block["role_confidence"] = "medium"
                block["role_basis"] = "small label above a figure caption with geometric figure candidates"
                block["figure_caption_id"] = caption["id"]


def delimiter_issues(text: str) -> list[dict[str, Any]]:
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[tuple[str, int]] = []
    issues: list[dict[str, Any]] = []
    for index, char in enumerate(text):
        if char in "([{":
            stack.append((char, index))
        elif char in pairs:
            if not stack or stack[-1][0] != pairs[char]:
                issues.append({"type": "unexpected_or_crossed_closing", "char": char, "offset": index})
            else:
                stack.pop()
    issues.extend({"type": "unclosed_opening", "char": char, "offset": index} for char, index in stack)
    return issues


def extract_formulas(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return token/script structure without inventing LaTeX."""
    formulas = []
    for page in pages:
        for block in page["blocks"]:
            if block["role"] != "equation":
                continue
            tokens: list[dict[str, Any]] = []
            scripts: list[dict[str, Any]] = []
            unicode_scripts: list[dict[str, Any]] = []
            for line in block["lines"]:
                for span_index, span in enumerate(line["spans"]):
                    tokens.append({
                        "span_id": span["id"], "raw_text": span["text"], "bbox": span["bbox"],
                        "font_size": span["font_size"], "baseline": span.get("baseline"),
                        "flags": span["flags"],
                    })
                    present = sorted(set(span["text"]) & set(SUPERSCRIPT_CHARS))
                    if present:
                        unicode_scripts.append({"span_id": span["id"], "characters": present})
                    if span_index == 0:
                        continue
                    base = None
                    for candidate in reversed(line["spans"][:span_index]):
                        gap = span["bbox"][0] - candidate["bbox"][2]
                        if candidate["font_size"] >= span["font_size"] / 0.88 and -2 <= gap <= span["font_size"] * 3:
                            base = candidate
                            break
                    if base is None:
                        continue
                    smaller = span["font_size"] <= base["font_size"] * 0.88
                    raised = span["bbox"][1] < base["bbox"][1] - base["font_size"] * 0.08
                    lowered = span["bbox"][1] > base["bbox"][1] + base["font_size"] * 0.08
                    flagged = bool(span["flags"] & 1)
                    if not (flagged or (smaller and (raised or lowered))):
                        continue
                    kind = "subscript" if lowered and not raised else "superscript"
                    evidence = "PDF superscript flag" if flagged else "smaller font and raised/lowered baseline"
                    scripts.append({
                        "base_span_id": base["id"], "script_span_id": span["id"],
                        "kind": kind, "evidence": evidence,
                        "requires_review": flagged and not (smaller and raised),
                    })
            issues = delimiter_issues(block["raw_text"])
            formulas.append({
                "id": block["id"].replace(".b", ".eq"), "page": page["page"],
                "bbox": block["bbox"], "raw_text": block["raw_text"],
                "normalized_text": None, "latex": None,
                "equation_number": block.get("equation_number"),
                "tokens": tokens, "scripts": scripts, "unicode_scripts": unicode_scripts,
                "delimiter_issues": issues,
                "structure_status": "ambiguous" if issues else "partial" if scripts or unicode_scripts else "tokenized_only",
                "status": "raw_text_preserved",
                "note": "Token and script evidence only; fractions, matrices and LaTeX are not inferred.",
            })
    return formulas


def detect_glyph_issues(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for page in pages:
        for block in page["blocks"]:
            bad: list[str] = []
            for char in block["raw_text"]:
                code = ord(char)
                if char == "\ufffd" or 0xE000 <= code <= 0xF8FF or (code < 32 and char not in "\t\n\r"):
                    bad.append(char)
            if bad:
                issues.append({
                    "issue": "garbled_or_nonstandard_glyph", "page": page["page"],
                    "block_id": block["id"], "bbox": block["bbox"],
                    "codepoints": [f"U+{ord(c):04X}" for c in sorted(set(bad))],
                    "status": "needs_visual_review",
                    "reason": "replacement, private-use or control code point preserved in raw text",
                })
    return issues


def _legacy_extract_tables(doc: Any, pages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Legacy fallback retained for reference; structured extraction lives in tables.py."""
    tables: list[dict[str, Any]] = []
    errors: list[str] = []
    if doc is None:
        return tables, ["PDF handle unavailable"]
    for page in pages:
        handle = page.get("handle")
        if handle is None or not hasattr(handle, "find_tables"):
            continue
        try:
            found = handle.find_tables()
            for ordinal, table in enumerate(found.tables):
                matrix = table.extract()
                table_id = f"p{page['page']:03d}.tab{ordinal:02d}"
                cells = []
                for row_index, row in enumerate(matrix):
                    for col_index, value in enumerate(row):
                        cells.append({
                            "row_index": row_index, "col_index": col_index,
                            "index_base": 0, "raw_text": value,
                            "span_status": "not_inferred",
                        })
                tables.append({
                    "id": table_id, "page": page["page"], "bbox": list(table.bbox),
                    "row_count": len(matrix),
                    "col_count": max((len(r) for r in matrix), default=0),
                    "cells": cells,
                    "merged_cell_policy": "not automatically inferred; unresolved spans require visual review",
                })
        except Exception as exc:
            errors.append(f"page {page['page']}: {type(exc).__name__}: {exc}")
    return tables, errors


def mark_table_cells(pages: list[dict[str, Any]], tables: list[dict[str, Any]]) -> None:
    """Exclude text inside detected table rectangles from the narrative stream."""
    for table in tables:
        x0, y0, x1, y1 = table["bbox"]
        page = pages[table["page"] - 1]
        for block in page["blocks"]:
            bx0, by0, bx1, by1 = block["bbox"]
            cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                block["role"] = "table_cell"
                block["role_confidence"] = "high"
                block["role_basis"] = f"block center lies inside {table['id']}"
                block["table_id"] = table["id"]


def extract_vector_regions(pages: list[dict[str, Any]], tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retain sizable vector-graphics regions as possible figure content."""
    regions: list[dict[str, Any]] = []
    for page in pages:
        handle = page.get("handle")
        if handle is None or not hasattr(handle, "get_drawings"):
            continue
        try:
            for drawing in handle.get_drawings():
                rect = drawing.get("rect")
                if rect is None or rect.width < 20 or rect.height < 20:
                    continue
                bbox = [float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)]
                cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
                in_table = any(
                    t["page"] == page["page"]
                    and t["bbox"][0] <= cx <= t["bbox"][2]
                    and t["bbox"][1] <= cy <= t["bbox"][3]
                    for t in tables
                )
                if in_table:
                    continue
                regions.append({
                    "id": f"p{page['page']:03d}.vec{len(regions) + 1:03d}",
                    "page": page["page"], "bbox": bbox, "kind": "vector_drawing",
                })
        except Exception:
            continue
    return regions


def document_summary(pages: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for page in pages:
        for block in page["blocks"]:
            grouped.setdefault(block["role"], []).append(block)
    def raw(role: str) -> str | None:
        return "\n".join(b["raw_text"] for b in grouped.get(role, [])) or None
    headings = [
        {"text": compact(b["raw_text"]), "page": b["page"], "block_id": b["id"],
         "section_number": b.get("section_number"), "section_path": b.get("section_path", [])}
        for b in grouped.get("section_heading", [])
    ]
    return {
        "title": raw("title"), "authors": raw("authors"), "affiliations": raw("affiliation"),
        "abstract": raw("abstract"), "section_headings": headings,
        "role_counts": {k: len(v) for k, v in sorted(grouped.items())},
        "metadata_confidence": "heuristic; title/authors/affiliations require inspection when layout is nonstandard",
    }


def serialize_block(block: dict[str, Any]) -> dict[str, Any]:
    result = dict(block)
    result["normalized_text"] = normalized_narrative_text(block)
    result["evidence"] = {
        "pdf_page": block["page"],
        "block_id": block["id"], "bbox": block["bbox"],
        "quote": block["raw_text"],
        "extraction_method": block.get("extraction_method", "pdf_text_layer_rawdict"),
        "printed_page": block.get("printed_page"),
        "role_basis": block.get("role_basis"),
    }
    return result


def parse_pdf(pdf_path: Path, output_dir: Path) -> dict[str, Any]:
    started = time.monotonic()
    output_dir.mkdir(parents=True, exist_ok=True)
    doc = None
    try:
        doc, pages, images = extract_raw_pages(pdf_path)
        for page in pages:
            page["handle"] = doc[page["page"] - 1] if doc is not None else None
        ocr_empty_pages(doc, pages, images, output_dir)
        mark_running_headers(pages)
        tables, table_errors = extract_tables_structured(doc, pages)
        vector_regions = extract_vector_regions(pages, tables)
        split_structural_blocks(pages)
        mark_table_cells(pages, tables)
        merge_split_heading_blocks(pages)
        merge_display_equation_blocks(pages)
        split_mixed_column_blocks(pages)
        classify_blocks(pages, images + vector_regions, tables)
        captions = associate_captions(pages, images + vector_regions, tables)
        mark_figure_text(pages, captions)
        assign_reading_order(pages)
        reassign_reference_roles(pages)
        reconcile_abstract_roles(pages)
        narrative = rebuild_narrative(pages)
        assign_section_paths(pages)
        mark_cross_page_continuations(narrative)
        review_queue: list[dict[str, Any]] = []
        for page in pages:
            review_queue.extend(page.get("layout_issues", []))
        numbers = extract_numbers(pages, output_dir, review_queue)
        merged_tables, merge_reviews = merge_cross_page_tables(tables, pages, captions)
        review_queue.extend(merge_reviews)
        for table in tables:
            if table.get("review_flags"):
                review_queue.append({
                    "issue": "table_structure_requires_review", "page": table["page"],
                    "block_id": table["id"], "bbox": table["bbox"],
                    "status": "needs_visual_review", "reason": ", ".join(table["review_flags"]),
                })
        formulas = extract_formulas(pages)
        for issue in detect_glyph_issues(pages):
            crop = render_crop(
                pages[issue["page"] - 1], issue["bbox"],
                output_dir / "review" / f"{issue['block_id']}.glyph.png",
            )
            if crop:
                issue["crop"] = crop
            review_queue.append(issue)
        for formula in formulas:
            if formula["delimiter_issues"] or any(s["requires_review"] for s in formula["scripts"]):
                review_queue.append({
                    "issue": "formula_structure_requires_review", "page": formula["page"],
                    "block_id": formula["id"], "bbox": formula["bbox"],
                    "status": "needs_visual_review",
                    "reason": "delimiter mismatch or flag-only script evidence",
                })
        summary = document_summary(pages)
        serialized = [serialize_block(b) for p in pages for b in p["blocks"]]
        serialized.sort(key=lambda b: (b["page"], b.get("page_order", 10**6), b["raw_ordinal"]))
        evidence = [b["evidence"] | {"role": b["role"], "normalized_text": b["normalized_text"]} for b in serialized]
        narrative_text = "\n\n".join(b["raw_text"] for b in narrative)
        normalized_text = "\n\n".join(normalized_narrative_text(b) for b in narrative)
        for caption in captions:
            if caption["owner_status"] in {"not_resolved", "ambiguous"}:
                review_queue.append({
                    "issue": "caption_owner_not_uniquely_resolved", "page": caption["page"],
                    "block_id": caption["id"], "bbox": caption["bbox"],
                    "candidate_owner_ids": caption.get("candidate_owner_ids", []),
                    "status": "needs_visual_review",
                    "reason": f"caption ownership is {caption['owner_status']} after direction, alignment and gap checks",
                })
        for page in pages:
            ocr_status = str(page.get("ocr_status", ""))
            if (
                ocr_status in {
                    "unavailable", "empty", "mixed_sparse_text_over_large_image_requires_review",
                    "large_image_text_layer_coverage_not_verified", "content_coverage_unknown_no_image_inventory",
                }
                or ocr_status.startswith("failed")
            ):
                review_queue.append({
                    "issue": "scanned_page_content_or_ocr_incomplete", "page": page["page"],
                    "block_id": None, "bbox": [0, 0, page["width"], page["height"]],
                    "status": "needs_manual_ocr_review", "reason": page.get("ocr_status"),
                })
            for block in page["blocks"]:
                low_role = block.get("role") in {"authors", "footnote", "equation"} and block.get("role_confidence") == "low"
                caption_candidate = bool(block.get("caption_candidate"))
                low_ocr = block.get("extraction_method") == "ocr_tesseract" and block.get("ocr_mean_confidence", 0) < 80
                if low_role or caption_candidate or low_ocr:
                    issue = (
                        "uncorroborated_caption_candidate" if caption_candidate else
                        "low_confidence_ocr" if low_ocr else "low_confidence_content_role"
                    )
                    item = {
                        "issue": issue, "page": page["page"],
                        "block_id": block["id"], "bbox": block["bbox"],
                        "candidate": block.get("caption_candidate") or block["role"],
                        "status": "needs_visual_review", "reason": block.get("role_basis"),
                    }
                    if low_ocr:
                        item["ocr_mean_confidence"] = block.get("ocr_mean_confidence")
                    crop = render_crop(page, block["bbox"], output_dir / "review" / f"{block['id']}.{issue}.png")
                    if crop:
                        item["crop"] = crop
                    review_queue.append(item)
        for item in review_queue:
            item.setdefault("status", "needs_visual_review")
        write_jsonl(output_dir / "document.jsonl", serialized)
        write_jsonl(output_dir / "evidence.jsonl", evidence)
        write_jsonl(output_dir / "captions.jsonl", captions)
        write_jsonl(output_dir / "formulas.jsonl", formulas)
        write_jsonl(output_dir / "numbers.jsonl", numbers)
        write_jsonl(output_dir / "review_queue.jsonl", review_queue)
        write_json(output_dir / "tables.json", {
            "tables": tables, "merged_tables": merged_tables, "errors": table_errors,
        })
        write_json(output_dir / "figures.json", {"images": images, "vector_regions": vector_regions})
        write_json(output_dir / "structure.json", summary)
        write_text_atomic(output_dir / "reading_order.txt", narrative_text + "\n")
        write_text_atomic(output_dir / "normalized_reading_order.txt", normalized_text + "\n")
        return {
            "input_file": str(pdf_path), "status": "partial" if review_queue or table_errors else "success",
            "page_count": len(pages), "block_count": len(serialized),
            "narrative_block_count": len(narrative), "review_count": len(review_queue),
            "table_count": len(tables), "merged_table_count": len(merged_tables),
            "formula_count": len(formulas),
            "number_count": len(numbers), "table_errors": table_errors,
            "output_dir": str(output_dir),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "closed_at": utc_now(),
        }
    except PermissionError as exc:
        return empty_pdf_result(pdf_path, "failed", str(exc))
    except Exception as exc:
        return empty_pdf_result(pdf_path, "failed", f"{type(exc).__name__}: {exc}")
    finally:
        if doc is not None:
            doc.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = parse_pdf(args.pdf, args.output)
    write_json(args.output / "document_run.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] != "failed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
