# SciPDF-Evidence 0.3.0

面向科研 PDF 的可调用解析 Skill。目标不是生成一段貌似完整的全文，而是保留可复核的块级结构、内容角色、阅读顺序、表格单元格、公式 token、科学计数法与原文坐标。解析器只处理输入材料，不包含正式案例答案，也不生成评测分数。

## 1. 运行条件

运行时不访问网络，不需要 API 密钥。文本提取按以下顺序选择：

| 组件 | 用途 | 本地实证状态 |
|-|-|-|
| PyMuPDF | 字符、字体、基线、坐标、图像、矢量区域、表格检测、复核裁剪 | 首选；测试版本为 2.2 |
| Poppler `pdftotext` | PyMuPDF 缺失时的块、行、词及坐标提取 | 已强制执行真实降级回归 |
| Tesseract | 仅对无文字层的图片页生成 OCR TSV | 已用图片型中英文 PDF 实测；测试版本为 5.3.4 |

Python 要求为 3.10 或更高版本。评估环境若提供 `environment/resources.yaml`，应先读取其中声明的固定工具路径；本实现不依赖运行时在线安装。OCR 语言可用 `SCIPDF_OCR_LANG` 指定，例如 `eng+chi_sim`；未指定时使用 Tesseract 默认语言，不假定多语言模型已经安装。`SCIPDF_FORCE_PDFTOTEXT=1` 仅用于开发时强制验证降级路径。

## 2. 调用方式

### 平台案例

```bash
python3 /skills/weekly-skill/scripts/run_case.py \
  --input /input --work /app/work --output /app/output
```

`run_case.py` 读取真实的 `/input/case.json`、`task.md` 和全部 PDF，先写出部分 `result.json`，再逐文件更新。脚本只完成证据准备，不代替 Agent 回答案例中的科学问题。Agent 必须依据解析结果补齐原始 `output_contract` 字段，随后执行：

```bash
python3 /skills/weekly-skill/scripts/verify.py --input /input --output /app/output
```

### 单文件开发调用

```bash
python3 scripts/run_case.py \
  --pdf /absolute/path/to/paper.pdf \
  --case-id local-development \
  --work /absolute/path/to/work \
  --output /absolute/path/to/output
```

也可直接调用解析器：

```bash
python3 scripts/scipdf.py /absolute/path/to/paper.pdf \
  --output /absolute/path/to/document-output
```

## 3. 输入与输出

输入为一个或多个实际 PDF；平台模式下递归读取 `/input/*.pdf`，并保留 `case.json` 声明的 `case_id` 和输出字段。不依赖文件名、领域标签或预先抽取的答案层。

顶层输出包括 `result.json`、`run_report.json` 和 `verification.json`。每个 PDF 在 `documents/NN_stem/` 下生成：

| 文件 | 内容 |
|-|-|
| `document.jsonl` | 全部文本块，含角色、原始文本、规范化文本、阅读序号、栏信息、跨页链接和证据 |
| `reading_order.txt` | 正文、标题、摘要、章节和公式；排除题注、图内标签、表格单元格、脚注、页眉页脚和参考文献条目 |
| `normalized_reading_order.txt` | 保守换行显示；保留复合词连字符和可能的数学负号 |
| `structure.json` | 标题、作者、单位、摘要、章节标题及角色计数 |
| `captions.jsonl` | 图注、表注、所属图像/矢量区域/表格及未解决状态 |
| `figures.json` | 位图和矢量图形区域的页码与坐标 |
| `tables.json` | 原始分页表、单元格、跨度、表头、覆盖槽位、独立逻辑续表视图和错误记录 |
| `formulas.jsonl` | 公式原文、编号、token、基线、上下标关系、Unicode 上标和分隔符问题；`latex` 为 `null` |
| `numbers.jsonl` | 科学计数法的原文、规范形式、尾数、指数、精确十进制值与判定依据 |
| `evidence.jsonl` | 物理页码、可识别的印刷页码、块 ID、bbox、逐字引文和提取方法 |
| `review_queue.jsonl` | 需视觉复核的具体问题、位置、候选解释和状态 |
| `document_run.json` | 单文档输入、状态、错误、计数和产物记录 |
| `review/*.png`、`ocr/*.png` | 仅在实际生成时存在的复核裁剪图或 OCR 页面图 |

## 4. 方法

### 内容角色与阅读顺序

原始 PDF 块会在章节标题、摘要、题注、首页机构/联系方式和表注边界拆分；同一行分离的章节编号与标题、公式碎片与编号会在几何证据充分时重新关联，并保存源块 ID 和源引文。标题、作者、单位、摘要、章节、图注、图内文字、表格、公式、脚注、页眉页脚和参考文献分别保留。

版面排序根据实际文字行投影识别单栏、双栏、三栏和非对称栏，不再使用固定页面中线。居中前置信息、跨栏摘要和宽块形成水平带；带内按栏从左到右、栏内从上到下排序。图注关联区域内的坐标轴和图例标为 `figure_text`，不参与栏投影或正文流。无法可靠判断时采用确定性回退顺序并进入复核队列。

摘要、参考文献和章节角色在阅读顺序形成后重新核定，避免另一栏的“References”提前改变本栏状态。跨页续接只在上一页无终止标点且下一页具有小写或连接词证据时建立链接，不擅自合并原文。

### 表格

PyMuPDF 使用 `find_tables(refine=True, use_layout=False)`，并以 refined placements 和逻辑网格联合恢复结构。原点单元格保存 `rowspan`、`colspan`，被覆盖槽位引用原点；空单元格与未分配槽位不混同。每个单元格另做裁剪文本交叉核对。

跨页逻辑表只在连续页、列数和列边界相容、位置连续且具有相同结构表头或明确续表证据时生成。`merged_tables` 排除重复表头并给出连续行号，原始分页表始终保留。精修失败时保留检测器原始矩阵，标记跨度未解析；仅有单非空列或明显多行坐标轴文字的候选会作为疑似图形拒绝并记录原因。

### 科学计数法与公式

解析器同时检查 Unicode 上标、PDF superscript 标志、字体尺寸和基线几何。跨多个文本跨度的尾数与指数可联合恢复，例如保留 `1.25 x 10-6` 原文，同时输出 `1.25e-6`、尾数 `1.25`、指数 `-6` 和精确值 `0.00000125`。整行扫描可发现按词分片的扁平指数；已由上标证据恢复的同一 token 不重复报警。无数字尾数的 `x10⁻³` 被视为可能的变量表达式并复核，不擅自写成 `1e-3`。

公式保存原始 token、字号、基线、上下标关系、Unicode 上标与分隔符配对问题。公式编号旁的同行碎片可以合并，但不推断分式、矩阵或 LaTeX。替换符、私用区和异常控制字符保留原码并生成复核项。

### OCR 与异常

仅当页面存在图片且没有任何文本块时尝试 OCR；已有文字层不被覆盖。OCR 结果使用独立 `extraction_method: ocr_tesseract` 和平均置信度。Tesseract 缺失、识别为空或执行失败会进入人工复核队列。加密 PDF 不尝试绕过密码；文件打开失败、无 PDF、无依赖和单文档失败均保留实际原因。

## 5. 复核与人工接管

下列情况不得静默猜测：题注与正文归属不清；上标可能是指数、引文或单位标；合并单元格和跨页续表不唯一；公式、OCR 与渲染图不一致；作者单位或印刷页码映射不清；复杂栏分配或表格网格互相矛盾。

需要用户辨认时，应提供物理页码、bbox、实际裁剪图、候选读法和最小化问题。无法获得确认时，保留部分完成状态和具体不确定性，不删除复核记录。

## 6. 自查范围

`verify.py` 独立读取原始合同并检查：字段和 `case_id`；块 ID 与证据覆盖；正文阅读序号；科学计数法算术；表格单元格和跨度边界；覆盖槽位原点；逻辑续表槽位唯一性；复核项位置。

`mechanical_ok: true` 不表示逐字视觉校对通过，不表示角色、阅读顺序、表格或公式完全正确，也不表示相对基础 Agent 已产生质量或效率增益。

## 7. 开发验证

项目根目录的统一回归入口为：

```bash
python3 dev/run_all.py
```

该入口依次执行基线、边界、合并/续表、真实中英文 OCR、真实 Poppler 降级、双跑稳定性和朴素提取对照。最近一次七项全部通过。合成双栏样例得到 33 个块、2 个题注、1 个表格和 2 个复核项；合并表格的 4 个跨度及跨页表 46 个连续数据行均符合预置真值；图片型中英文页得到 4 个 OCR 块，目标英文、数值和中文均被识别。

朴素对照使用 PyMuPDF `get_text(text, sort=True)`。在同一合成样例中，朴素方法未能保证左栏续句先于右栏，并把图注和表格单元格混入正文；本 Skill 三项均通过。该结果只说明这个开发样例，不是正式案例成绩或通用优势证明。

另对两篇公开真实论文进行了不纳入提交包的开发测试：ResNet 论文 12 页、743 块、2 个编号公式；Attention 论文 15 页、673 块、3 个编号公式。两者的标题、作者、机构和摘要结构经过针对性检查，机械自检通过；因真实乱码字形、表格网格或栏归属复核项，二者均为 `partial`，不宣称视觉完全正确。详细记录见 `VALIDATION.md`。

## 8. 限制与维护

图片型表格尚不能从 OCR 自动恢复可靠单元格拓扑；复杂绕图、跨栏插图、无编号标题、多行公式和私用区字形仍需视觉复核。真实论文中的表格检测可能包含候选或回退结构，应查看 `review_flags` 和 `errors`，不得只按表格数量判断质量。重复运行稳定性不等于内容正确性。

修改解析规则时，应重新运行全部回归，并至少增加一个能触发旧错误的匿名或自造样例；不得用正式测试答案作为开发资源。公开仓库为 [JepomChou/01scipdf-evidence](https://github.com/JepomChou/01scipdf-evidence)，提交根目录的 `GITHUB_URL.txt` 指定仓库和 `SKILL.md` 入口。
