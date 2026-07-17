# 通用文档页面图像化重构原型

这个项目不再只针对 PDF。新的技术路线是：先把任意输入文档统一转换为页面图片，后续算法只处理页面图片，从而绕开 PDF、Word、PPT、扫描件等格式差异。

当前原型支持两类输入：

- PDF 文件：程序会把每一页渲染为 `page_images/page_N.png`。
- 已准备好的图片目录：程序直接读取其中的 `page_1.png`、`page_2.png` 等页面图片。

统一得到页面图片后，流程变为：

1. 对每张页面图片获取 `page_text`。
   - 第一版没有接入真实 OCR。
   - PDF 输入暂时使用 PDF 文本层模拟 OCR。
   - 图片目录输入可放置同名 `.txt` 或 `*_ocr.txt` 作为 OCR 占位文本。
2. 判断页面复杂度。
   - `simple_text`：单栏文本页，不调用大模型。
   - `complex_layout`：包含图片、多块文本、表格、公式、多栏或复杂布局的页面。
3. `simple_text` 页面直接用 OCR 文本生成手机单列阅读 HTML。
4. `complex_layout` 页面生成 `layout_instruction.json`，描述页面类型、标题、正文块、图片块、建议重排方式和图片处理策略。
   - 默认使用本地规则生成。
   - 可选启用 Qwen 多模态大模型，让模型基于页面截图和 PDF 文本层增强分析结果。
5. 基于页面类型与指令生成 `rebuilt.html`，再导出 `phone_rebuilt.pdf`。

## 安装依赖

```bash
python -m pip install -r requirements.txt
```

依赖：

- `pymupdf`：渲染 PDF 页面、读取 PDF 文本层、提取嵌入图片、导出手机 PDF。

## 运行方式

默认读取项目根目录下的 `input.pdf`：

```bash
python main.py
```

指定 PDF：

```bash
python main.py path/to/document.pdf
```

指定页面图片目录：

```bash
python main.py path/to/page_images_dir
```

图片目录应包含：

```text
page_images_dir/
├── page_1.png
├── page_1.txt        # 可选，模拟 OCR 文本
├── page_2.png
└── page_2_ocr.txt    # 可选，模拟 OCR 文本
```

也可以使用显式参数：

```bash
python main.py --input path/to/document.pdf --out output
```

### 启用 Qwen 大模型分析

不要把 API key 写进源码。先在当前终端设置环境变量：

PowerShell：

```powershell
$env:QWEN_API_KEY="你的新 API key"
```

也兼容 `DASHSCOPE_API_KEY`。

然后运行：

```bash
python main.py input.pdf --llm-analysis
```

默认只对 `complex_layout` 页面调用大模型，简单文本页继续走本地规则。若要让模型分析全部页面：

```bash
python main.py input.pdf --llm-analysis --llm-pages all
```

可选参数：

```bash
python main.py input.pdf --llm-analysis --llm-model qwen-vl-plus --llm-timeout 120
```

### 启用 Qwen + Seedance 完整链路

完整链路包含三步大模型：

1. Qwen 分析原 PDF 页面。
2. Qwen 生成移动端排版方案 `layout_plan.json`。
3. Seedance/图片大模型绘制最终页面图片，再合成图片版 PDF。

先设置环境变量：

```powershell
$env:DASHSCOPE_API_KEY="你的 Qwen 或 DashScope API key"
$env:SEEDANCE_API_KEY="你的 Seedance API key"
$env:SEEDANCE_API_BASE="你的 Seedance 图片生成 endpoint"
$env:SEEDANCE_MODEL="你的 Seedance 模型名"
```

验收命令：

```powershell
.\.venv\Scripts\python.exe .\main.py input.pdf --pages 1,2,3 --llm-analysis --llm-pages all --llm-layout --image-render seedance --require-llm --out output_seedance
```

输出：

- `output_seedance/layout_instructions/`：每页 Qwen 分析 JSON。
- `output_seedance/layout_plan.json`：Qwen 排版方案。
- `output_seedance/rendered_pages/`：Seedance 生成页面图片。
- `output_seedance/seedance_rebuilt.pdf`：Seedance 图片版 PDF。

环境变量：

- `QWEN_API_KEY`：Qwen API key。
- `QWEN_MODEL`：默认模型名，未设置时使用 `qwen-vl-plus`。
- `QWEN_API_BASE`：OpenAI 兼容接口地址，未设置时使用 DashScope 兼容接口。
- `SEEDANCE_API_KEY`：Seedance/图片大模型 API key。
- `SEEDANCE_API_BASE`：Seedance 图片生成接口地址。若以 `/v1` 或 `/api/v3` 结尾，程序会自动补 `/images/generations`。
- `SEEDANCE_MODEL`：Seedance/图片大模型模型名。

### 启用高准确度混合链路

混合模式把语义决策和最终渲染分开：

1. Qwen 多模态模型查看页面截图并识别标题、正文、表格、公式、插图、书衣面板和漫画画格。
2. Qwen 生成带 `source_page`、内容块 ID 和归一化 `crop_box` 的分页方案。
3. 程序校验内容块覆盖率、裁切区域覆盖率、重复裁切和漫画/书衣的结构约束；失败时触发模型自纠错或确定性安全回退。
4. 文字、数字、表格和公式由本地 PDF 引擎使用原始内容块渲染，模型不能改写正文。
5. 数据图表和带文字的视觉内容保留原图；图片模型只处理明确标记为安全的普通插画。
6. 最终生成 `hybrid_validation.json`，记录文本块、图片块和源页面裁切覆盖率。

运行命令：

```powershell
.\.venv\Scripts\python.exe .\main.py input.pdf --llm-analysis --llm-pages all --llm-layout --image-render hybrid --require-llm --out output_hybrid
```

除 Qwen 配置外，混合模式的图片模型步骤仍需要：

```powershell
$env:SEEDANCE_API_KEY="你的图片模型 API key"
$env:SEEDANCE_API_BASE="图片生成 endpoint"
$env:SEEDANCE_MODEL="图片模型名"
```

若页面中的所有视觉内容都包含原稿文字、数据或叙事画格，安全策略会将其全部标记为 `preserve_original`，图片生成阶段不会替换这些素材。

如果单页模型请求失败，程序会在对应 `layout_instruction.json` 中写入 `llm_analysis.status=fallback_to_rules`，并保留本地规则结果继续生成 HTML 和 PDF。

## 输出结构

```text
output/
├── page_images/
├── extracted_figures/
├── layout_instructions/
├── rebuilt.html
├── phone_rebuilt.pdf
└── compare.html
```

- `page_images/`：所有输入统一后的页面图片。
- `extracted_figures/`：从 PDF 中提取到的嵌入图片。图片目录输入第一版暂不做图块切分。
- `layout_instructions/`：每页的 `page_N.json`，以及汇总版 `all_pages.json`。
- `rebuilt.html`：最终手机阅读版本。
- `phone_rebuilt.pdf`：由 `rebuilt.html` 导出的手机尺寸 PDF。
- `compare.html`：调试展示页，左侧是原始页面图片，右侧是手机重构页面，下方是对应的 `layout_instruction.json`。

## 页面策略

### simple_text

简单文本页不调用大模型。程序直接使用 OCR 文本，交给 HTML/CSS 按手机屏幕宽度自然重排。

### complex_layout

复杂页面默认使用规则生成 `layout_instruction.json`。启用 `--llm-analysis` 后，会把规则版初稿、页面截图和 PDF 文本层一起发给 Qwen 多模态模型，让模型输出更准确的重排指令。

指令中包含：

- 页面类型
- 标题
- 正文块
- 图片块
- 建议重排方式
- 图片处理策略

### 图片处理策略

- 普通插图默认保留原图。
- 流程图、架构图、示意图可标记为 `redraw_candidate`，后续可选重绘。
- 数据图表不自动重绘，只保留原图，避免数据失真。

## 技术路线重点

- 本系统不依赖具体文档格式。
- 所有文档先统一转成页面图片。
- 简单文本页不用大模型。
- 复杂图文页才使用多模态大模型或其规则占位版本。
- 插图优先保留，流程图/架构图只作为可选重绘候选。
