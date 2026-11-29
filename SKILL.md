---
name: scipdf-evidence
description: Parse scientific PDFs into evidence-anchored structured results with content-role separation, multi-column reading order, table cells, caption ownership, exact scientific notation, optional OCR, and explicit uncertainty. Use for scientific PDF parsing, reading, extraction, translation, question answering, or verification tasks where claims must point back to PDF pages and blocks.
---

# SciPDF-Evidence

## Purpose

Convert the actual input PDF into reusable structured evidence, then complete the case-specific task from that evidence. The parser is an aid, not a source of scientific facts. Never infer text that was not observed, silently repair glyphs, or treat an unreadable value as a confirmed result.

## Runtime contract

At evaluation time the Skill is installed at `/skills/weekly-skill`. Read the real files under `/input`; do not assume a title, topic, PDF name, or output schema from the challenge label. Work under `/app/work` and write all deliverables under `/app/output`.

Inspect `environment/resources.yaml` when present. Use the declared preinstalled PDF text tool and OCR availability; do not install packages from the network during a scored run. The implementation prefers PyMuPDF, falls back to `pdftotext -bbox-layout`, and invokes Tesseract only for image-only pages with no text layer.

## 1. Initialize and extract immediately

Run once, before long reasoning:

```bash
python3 /skills/weekly-skill/scripts/run_case.py \
  --input /input --work /app/work --output /app/output
```

This writes an honest partial `/app/output/result.json` before PDF processing and updates it after every document. Do not delete or overwrite a partial result with an empty file. If the command reports failure, preserve the error and any partial artifacts, then explain the missing dependency or input rather than fabricating output.

Read `/app/output/run_report.json` and each document's `structure.json`, `reading_order.txt`, `review_queue.jsonl`, and `document_run.json`. Use `document.jsonl` when exact lines, spans, roles, coordinates, or cross-page links are needed.

## 2. Use the correct evidence stream

- Use `reading_order.txt` for narrative context. It excludes running headers, figure/table captions, figure-internal labels, table notes, table cells, footnotes, and reference entries. All excluded blocks remain in `document.jsonl`.
- Use `document.jsonl` for every block. `raw_text` is immutable evidence; `normalized_text` is only a conservative display form. Do not cite a normalization as if it were the original glyph sequence.
- Use `captions.jsonl` for figure/table captions and their resolved or unresolved owners. Use `figures.json` for image/vector evidence. A caption is not body text and does not establish the scientific content of an image.
- Use `tables.json` for row/column cells. `resolved_by_pymupdf_refine` spans include origin cells and covered-slot references; `unresolved_refinement_failure` preserves the raw detector matrix without guessing spans. `merged_tables` is a separate logical continuation view and never replaces the original page parts. A `null` cell is not a zero or an empty experimental measurement.
- Use `formulas.jsonl` for equation blocks, numbers, raw tokens, baseline/script evidence and delimiter issues. Raw-text/token preservation is not LaTeX reconstruction; `latex` remains `null`. Inspect the rendered source before interpreting ambiguous Greek letters, minus signs, superscripts, or subscripts.
- Use `numbers.jsonl` for scientific notation. Keep `raw_text`, `normalized_text`, `mantissa`, `exponent`, and `exact_value` together. Never round away significant digits or convert a negative exponent to a positive one.
- Use `evidence.jsonl` for citations. A usable citation contains physical `pdf_page`, optional printed-page label, `block_id`, `bbox`, and an exact `quote`.

For question answering, extraction, translation, or knowledge structuring, answer only the requested fields and attach evidence to every material claim. Keep distinct the states `not_reported`, `unreadable`, `material_conflict`, `tool_unavailable`, and `uncertain_interpretation`. Report conflicts with both source locations; do not choose the more plausible statement merely for fluency.

## 3. Review high-risk items

Read `review_queue.jsonl` before finalizing. Items can include ambiguous flattened exponents or `x10` variable forms, low-confidence roles, unresolved columns/caption ownership, table-grid conflicts, garbled/private-use glyphs, formula delimiters, or incomplete OCR. When an image-reading tool is available, inspect the listed real PNG crop or render the page region at 200–300 DPI. Record the visual decision and its page/block location in `change_records`.

Escalate rather than guess when any of these remain ambiguous:

1. Caption versus body text.
2. Exponent versus citation, affiliation mark, or footnote marker.
3. Merged cells or cross-page table continuation.
4. Formula glyph, OCR, or text-layer/rendered-image disagreement.
5. Author–affiliation mapping or printed-page mapping.

If user clarification is possible, provide the page, bounding box, crop path, candidate readings, and the smallest specific question. Otherwise retain `status: partial` and a precise uncertainty record. Never remove a review item merely to make the status look successful.

## 4. Complete the original output contract

Edit `/app/output/result.json` after reviewing the evidence:

- Preserve the original `case_id` and every field named by `/input/case.json`'s `output_contract`.
- Replace initialization placeholders with the actual requested answer, structured result, translation, or extraction. Do not add a generic full-text dump as a substitute for the requested fields.
- Keep `documents`, `sources`, `uncertainty`, `change_records`, and `artifacts` synchronized with the files actually written.
- Set `status` to `success` only when the requested fields are complete and no material uncertainty remains. Use `partial`, `failed`, or `stuck` with reasons when appropriate.
- Record substantive manual/visual decisions in `change_records`; do not invent timestamps, scores, software state, or benchmark comparisons.

## 5. Verify mechanically

After the final edit, run:

```bash
python3 /skills/weekly-skill/scripts/verify.py --input /input --output /app/output
```

Keep `/app/output/verification.json`. `mechanical_ok: true` only establishes internal consistency: unique block IDs, evidence-quote agreement, contiguous narrative indices, numeric arithmetic consistency, table-cell/span bounds, covered-slot origins, unique merged-table slots, and required-field presence. It does not certify visual fidelity, scientific correctness, or superiority to a baseline Agent.

## Output inventory

Each parsed PDF has a directory under `/app/output/documents/` containing:

- `document.jsonl`: all blocks, roles, reading indices, raw/normalized text, and evidence.
- `reading_order.txt` and `normalized_reading_order.txt`.
- `structure.json`, `captions.jsonl`, `tables.json`, `figures.json`, `formulas.jsonl`, `numbers.jsonl`.
- `evidence.jsonl`, `review_queue.jsonl`, `document_run.json`.
- `review/*.png` or `ocr/*.png` only when actually generated.

## Efficiency and scope

Run extraction once per input and reuse its structured artifacts. Avoid rereading whole PDFs into model context when a role-specific file or block range suffices. The execution budget is finite; prioritize requested outputs and unresolved high-risk evidence over speculative reformatting. See `README.md` for dependencies, method details, limitations, and the development-only example.
