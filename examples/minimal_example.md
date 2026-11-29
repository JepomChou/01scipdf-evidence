# 最小调用示例（非正式案例）

以下输入和输出均为合成示例，仅说明接口与证据结构，不是组织方固定案例、白板或预测成绩。

## 示例输入

假设本地文件 `/tmp/example.pdf` 是一份双栏论文，其中包含标题、摘要、一个图注、一张两行表格以及原文中的 $1.25\times10^{-6}$。

```bash
python3 scripts/run_case.py \
  --pdf /tmp/example.pdf \
  --case-id example-local \
  --work /tmp/example-work \
  --output /tmp/example-output
```

## 示意输出

`/tmp/example-output/result.json` 的解析阶段可能为：

```json
{
  "case_id": "example-local",
  "status": "partial",
  "documents": [
    {
      "input_file": "/tmp/example.pdf",
      "status": "partial",
      "page_count": 2,
      "review_count": 1
    }
  ],
  "uncertainty": [
    {
      "issue": "possible_flattened_scientific_exponent",
      "page": 1,
      "status": "needs_visual_review"
    }
  ]
}
```

`numbers.jsonl` 中一条已经由上标字体与基线确认的示意记录为：

```json
{
  "raw_text": "1.25 x 10-6",
  "normalized_text": "1.25e-6",
  "mantissa": "1.25",
  "exponent": "-6",
  "exact_value": "0.00000125",
  "page": 1,
  "block_id": "p001.b009",
  "confidence": "high",
  "basis": "PDF superscript flag"
}
```

对应证据必须能通过 `document.jsonl` 中的同一块 ID 找到完整原文和 bbox。若案例还要求问答、翻译或字段提取，Agent 应在阅读结构化结果后补齐 `result.json` 的原始合同字段，再运行：

```bash
python3 scripts/verify.py --output /tmp/example-output
```
