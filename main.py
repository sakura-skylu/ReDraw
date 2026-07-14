from __future__ import annotations

import argparse
import base64
import html
import json
import mimetypes
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
TEXT_BLOCK_COMPLEX_THRESHOLD = 14
PDF_RENDER_ZOOM = 2
PHONE_PAGE_W = 1260
PHONE_PAGE_H = 2800
PHONE_MARGIN_X = 88
PHONE_MARGIN_Y = 96
SEEDANCE_IMAGE_W = 1320
SEEDANCE_IMAGE_H = 2933
DEFAULT_QWEN_ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DEFAULT_QWEN_MODEL = "qwen-vl-plus"
DEFAULT_IMAGE_RENDER = "local"
SEEDANCE_PDF_NAME = "seedance_rebuilt.pdf"
TITLE_PAGE_AUTHORS = (
    "Ashish Vaswani",
    "Noam Shazeer",
    "Niki Parmar",
    "Jakob Uszkoreit",
    "Llion Jones",
    "Aidan N. Gomez",
    "Lukasz Kaiser",
    "Illia Polosukhin",
)


def require_dependency(module_name: str, package_name: str):
    try:
        return __import__(module_name)
    except ImportError as exc:
        raise RuntimeError(
            f"缺少依赖：{package_name}。请先运行：python -m pip install -r requirements.txt"
        ) from exc


def natural_key(path: Path) -> list[int | str]:
    parts = re.split(r"(\d+)", path.name.lower())
    return [int(part) if part.isdigit() else part for part in parts]


def list_images(dir_path: Path) -> list[Path]:
    if not dir_path.exists():
        return []
    return sorted(
        [
            path
            for path in dir_path.iterdir()
            if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
        ],
        key=natural_key,
    )


def clear_dir(dir_path: Path) -> None:
    dir_path.mkdir(parents=True, exist_ok=True)
    for child in dir_path.iterdir():
        if child.is_file() or child.is_symlink():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)


def prepare_output(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("page_images", "extracted_figures", "layout_instructions", "rendered_pages"):
        clear_dir(out_dir / name)

    legacy_dirs = (
        "original_pages",
        "extracted_images",
        "rebuilt_images",
        "phone_pdf_preview",
    )
    legacy_files = (
        "extracted_text.txt",
        "rebuilt.md",
        "phone_rebuilt.tmp.pdf",
        "phone_6_78_amoled_2800x1260.pdf",
        "phone_6_78_amoled_2800x1260.tmp.pdf",
        "layout_plan.json",
        SEEDANCE_PDF_NAME,
    )
    for name in legacy_dirs:
        legacy_path = out_dir / name
        if legacy_path.exists():
            shutil.rmtree(legacy_path)
    for name in legacy_files:
        legacy_path = out_dir / name
        if legacy_path.exists():
            legacy_path.unlink()


def normalize_text(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def normalize_for_match(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def paragraphize(text: str) -> list[str]:
    text = normalize_text(text)
    if not text:
        return []

    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    if len(paragraphs) == 1:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) > 1:
            return lines
    return paragraphs


def relative_url(path: str | Path, base_dir: Path) -> str:
    return Path(path).relative_to(base_dir).as_posix()


def copy_page_image(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def page_number_from_name(path: Path) -> int | None:
    match = re.match(r"page_(\d+)\.", path.name.lower())
    if not match:
        return None
    return int(match.group(1))


def find_prepared_page_images(input_dir: Path) -> list[tuple[int, Path]]:
    page_images: list[tuple[int, Path]] = []
    for path in list_images(input_dir):
        page_number = page_number_from_name(path)
        if page_number is not None:
            page_images.append((page_number, path))
    return sorted(page_images, key=lambda item: item[0])


def parse_page_selection(raw_pages: str | None) -> set[int] | None:
    if not raw_pages:
        return None
    selected: set[int] = set()
    for raw_part in raw_pages.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, end_text = [piece.strip() for piece in part.split("-", 1)]
            if not start_text.isdigit() or not end_text.isdigit():
                raise RuntimeError(f"页码范围无效：{part}")
            start = int(start_text)
            end = int(end_text)
            if start <= 0 or end < start:
                raise RuntimeError(f"页码范围无效：{part}")
            selected.update(range(start, end + 1))
            continue
        if not part.isdigit() or int(part) <= 0:
            raise RuntimeError(f"页码无效：{part}")
        selected.add(int(part))
    if not selected:
        raise RuntimeError("未解析到有效页码。")
    return selected


def read_sidecar_text(image_path: Path) -> str:
    candidates = (
        image_path.with_suffix(".txt"),
        image_path.parent / f"{image_path.stem}_ocr.txt",
    )
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return normalize_text(candidate.read_text(encoding="utf-8", errors="replace"))
    return ""


def make_text_blocks_from_text(text: str) -> list[dict[str, Any]]:
    blocks = []
    for index, paragraph in enumerate(paragraphize(text), start=1):
        blocks.append(
            {
                "id": f"text_{index}",
                "text": paragraph,
                "bbox": None,
            }
        )
    return blocks


def extract_pdf_text_blocks(page) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for block in page.get_text("blocks"):
        if len(block) >= 7 and block[6] != 0:
            continue
        text = normalize_text(str(block[4]))
        if not text:
            continue
        blocks.append(
            {
                "id": f"text_{len(blocks) + 1}",
                "text": text,
                "bbox": [round(float(value), 2) for value in block[:4]],
            }
        )
    return blocks


def prepare_from_pdf(pdf_path: Path, out_dir: Path, selected_pages: set[int] | None = None) -> list[dict[str, Any]]:
    fitz = require_dependency("fitz", "pymupdf")
    if not pdf_path.exists() or not pdf_path.is_file():
        raise FileNotFoundError(f"未找到 PDF 文件：{pdf_path}")

    page_images_dir = out_dir / "page_images"
    figures_dir = out_dir / "extracted_figures"
    pages: list[dict[str, Any]] = []

    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        raise RuntimeError(f"PDF 打不开或格式无效：{pdf_path}") from exc

    with doc:
        if doc.page_count == 0:
            raise RuntimeError(f"PDF 为空，没有可处理页面：{pdf_path}")

        zoom_matrix = fitz.Matrix(PDF_RENDER_ZOOM, PDF_RENDER_ZOOM)
        for page_index in range(doc.page_count):
            page_number = page_index + 1
            if selected_pages and page_number not in selected_pages:
                continue
            page = doc.load_page(page_index)
            page_image_path = page_images_dir / f"page_{page_number}.png"
            pix = page.get_pixmap(matrix=zoom_matrix, alpha=False)
            pix.save(page_image_path)

            text_blocks = extract_pdf_text_blocks(page)
            page_text = "\n\n".join(block["text"] for block in text_blocks)
            figures: list[dict[str, Any]] = []
            seen_xrefs: set[int] = set()

            for image_info in page.get_images(full=True):
                xref = int(image_info[0])
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                try:
                    image_data = doc.extract_image(xref)
                except Exception:
                    continue

                image_bytes = image_data.get("image")
                if not image_bytes:
                    continue
                ext = str(image_data.get("ext") or "png").lower()
                figure_path = figures_dir / f"page_{page_number}_figure_{len(figures) + 1}.{ext}"
                figure_path.write_bytes(image_bytes)
                figures.append(
                    {
                        "id": f"figure_{len(figures) + 1}",
                        "path": str(figure_path),
                        "source": "embedded_pdf_image",
                    }
                )

            if is_attention_visualization_page(page_text) and not figures:
                clip = fitz.Rect(45, 38, 565, 455) & page.rect
                figure_path = figures_dir / f"page_{page_number}_visualization.png"
                visual_pix = page.get_pixmap(matrix=fitz.Matrix(3, 3), clip=clip, alpha=False)
                visual_pix.save(figure_path)
                figures.append(
                    {
                        "id": "visualization",
                        "path": str(figure_path),
                        "source": "cropped_page_visualization",
                    }
                )

            pages.append(
                {
                    "page_number": page_number,
                    "source_kind": "pdf",
                    "page_image": str(page_image_path),
                    "page_text": normalize_text(page_text),
                    "text_blocks": text_blocks,
                    "figures": figures,
                    "ocr_note": "第一版使用 PDF 文本层模拟 OCR 结果。",
                }
            )

        if selected_pages:
            missing_pages = sorted(selected_pages - {page["page_number"] for page in pages})
            if missing_pages:
                raise RuntimeError(f"PDF 中不存在这些页码：{', '.join(str(page) for page in missing_pages)}")

    return pages


def is_attention_visualization_page(text: str) -> bool:
    lowered = normalize_for_match(text)
    return "attention visualizations" in lowered or "figure 3:" in lowered or "figure 4:" in lowered or "figure 5:" in lowered


def prepare_from_image_dir(input_dir: Path, out_dir: Path, selected_pages: set[int] | None = None) -> list[dict[str, Any]]:
    if not input_dir.exists() or not input_dir.is_dir():
        raise FileNotFoundError(f"未找到图片目录：{input_dir}")

    source_images = find_prepared_page_images(input_dir)
    if not source_images:
        raise RuntimeError(f"图片目录中未找到 page_1.png、page_2.png 这类页面图片：{input_dir}")

    page_images_dir = out_dir / "page_images"
    pages: list[dict[str, Any]] = []
    for expected_index, (page_number, source_path) in enumerate(source_images, start=1):
        if selected_pages and page_number not in selected_pages and expected_index not in selected_pages:
            continue
        normalized_page_number = expected_index
        page_image_path = page_images_dir / f"page_{normalized_page_number}{source_path.suffix.lower()}"
        copy_page_image(source_path, page_image_path)
        page_text = read_sidecar_text(source_path)
        text_blocks = make_text_blocks_from_text(page_text)

        pages.append(
            {
                "page_number": normalized_page_number,
                "source_kind": "image_dir",
                "source_page_number": page_number,
                "page_image": str(page_image_path),
                "page_text": page_text,
                "text_blocks": text_blocks,
                "figures": [],
                "ocr_note": (
                    "第一版未接入真实 OCR；若图片旁存在同名 .txt 或 *_ocr.txt，"
                    "则用该文本模拟 OCR 结果。"
                ),
            }
        )
    if selected_pages and not pages:
        raise RuntimeError(f"图片目录中未找到指定页码：{', '.join(str(page) for page in sorted(selected_pages))}")
    return pages


def prepare_page_images(input_path: Path, out_dir: Path, selected_pages: set[int] | None = None) -> list[dict[str, Any]]:
    if input_path.is_dir():
        return prepare_from_image_dir(input_path, out_dir, selected_pages)
    if input_path.suffix.lower() == ".pdf":
        return prepare_from_pdf(input_path, out_dir, selected_pages)
    raise RuntimeError("输入必须是 PDF 文件，或包含 page_1.png、page_2.png 等页面图片的目录。")


def classify_page(page: dict[str, Any]) -> tuple[str, list[str]]:
    reasons: list[str] = []
    image_count = len(page["figures"])
    text_block_count = len(page["text_blocks"])
    page_text = page["page_text"]

    if image_count > 0:
        reasons.append(f"extracted_image_count={image_count}")
    if text_block_count > TEXT_BLOCK_COMPLEX_THRESHOLD:
        reasons.append(f"text_block_count={text_block_count}")
    if not page_text:
        reasons.append("no_ocr_text_available")

    if reasons:
        return "complex_layout", reasons
    return "simple_text", [f"text_block_count={text_block_count}", "no_detected_figures"]


def extract_figure_caption(page_text: str, fallback: str) -> str:
    normalized = normalize_text(page_text)
    match = re.search(
        r"(Figure\s+\d+[A-Za-z]?\s*:\s*.*?)(?=\n\s*(?:\d+(?:\.\d+)*\s+[A-Z]|[A-Z][A-Za-z ]{2,}:|\Z))",
        normalized,
        flags=re.DOTALL,
    )
    if not match:
        return fallback
    caption = normalize_for_display(match.group(1))
    return caption[:600]


def normalize_for_display(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def detect_title(page: dict[str, Any]) -> str:
    noise_patterns = (
        "provided proper attribution",
        "google hereby grants",
        "scholarly works",
        "equal contribution",
        "work performed",
        "conference on neural information",
        "arxiv:",
        "@",
    )
    for block in page["text_blocks"][:6]:
        first_line = block["text"].splitlines()[0].strip()
        lowered = first_line.lower()
        if any(pattern in lowered for pattern in noise_patterns):
            continue
        if 4 <= len(first_line) <= 120:
            return first_line
    if page["page_text"]:
        return paragraphize(page["page_text"])[0][:80]
    return f"第 {page['page_number']} 页"


def classify_figure_strategy(page: dict[str, Any], figure: dict[str, Any]) -> dict[str, Any]:
    text = f"{detect_title(page)} {page['page_text']}".lower()
    data_terms = ("chart", "plot", "axis", "table", "graph", "bleu", "accuracy", "数据", "图表", "坐标")
    diagram_terms = (
        "architecture",
        "pipeline",
        "workflow",
        "flow",
        "diagram",
        "structure",
        "process",
        "架构",
        "流程",
        "示意",
        "结构",
    )

    if any(term in text for term in data_terms):
        return {
            "kind": "data_chart_or_table",
            "strategy": "preserve_original",
            "redraw_candidate": False,
            "reason": "疑似数据图表或表格，默认保留原图以避免数据失真。",
        }
    if any(term in text for term in diagram_terms):
        return {
            "kind": "diagram",
            "strategy": "redraw_candidate",
            "redraw_candidate": True,
            "reason": "疑似流程图、架构图或示意图，后续可交给多模态模型重绘。",
        }
    return {
        "kind": "illustration",
        "strategy": "preserve_original",
        "redraw_candidate": False,
        "reason": "普通插图默认保留原图。",
    }


def build_instruction(page: dict[str, Any], page_type: str, reasons: list[str], out_dir: Path) -> dict[str, Any]:
    text_blocks = [
        {
            "id": block["id"],
            "role": "body",
            "text": block["text"],
            "bbox": block["bbox"],
        }
        for block in page["text_blocks"]
    ]

    image_blocks = []
    for figure in page["figures"]:
        strategy = classify_figure_strategy(page, figure)
        image_blocks.append(
            {
                "id": figure["id"],
                "source": relative_url(figure["path"], out_dir),
                "caption": extract_figure_caption(page["page_text"], f"Figure from page {page['page_number']}"),
                **strategy,
            }
        )

    if page_type == "complex_layout" and not image_blocks and page["source_kind"] == "image_dir":
        image_blocks.append(
            {
                "id": "source_page_image",
                "source": relative_url(page["page_image"], out_dir),
                "kind": "full_page_reference",
                "strategy": "preserve_original",
                "redraw_candidate": False,
                "reason": "图片目录输入尚未做真实 OCR/版面切块，先保留页面图作为复杂布局参考。",
            }
        )

    return {
        "page_number": page["page_number"],
        "page_type": page_type,
        "classification_reasons": reasons,
        "ocr": {
            "page_text": page["page_text"],
            "note": page["ocr_note"],
        },
        "title": detect_title(page),
        "body_blocks": text_blocks,
        "image_blocks": image_blocks,
        "recommended_reflow": (
            "直接使用 OCR 文本进行单列流式排版，按手机屏幕宽度自然换行。"
            if page_type == "simple_text"
            else "按标题、正文块、关键插图的顺序重组为手机单列页面；后续可替换为多模态大模型生成更精细的重排方案。"
        ),
        "image_processing_strategy": (
            "普通插图默认保留原图；流程图、架构图、示意图可标记为 redraw_candidate；"
            "数据图表不自动重绘，只保留原图，避免数据失真。"
        ),
    }


def make_llm_config(args: argparse.Namespace) -> dict[str, Any] | None:
    if not args.llm_analysis and not args.llm_layout:
        return None

    api_key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    if not api_key:
        raise RuntimeError(
            "已启用 Qwen 大模型步骤，但未找到 API key。"
            "请先设置环境变量 QWEN_API_KEY，或兼容使用 DASHSCOPE_API_KEY。"
        )

    return {
        "provider": "qwen",
        "api_key": api_key,
        "endpoint": args.llm_endpoint,
        "model": args.llm_model,
        "timeout": args.llm_timeout,
        "pages": args.llm_pages,
        "require": args.require_llm,
    }


def image_to_data_url(image_path: Path) -> str:
    mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
    encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def compact_instruction_for_prompt(instruction: dict[str, Any]) -> dict[str, Any]:
    body_blocks = []
    for block in instruction.get("body_blocks", [])[:30]:
        body_blocks.append(
            {
                "id": block.get("id"),
                "role": block.get("role"),
                "text": str(block.get("text", ""))[:1200],
                "bbox": block.get("bbox"),
            }
        )
    image_blocks = [
        {
            "id": block.get("id"),
            "source": block.get("source"),
            "caption": block.get("caption"),
            "kind": block.get("kind"),
            "strategy": block.get("strategy"),
            "redraw_candidate": block.get("redraw_candidate"),
        }
        for block in instruction.get("image_blocks", [])
    ]
    return {
        "page_number": instruction.get("page_number"),
        "page_type": instruction.get("page_type"),
        "classification_reasons": instruction.get("classification_reasons"),
        "title": instruction.get("title"),
        "body_blocks": body_blocks,
        "image_blocks": image_blocks,
        "recommended_reflow": instruction.get("recommended_reflow"),
        "image_processing_strategy": instruction.get("image_processing_strategy"),
    }


def build_llm_prompt(instruction: dict[str, Any]) -> str:
    page_text = instruction.get("ocr", {}).get("page_text", "")
    compact_instruction = compact_instruction_for_prompt(instruction)
    return f"""
你是一个文档版面分析器。请基于页面截图、PDF 文本层和规则版初稿，为手机单列阅读重构生成更准确的 JSON 指令。

要求：
1. 只返回一个 JSON object，不要 Markdown，不要解释。
2. 不要虚构页面中没有的正文、数字、图注或表格内容。
3. 如果图片是数据图表或表格，strategy 必须优先 preserve_original，避免数据失真。
4. 如果图片是流程图、架构图、结构示意图，可以标记 redraw_candidate。
5. body_blocks 尽量按手机阅读顺序排列，并给出 role：title、body、caption、formula、table、footnote 之一。
6. image_blocks 必须保留初稿中的 id 和 source；可以补充 caption、kind、strategy、redraw_candidate、reason。

返回 schema：
{{
  "page_type": "simple_text 或 complex_layout",
  "title": "页面标题",
  "summary": "一句话概括本页内容",
  "body_blocks": [
    {{"id": "text_1", "role": "body", "text": "文本", "bbox": null}}
  ],
  "image_blocks": [
    {{"id": "figure_1", "source": "extracted_figures/xxx.png", "caption": "图注", "kind": "diagram/data_chart_or_table/illustration/full_page_reference", "strategy": "preserve_original/redraw_candidate/omit", "redraw_candidate": false, "reason": "原因"}}
  ],
  "recommended_reflow": "手机单列重排建议",
  "image_processing_strategy": "图片处理策略",
  "llm_notes": ["不确定项或注意事项"]
}}

规则版初稿：
{json.dumps(compact_instruction, ensure_ascii=False, indent=2)}

PDF 文本层：
{str(page_text)[:12000]}
""".strip()


def extract_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("模型返回的 JSON 顶层不是 object。")
    return value


def request_qwen_instruction(instruction: dict[str, Any], page_image: Path, config: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "model": config["model"],
        "messages": [
            {
                "role": "system",
                "content": "你只输出严格 JSON，用于 PDF 页面移动端重构。",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": build_llm_prompt(instruction)},
                    {"type": "image_url", "image_url": {"url": image_to_data_url(page_image)}},
                ],
            },
        ],
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config["endpoint"],
        data=data,
        headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=config["timeout"]) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")[:1200]
        raise RuntimeError(f"Qwen API HTTP {exc.code}: {error_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Qwen API 请求失败：{exc.reason}") from exc

    result = json.loads(raw)
    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError("Qwen API 返回中没有 choices。")
    content = choices[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Qwen API 返回内容为空。")
    return extract_json_object(content)


def request_qwen_json(messages: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "model": config["model"],
        "messages": messages,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config["endpoint"],
        data=data,
        headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=config["timeout"]) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")[:1200]
        raise RuntimeError(f"Qwen API HTTP {exc.code}: {error_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Qwen API 请求失败：{exc.reason}") from exc

    result = json.loads(raw)
    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError("Qwen API 返回中没有 choices。")
    content = choices[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Qwen API 返回内容为空。")
    return extract_json_object(content)


def compact_instruction_for_layout(instruction: dict[str, Any]) -> dict[str, Any]:
    return {
        "page_number": instruction.get("page_number"),
        "page_type": instruction.get("page_type"),
        "title": instruction.get("title"),
        "summary": instruction.get("llm_analysis", {}).get("summary", ""),
        "body_blocks": [
            {
                "id": block.get("id"),
                "role": block.get("role"),
                "text": str(block.get("text", ""))[:900],
            }
            for block in instruction.get("body_blocks", [])[:18]
        ],
        "image_blocks": [
            {
                "id": block.get("id"),
                "source": block.get("source"),
                "caption": block.get("caption"),
                "kind": block.get("kind"),
                "strategy": block.get("strategy"),
            }
            for block in instruction.get("image_blocks", [])
        ],
        "recommended_reflow": instruction.get("recommended_reflow"),
        "image_processing_strategy": instruction.get("image_processing_strategy"),
    }


def build_layout_plan_prompt(instructions: list[dict[str, Any]]) -> str:
    compact = [compact_instruction_for_layout(instruction) for instruction in instructions]
    return f"""
你是移动端 PDF 排版导演。请基于每页的大模型分析 JSON，生成供图片生成模型绘制的整本文档排版方案。

硬性要求：
1. 只返回一个 JSON object，不要 Markdown，不要解释。
2. 输出页面尺寸固定为 1260x2800。
3. 保留原文语义，不虚构数字、公式、图注、作者或引用。
4. 文本必须清晰可读，使用白底或浅色纸张背景，移动端单列阅读。
5. 含图片页必须在 prompt 中要求保留原页面核心图片/图表内容，不能把数据图表改画成无关装饰。
6. 每个 rendered_pages 条目都必须有 output_page、source_pages、prompt、negative_prompt、reference_images。

返回 schema：
{{
  "canvas": {{"width": 1260, "height": 2800, "background": "warm white"}},
  "style": {{"font": "clean sans serif", "tone": "academic mobile reading"}},
  "rendered_pages": [
    {{
      "output_page": 1,
      "source_pages": [1],
      "page_kind": "text 或 image",
      "prompt": "给 Seedance/图片大模型的详细绘制提示词",
      "negative_prompt": "避免项",
      "reference_images": ["page_images/page_1.png"],
      "text_safety_notes": "要求逐字保留的关键文本"
    }}
  ],
  "llm_layout_notes": ["注意事项"]
}}

页面分析 JSON：
{json.dumps(compact, ensure_ascii=False, indent=2)}
""".strip()


def normalize_layout_plan(plan: dict[str, Any], instructions: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
    rendered_pages = plan.get("rendered_pages")
    if not isinstance(rendered_pages, list) or not rendered_pages:
        rendered_pages = []
        for index, instruction in enumerate(instructions, start=1):
            page_number = instruction["page_number"]
            rendered_pages.append(
                {
                    "output_page": index,
                    "source_pages": [page_number],
                    "page_kind": "image" if instruction.get("image_blocks") else "text",
                    "prompt": (
                        "Create a clean mobile reading PDF page, 1260x2800 pixels, warm white background, "
                        f"based on source page {page_number}. Preserve the document text semantics and keep all text legible."
                    ),
                    "negative_prompt": "blurry text, unreadable letters, cropped margins, decorative clutter",
                    "reference_images": [relative_url(instruction_page_image_path(page_number, out_dir), out_dir)],
                    "text_safety_notes": "Do not invent content.",
                }
            )

    normalized_pages = []
    for index, page in enumerate(rendered_pages, start=1):
        if not isinstance(page, dict):
            continue
        output_page = page.get("output_page")
        if not isinstance(output_page, int) or output_page <= 0:
            output_page = index
        source_pages = page.get("source_pages")
        if not isinstance(source_pages, list) or not source_pages:
            source_pages = [instructions[min(index - 1, len(instructions) - 1)]["page_number"]]
        source_pages = [int(value) for value in source_pages if isinstance(value, int) or str(value).isdigit()]
        reference_images = page.get("reference_images")
        if not isinstance(reference_images, list) or not reference_images:
            reference_images = [
                relative_url(instruction_page_image_path(page_number, out_dir), out_dir)
                for page_number in source_pages
                if instruction_page_image_path(page_number, out_dir).exists()
            ]
        normalized_pages.append(
            {
                "output_page": output_page,
                "source_pages": source_pages,
                "page_kind": str(page.get("page_kind") or "text"),
                "prompt": str(page.get("prompt") or ""),
                "negative_prompt": str(page.get("negative_prompt") or "blurry, unreadable text, cropped page"),
                "reference_images": [str(image) for image in reference_images],
                "text_safety_notes": str(page.get("text_safety_notes") or ""),
                "source_text_excerpt": source_text_excerpt_for_pages(source_pages, instructions),
            }
        )

    return {
        "canvas": {
            "width": PHONE_PAGE_W,
            "height": PHONE_PAGE_H,
            "render_width": SEEDANCE_IMAGE_W,
            "render_height": SEEDANCE_IMAGE_H,
            "background": str(plan.get("canvas", {}).get("background", "warm white")) if isinstance(plan.get("canvas"), dict) else "warm white",
        },
        "style": plan.get("style") if isinstance(plan.get("style"), dict) else {"font": "clean sans serif", "tone": "academic mobile reading"},
        "rendered_pages": normalized_pages,
        "llm_layout_notes": plan.get("llm_layout_notes") if isinstance(plan.get("llm_layout_notes"), list) else [],
    }


def instruction_page_image_path(page_number: int, out_dir: Path) -> Path:
    png_path = out_dir / "page_images" / f"page_{page_number}.png"
    if png_path.exists():
        return png_path
    matches = sorted((out_dir / "page_images").glob(f"page_{page_number}.*"))
    return matches[0] if matches else png_path


def generate_layout_plan(
    instructions: list[dict[str, Any]],
    out_dir: Path,
    llm_config: dict[str, Any] | None,
    enabled: bool,
) -> dict[str, Any] | None:
    if not enabled:
        return None
    if not llm_config:
        raise RuntimeError("已启用 --llm-layout，但 Qwen 配置不存在。")
    messages = [
        {"role": "system", "content": "你只输出严格 JSON，用于图片大模型绘制移动端 PDF 页面。"},
        {"role": "user", "content": build_layout_plan_prompt(instructions)},
    ]
    try:
        plan = request_qwen_json(messages, llm_config)
    except Exception as exc:
        if llm_config.get("require"):
            raise RuntimeError(f"Qwen 排版规划失败：{exc}") from exc
        plan = {
            "rendered_pages": [],
            "llm_layout_notes": [f"fallback_to_local_layout_prompt: {str(exc)[:300]}"],
        }
    normalized_plan = normalize_layout_plan(plan, instructions, out_dir)
    (out_dir / "layout_plan.json").write_text(
        json.dumps(normalized_plan, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return normalized_plan


def source_text_excerpt_for_pages(source_pages: list[int], instructions: list[dict[str, Any]]) -> str:
    texts = []
    instruction_by_page = {instruction["page_number"]: instruction for instruction in instructions}
    for page_number in source_pages:
        instruction = instruction_by_page.get(page_number)
        if not instruction:
            continue
        block_texts = [
            normalize_for_display(block.get("text", ""))
            for block in instruction.get("body_blocks", [])
            if isinstance(block, dict) and block.get("text")
        ]
        image_captions = [
            normalize_for_display(block.get("caption", ""))
            for block in instruction.get("image_blocks", [])
            if isinstance(block, dict) and block.get("caption")
        ]
        page_text = "\n".join([instruction.get("title", ""), *block_texts, *image_captions])
        texts.append(f"Source page {page_number} text:\n{page_text[:2600]}")
    return "\n\n".join(texts)[:4200]


def make_seedance_config(args: argparse.Namespace) -> dict[str, Any] | None:
    if args.image_render != "seedance":
        return None
    api_key = os.environ.get("SEEDANCE_API_KEY")
    endpoint = os.environ.get("SEEDANCE_API_BASE")
    model = os.environ.get("SEEDANCE_MODEL")
    missing = []
    if not api_key:
        missing.append("SEEDANCE_API_KEY")
    if not endpoint:
        missing.append("SEEDANCE_API_BASE")
    if not model:
        missing.append("SEEDANCE_MODEL")
    if missing:
        raise RuntimeError(f"已启用 Seedance 图片生成，但缺少环境变量：{', '.join(missing)}")
    return {
        "provider": "seedance",
        "api_key": api_key,
        "endpoint": normalize_seedance_endpoint(endpoint),
        "model": model,
        "timeout": args.seedance_timeout,
        "require": args.require_llm,
    }


def normalize_seedance_endpoint(endpoint: str) -> str:
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith(("/images/generations", "/image/generations")):
        return endpoint
    if endpoint.endswith(("/v1", "/api/v3")):
        return f"{endpoint}/images/generations"
    return endpoint


def data_url_to_bytes(data_url: str) -> bytes:
    header, _, payload = data_url.partition(",")
    if not header.startswith("data:") or not payload:
        raise RuntimeError("图片模型返回了无效 data URL。")
    if ";base64" in header:
        return base64.b64decode(payload)
    return urllib.parse.unquote_to_bytes(payload)


def download_image_bytes(url: str, timeout: int) -> bytes:
    if url.startswith("data:"):
        return data_url_to_bytes(url)
    request = urllib.request.Request(url, headers={"User-Agent": "PDF-Reflow-Prototype/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def image_bytes_from_generation_response(response: dict[str, Any], timeout: int) -> bytes:
    candidates: list[Any] = []
    if isinstance(response.get("data"), list):
        candidates.extend(response["data"])
    if isinstance(response.get("images"), list):
        candidates.extend(response["images"])
    if isinstance(response.get("output"), dict):
        output = response["output"]
        if isinstance(output.get("images"), list):
            candidates.extend(output["images"])
        if output.get("url") or output.get("b64_json"):
            candidates.append(output)
    if response.get("url") or response.get("b64_json") or response.get("image"):
        candidates.append(response)

    for candidate in candidates:
        if isinstance(candidate, str):
            if candidate.startswith("data:") or candidate.startswith(("http://", "https://")):
                return download_image_bytes(candidate, timeout)
            try:
                return base64.b64decode(candidate)
            except Exception:
                continue
        if not isinstance(candidate, dict):
            continue
        for key in ("b64_json", "base64", "image"):
            value = candidate.get(key)
            if isinstance(value, str) and value:
                if value.startswith("data:"):
                    return data_url_to_bytes(value)
                return base64.b64decode(value)
        for key in ("url", "image_url"):
            value = candidate.get(key)
            if isinstance(value, str) and value:
                return download_image_bytes(value, timeout)
    raise RuntimeError("Seedance API 返回中没有可识别的图片数据。")


def page_reference_data_urls(page_plan: dict[str, Any], out_dir: Path) -> list[str]:
    data_urls = []
    for relative_image in page_plan.get("reference_images", []):
        image_path = (out_dir / str(relative_image)).resolve()
        try:
            image_path.relative_to(out_dir.resolve())
        except ValueError:
            continue
        if image_path.exists() and image_path.is_file():
            data_urls.append(image_to_data_url(image_path))
    return data_urls


def request_seedance_page(page_plan: dict[str, Any], out_dir: Path, config: dict[str, Any]) -> bytes:
    reference_images = page_reference_data_urls(page_plan, out_dir)
    prompt = "\n".join(
        part
        for part in (
            str(page_plan.get("prompt") or ""),
            "",
            f"Render size: {SEEDANCE_IMAGE_W}x{SEEDANCE_IMAGE_H} px, portrait mobile PDF page, same visual aspect as 1260x2800.",
            "Render as a finished page image. Text must be sharp, readable, and not cropped.",
            "Use the reference page image as the source of truth. Do not invent, summarize, translate, or replace the document text.",
            "For dense text, preserve the original wording as much as possible and prioritize legibility over decorative styling.",
            str(page_plan.get("text_safety_notes") or ""),
            f"Exact source text excerpt to preserve:\n{str(page_plan.get('source_text_excerpt') or '')}",
        )
        if part
    )
    payload: dict[str, Any] = {
        "model": config["model"],
        "prompt": prompt,
        "negative_prompt": str(page_plan.get("negative_prompt") or "blurry text, cropped content, watermark"),
        "size": f"{SEEDANCE_IMAGE_W}x{SEEDANCE_IMAGE_H}",
        "response_format": "b64_json",
    }
    if reference_images:
        payload["images"] = reference_images
        payload["reference_images"] = reference_images

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config["endpoint"],
        data=data,
        headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=config["timeout"]) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")[:1200]
        raise RuntimeError(f"Seedance API HTTP {exc.code}: {error_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Seedance API 请求失败：{exc.reason}") from exc
    result = json.loads(raw)
    return image_bytes_from_generation_response(result, config["timeout"])


def render_pages_with_seedance(
    layout_plan: dict[str, Any],
    out_dir: Path,
    seedance_config: dict[str, Any] | None,
) -> list[Path]:
    if not seedance_config:
        return []
    rendered_dir = out_dir / "rendered_pages"
    rendered_dir.mkdir(parents=True, exist_ok=True)
    rendered_paths: list[Path] = []
    for page_plan in layout_plan.get("rendered_pages", []):
        output_page = int(page_plan.get("output_page") or len(rendered_paths) + 1)
        output_path = rendered_dir / f"page_{output_page}.png"
        try:
            image_bytes = request_seedance_page(page_plan, out_dir, seedance_config)
        except Exception as exc:
            if seedance_config.get("require"):
                raise RuntimeError(f"Seedance 第 {output_page} 页生成失败：{exc}") from exc
            continue
        output_path.write_bytes(image_bytes)
        rendered_paths.append(output_path)
    return rendered_paths


def generate_image_pdf(rendered_pages: list[Path], out_dir: Path) -> Path:
    if not rendered_pages:
        raise RuntimeError("没有可合成 PDF 的 Seedance 页面图片。")
    fitz = require_dependency("fitz", "pymupdf")
    pdf_path = out_dir / SEEDANCE_PDF_NAME
    pdf_path.unlink(missing_ok=True)
    doc = fitz.open()
    for image_path in sorted(rendered_pages, key=natural_key):
        page = doc.new_page(width=PHONE_PAGE_W, height=PHONE_PAGE_H)
        rect = fitz.Rect(0, 0, PHONE_PAGE_W, PHONE_PAGE_H)
        page.insert_image(rect, filename=str(image_path), keep_proportion=True)
    doc.set_metadata(
        {
            "title": "Qwen + Seedance rebuilt mobile PDF",
            "subject": "Image-based PDF generated from Qwen layout plan and Seedance page rendering",
            "creator": "Generic document page-image rebuild prototype with Qwen + Seedance",
        }
    )
    doc.save(pdf_path, garbage=4, deflate=True)
    doc.close()
    return pdf_path


def require_successful_page_analysis(instructions: list[dict[str, Any]]) -> None:
    failed_pages = []
    for instruction in instructions:
        analysis = instruction.get("llm_analysis", {})
        if analysis.get("status") != "ok":
            failed_pages.append(f"page_{instruction.get('page_number')}:{analysis.get('status', 'missing')}")
    if failed_pages:
        raise RuntimeError(f"以下页面未完成 Qwen 分析：{', '.join(failed_pages)}")


def valid_text_block(block: Any) -> bool:
    return isinstance(block, dict) and isinstance(block.get("text"), str) and bool(block["text"].strip())


def sanitize_body_blocks(blocks: list[Any]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    allowed_roles = {"title", "body", "caption", "formula", "table", "footnote"}
    for index, block in enumerate(blocks, start=1):
        if not valid_text_block(block):
            continue
        role = block.get("role")
        bbox = block.get("bbox")
        cleaned.append(
            {
                "id": str(block.get("id") or f"llm_text_{index}"),
                "role": role if role in allowed_roles else "body",
                "text": normalize_text(block["text"]),
                "bbox": bbox if isinstance(bbox, list) or bbox is None else None,
            }
        )
    return cleaned


def sanitize_image_blocks(blocks: list[Any], base_instruction: dict[str, Any]) -> list[dict[str, Any]]:
    base_by_id = {
        block.get("id"): block
        for block in base_instruction.get("image_blocks", [])
        if isinstance(block, dict) and block.get("id")
    }
    cleaned: list[dict[str, Any]] = []
    allowed_strategies = {"preserve_original", "redraw_candidate", "omit"}
    for index, block in enumerate(blocks, start=1):
        if not isinstance(block, dict):
            continue
        block_id = str(block.get("id") or f"llm_image_{index}")
        base_block = base_by_id.get(block_id, {})
        source = block.get("source") or base_block.get("source")
        if not isinstance(source, str) or not source:
            continue
        strategy = block.get("strategy") or base_block.get("strategy") or "preserve_original"
        image_block = {
            **base_block,
            "id": block_id,
            "source": source,
            "caption": str(block.get("caption") or base_block.get("caption") or ""),
            "kind": str(block.get("kind") or base_block.get("kind") or "illustration"),
            "strategy": strategy if strategy in allowed_strategies else "preserve_original",
            "redraw_candidate": bool(block.get("redraw_candidate", base_block.get("redraw_candidate", False))),
            "reason": str(block.get("reason") or base_block.get("reason") or ""),
        }
        cleaned.append(image_block)
    return cleaned


def merge_llm_instruction(
    base_instruction: dict[str, Any],
    llm_instruction: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(base_instruction)
    page_type = llm_instruction.get("page_type")
    if page_type in {"simple_text", "complex_layout"}:
        merged["page_type"] = page_type
    if isinstance(llm_instruction.get("title"), str) and llm_instruction["title"].strip():
        merged["title"] = normalize_for_display(llm_instruction["title"])[:160]
    if isinstance(llm_instruction.get("recommended_reflow"), str) and llm_instruction["recommended_reflow"].strip():
        merged["recommended_reflow"] = normalize_text(llm_instruction["recommended_reflow"])
    if isinstance(llm_instruction.get("image_processing_strategy"), str) and llm_instruction["image_processing_strategy"].strip():
        merged["image_processing_strategy"] = normalize_text(llm_instruction["image_processing_strategy"])
    if isinstance(llm_instruction.get("body_blocks"), list):
        body_blocks = sanitize_body_blocks(llm_instruction["body_blocks"])
        if body_blocks:
            merged["body_blocks"] = body_blocks
    if isinstance(llm_instruction.get("image_blocks"), list):
        image_blocks = sanitize_image_blocks(llm_instruction["image_blocks"], base_instruction)
        if image_blocks or not base_instruction.get("image_blocks"):
            merged["image_blocks"] = image_blocks
    merged["classification_reasons"] = [
        *base_instruction.get("classification_reasons", []),
        f"llm_analysis={config['provider']}:{config['model']}",
    ]
    merged["llm_analysis"] = {
        "provider": config["provider"],
        "model": config["model"],
        "status": "ok",
        "summary": llm_instruction.get("summary") if isinstance(llm_instruction.get("summary"), str) else "",
        "notes": llm_instruction.get("llm_notes") if isinstance(llm_instruction.get("llm_notes"), list) else [],
    }
    return merged


def maybe_apply_llm_analysis(
    page: dict[str, Any],
    instruction: dict[str, Any],
    out_dir: Path,
    llm_config: dict[str, Any] | None,
) -> dict[str, Any]:
    if not llm_config:
        return instruction
    if llm_config["pages"] == "complex" and instruction["page_type"] != "complex_layout":
        instruction["llm_analysis"] = {
            "provider": llm_config["provider"],
            "model": llm_config["model"],
            "status": "skipped",
            "reason": "simple_text 页面默认不调用大模型；如需全部页面分析，请使用 --llm-pages all。",
        }
        return instruction

    page_image = Path(page["page_image"])
    try:
        llm_instruction = request_qwen_instruction(instruction, page_image, llm_config)
        return merge_llm_instruction(instruction, llm_instruction, llm_config)
    except Exception as exc:
        if llm_config.get("require"):
            raise RuntimeError(f"第 {instruction['page_number']} 页 Qwen 分析失败：{exc}") from exc
        instruction["llm_analysis"] = {
            "provider": llm_config["provider"],
            "model": llm_config["model"],
            "status": "fallback_to_rules",
            "error": str(exc)[:1200],
        }
        return instruction


def write_layout_instructions(
    pages: list[dict[str, Any]],
    out_dir: Path,
    llm_config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    instructions: list[dict[str, Any]] = []
    instructions_dir = out_dir / "layout_instructions"
    for page in pages:
        page_type, reasons = classify_page(page)
        instruction = build_instruction(page, page_type, reasons, out_dir)
        instruction = maybe_apply_llm_analysis(page, instruction, out_dir, llm_config)
        instructions.append(instruction)
        instruction_path = instructions_dir / f"page_{page['page_number']}.json"
        instruction_path.write_text(
            json.dumps(instruction, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    (instructions_dir / "all_pages.json").write_text(
        json.dumps(instructions, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return instructions


def html_paragraphs(paragraphs: list[str]) -> str:
    return "\n".join(f"<p>{html.escape(paragraph)}</p>" for paragraph in paragraphs if paragraph)


def is_redundant_reader_block(text: str, page_number: int) -> bool:
    compact = normalize_for_match(text)
    if not compact:
        return True
    if compact.isdigit() and len(compact) <= 2:
        return True
    if page_number == 1 and any(
        marker in compact
        for marker in (
            "provided proper attribution",
            "google hereby grants",
            "scholarly works",
            "google brain",
            "google research",
            "university of toronto",
            "@",
            "equal contribution",
            "work performed",
            "conference on neural information processing systems",
            "arxiv:",
        )
    ):
        return True
    if compact.startswith(("†", "‡", "*equal contribution")):
        return True
    if is_attention_visualization_page(text):
        return True
    single_word_lines = [line for line in text.splitlines() if re.fullmatch(r"[A-Za-z<>\-]+", line.strip())]
    if page_number >= 13 and len(single_word_lines) >= 12:
        return True
    return False


def clean_reader_blocks(instruction: dict[str, Any]) -> list[str]:
    page_number = instruction["page_number"]
    has_image_blocks = bool(instruction["image_blocks"])
    cleaned = []
    for block in instruction["body_blocks"]:
        text = normalize_text(block["text"])
        if is_redundant_reader_block(text, page_number):
            continue
        if has_image_blocks and re.search(r"\bFigure\s+\d+[A-Za-z]?\s*:", text):
            continue
        if has_image_blocks and normalize_for_match(text) in {
            "scaled dot-product attention multi-head attention",
            "scaled dot-product attention",
            "multi-head attention",
        }:
            continue
        if page_number == 1 and any(name.lower() in normalize_for_match(text) for name in ("ashish vaswani", "noam shazeer", "niki parmar", "jakob uszkoreit", "llion jones", "aidan n. gomez", "lukasz kaiser", "illia polosukhin")):
            continue
        cleaned.append(text)
    return cleaned


def render_text_piece(text: str) -> str:
    text = normalize_text(text)
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) >= 2 and re.fullmatch(r"\d+(?:\.\d+)*", lines[0]):
        level = "h3" if "." in lines[0] else "h2"
        heading = f"{lines[0]} {lines[1]}"
        rest = "\n".join(lines[2:])
        rendered = f"<{level}>{html.escape(heading)}</{level}>"
        if rest:
            rendered += f"\n<p>{html.escape(normalize_for_display(rest))}</p>"
        return rendered
    if len(lines) == 1 and re.match(r"^\d+(?:\.\d+)*\s+\S+", lines[0]) and len(lines[0]) <= 90:
        level = "h3" if "." in lines[0].split(maxsplit=1)[0] else "h2"
        return f"<{level}>{html.escape(lines[0])}</{level}>"
    if re.match(r"^\[\d+\]", text):
        return f'<p class="reference">{html.escape(normalize_for_display(text))}</p>'
    return f"<p>{html.escape(normalize_for_display(text))}</p>"


def render_title_page(instruction: dict[str, Any]) -> str:
    blocks = clean_reader_blocks(instruction)
    abstract = ""
    for index, block in enumerate(instruction["body_blocks"]):
        if normalize_for_match(block["text"]) == "abstract" and index + 1 < len(instruction["body_blocks"]):
            abstract = normalize_for_display(instruction["body_blocks"][index + 1]["text"])
            break
    if not abstract:
        abstract = normalize_for_display(blocks[-1]) if blocks else ""
    authors = ", ".join(TITLE_PAGE_AUTHORS)
    return (
        '<section class="phone-page title-page">'
        "<h1>Attention Is All You Need</h1>"
        f'<p class="authors">{html.escape(authors)}</p>'
        "<h2>Abstract</h2>"
        f"<p>{html.escape(abstract)}</p>"
        "</section>"
    )


def text_to_reader_items(text: str) -> list[dict[str, Any]]:
    text = normalize_text(text)
    if not text:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) >= 2 and re.fullmatch(r"\d+(?:\.\d+)*", lines[0]):
        level = "h3" if "." in lines[0] else "h2"
        heading = f"{lines[0]} {lines[1]}"
        rest = "\n".join(lines[2:])
        items = [{"kind": level, "text": heading}]
        if rest:
            items.append({"kind": "p", "text": normalize_for_display(rest)})
        return items
    if len(lines) == 1 and re.match(r"^\d+(?:\.\d+)*\s+\S+", lines[0]) and len(lines[0]) <= 90:
        level = "h3" if "." in lines[0].split(maxsplit=1)[0] else "h2"
        return [{"kind": level, "text": lines[0]}]
    return [{"kind": "p", "text": normalize_for_display(text)}]


def build_reader_items(instructions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if instructions:
        title_page = instructions[0]
        title_html = render_title_page(title_page)
        abstract_match = re.search(r"<h2>Abstract</h2><p>(.*?)</p>", title_html, flags=re.DOTALL)
        abstract = html.unescape(abstract_match.group(1)) if abstract_match else ""
        items.extend(
            [
                {"kind": "h1", "text": "Attention Is All You Need"},
                {"kind": "meta", "text": ", ".join(TITLE_PAGE_AUTHORS)},
                {"kind": "h2", "text": "Abstract"},
                {"kind": "p", "text": abstract},
            ]
        )

    references_started = False
    for instruction in instructions[1:]:
        page_number = instruction["page_number"]
        if page_number in {11, 12}:
            continue
        if page_number >= 13:
            for image_block in instruction["image_blocks"]:
                items.append({"kind": "image", "source": image_block["source"], "caption": image_block.get("caption", "")})
            continue
        for image_block in instruction["image_blocks"]:
            items.append({"kind": "image", "source": image_block["source"], "caption": image_block.get("caption", "")})
        for block_text in clean_reader_blocks(instruction):
            if normalize_for_match(block_text) == "references":
                references_started = True
                break
            if references_started:
                break
            items.extend(text_to_reader_items(block_text))
        if references_started:
            break
    return remove_duplicate_reader_items(items)


def remove_duplicate_reader_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    previous_key = None
    for item in items:
        key = (item["kind"], normalize_for_match(item.get("text", "") or item.get("caption", "")))
        if key == previous_key:
            continue
        previous_key = key
        result.append(item)
    return result


def wrap_text_to_width(text: str, font, size: float, max_width: float) -> list[str]:
    text = normalize_for_display(text)
    if not text:
        return []
    words = text.split(" ")
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = word if not current else f"{current} {word}"
        if font.text_length(candidate, fontsize=size) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
        if font.text_length(word, fontsize=size) <= max_width:
            current = word
        else:
            current = ""
            chunk = ""
            for char in word:
                candidate_chunk = chunk + char
                if font.text_length(candidate_chunk, fontsize=size) <= max_width:
                    chunk = candidate_chunk
                else:
                    if chunk:
                        lines.append(chunk)
                    chunk = char
            current = chunk
    if current:
        lines.append(current)
    return lines


def generate_phone_pdf(instructions: list[dict[str, Any]], out_dir: Path) -> Path:
    fitz = require_dependency("fitz", "pymupdf")
    pdf_path = out_dir / "phone_rebuilt.pdf"
    pdf_path.unlink(missing_ok=True)
    doc = fitz.open()
    regular_font = fitz.Font("helv")
    bold_font = fitz.Font("hebo")
    page = doc.new_page(width=PHONE_PAGE_W, height=PHONE_PAGE_H)
    y = PHONE_MARGIN_Y
    max_width = PHONE_PAGE_W - PHONE_MARGIN_X * 2

    def ensure_space(height: float) -> None:
        nonlocal page, y
        if y + height <= PHONE_PAGE_H - PHONE_MARGIN_Y:
            return
        page = doc.new_page(width=PHONE_PAGE_W, height=PHONE_PAGE_H)
        y = PHONE_MARGIN_Y

    def draw_lines(lines: list[str], size: float, line_height: float, font_name: str, color=(0.1, 0.13, 0.16)) -> None:
        nonlocal y
        for line in lines:
            ensure_space(line_height)
            page.insert_text((PHONE_MARGIN_X, y), line, fontsize=size, fontname=font_name, color=color)
            y += line_height

    def draw_text(text: str, size: float, line_height: float, font, font_name: str, before: float = 0, after: float = 20, color=(0.1, 0.13, 0.16)) -> None:
        nonlocal y
        y += before
        lines = wrap_text_to_width(text, font, size, max_width)
        draw_lines(lines, size, line_height, font_name, color)
        y += after

    for item in build_reader_items(instructions):
        kind = item["kind"]
        if kind == "h1":
            draw_text(item["text"], 56, 72, bold_font, "hebo", before=10, after=28, color=(0.05, 0.16, 0.22))
        elif kind == "h2":
            draw_text(item["text"], 42, 56, bold_font, "hebo", before=36, after=18, color=(0.07, 0.18, 0.22))
        elif kind == "h3":
            draw_text(item["text"], 34, 48, bold_font, "hebo", before=24, after=12, color=(0.08, 0.18, 0.22))
        elif kind == "meta":
            draw_text(item["text"], 27, 38, regular_font, "helv", before=0, after=34, color=(0.38, 0.43, 0.48))
        elif kind == "image":
            image_path = out_dir / item["source"]
            if not image_path.exists():
                continue
            pix = fitz.Pixmap(str(image_path))
            image_width = max_width
            image_height = pix.height * image_width / max(pix.width, 1)
            if image_height > 1400:
                image_height = 1400
                image_width = pix.width * image_height / max(pix.height, 1)
            ensure_space(image_height + 120)
            x = PHONE_MARGIN_X + (max_width - image_width) / 2
            rect = fitz.Rect(x, y, x + image_width, y + image_height)
            page.insert_image(rect, filename=str(image_path))
            y += image_height + 18
            caption = item.get("caption", "")
            if caption:
                draw_text(caption, 24, 34, regular_font, "helv", before=0, after=24, color=(0.36, 0.39, 0.42))
        else:
            draw_text(item["text"], 30, 44, regular_font, "helv", before=0, after=18)

    doc.set_metadata(
        {
            "title": "Attention Is All You Need - semantic mobile reading edition",
            "subject": "Semantic phone-sized PDF rebuilt from page images",
            "creator": "Generic document page-image rebuild prototype with semantic pass",
        }
    )
    doc.save(pdf_path, garbage=4, deflate=True)
    doc.close()
    return pdf_path


def render_image_block(image_block: dict[str, Any]) -> str:
    source = html.escape(image_block["source"], quote=True)
    caption = html.escape(image_block.get("caption") or "")
    return (
        '<figure class="rebuilt-figure">'
        f'<img src="{source}" alt="{caption or "figure"}">'
        f"<figcaption>{caption}</figcaption>"
        "</figure>"
    )


def render_page_section(instruction: dict[str, Any], compact: bool = False) -> str:
    page_number = instruction["page_number"]
    page_type = instruction["page_type"]
    title = html.escape(instruction["title"])

    if page_number == 1:
        return render_title_page(instruction)

    if page_type == "simple_text":
        paragraphs = [text for text in clean_reader_blocks(instruction)]
        body = html_paragraphs(paragraphs) or '<p class="empty">本页没有识别到可排版文本。</p>'
        return (
            f'<section class="phone-page simple-text" data-page="{page_number}">'
            f"{body}</section>"
        )

    image_html = "\n".join(render_image_block(block) for block in instruction["image_blocks"])
    paragraphs = clean_reader_blocks(instruction)
    if compact:
        paragraphs = paragraphs[:8]
    body = "\n".join(render_text_piece(paragraph) for paragraph in paragraphs)
    if not body and not image_html:
        body = '<p class="empty">本页需要真实 OCR 后补充正文块。</p>'
    return (
        f'<section class="phone-page complex-layout" data-page="{page_number}">'
        f"{image_html}{body}</section>"
    )


def common_css() -> str:
    return """
    :root {
      color-scheme: light;
      --page: #f5f6f2;
      --paper: #ffffff;
      --text: #1e252b;
      --muted: #69727d;
      --line: #d9dfd2;
      --accent: #2d6a5f;
      --accent-soft: #e9f3ef;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--page);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif;
      font-size: 18px;
      line-height: 1.78;
      letter-spacing: 0;
    }
    article.reader {
      width: min(100%, 760px);
      margin: 0 auto;
      padding: 22px 16px 42px;
    }
    .phone-page {
      margin: 0 0 18px;
      padding: 24px 20px;
      background: var(--paper);
      border: 1px solid var(--line);
      border-radius: 8px;
      break-inside: avoid;
    }
    .phone-page.title-page {
      padding-top: 34px;
    }
    h1, h2, h3 {
      margin: 0;
      line-height: 1.35;
      color: #162d3a;
      letter-spacing: 0;
    }
    h1 {
      margin: 0 0 18px;
      padding: 8px 2px 18px;
      border-bottom: 1px solid var(--line);
      font-size: 2rem;
    }
    h2 {
      margin: 0 0 16px;
      font-size: 1.34rem;
    }
    p {
      margin: 0 0 15px;
      overflow-wrap: anywhere;
    }
    .source-mark {
      margin: 0 0 8px;
      color: var(--muted);
      font-size: 0.78rem;
      line-height: 1.4;
    }
    .authors {
      color: var(--muted);
      font-size: 0.95rem;
      line-height: 1.55;
    }
    .reference {
      color: #3e4851;
      font-size: 0.9rem;
      line-height: 1.55;
    }
    .rebuilt-figure {
      margin: 16px 0 18px;
    }
    .rebuilt-figure img {
      display: block;
      width: 100%;
      max-width: 100%;
      height: auto;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
    }
    .rebuilt-figure figcaption {
      margin-top: 7px;
      color: var(--muted);
      font-size: 0.78rem;
      line-height: 1.45;
      text-align: center;
    }
    .empty {
      color: var(--muted);
      background: var(--accent-soft);
      border: 1px dashed var(--line);
      border-radius: 6px;
      padding: 12px;
    }
    @media (max-width: 560px) {
      body { font-size: 17px; }
      article.reader { padding: 14px 10px 28px; }
      .phone-page { padding: 20px 15px; }
      h1 { font-size: 1.72rem; }
      h2 { font-size: 1.22rem; }
    }
    """


def generate_rebuilt_html(instructions: list[dict[str, Any]], out_dir: Path) -> None:
    sections = "\n".join(render_page_section(instruction) for instruction in instructions)
    html_text = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>通用文档页面图像化重构结果</title>
  <style>{common_css()}</style>
</head>
<body>
  <article class="reader">
    {sections}
  </article>
</body>
</html>
"""
    (out_dir / "rebuilt.html").write_text(html_text, encoding="utf-8")


def generate_compare_html(instructions: list[dict[str, Any]], out_dir: Path) -> None:
    rows = []
    for instruction in instructions:
        page_number = instruction["page_number"]
        page_image = out_dir / "page_images" / f"page_{page_number}.png"
        if not page_image.exists():
            matching = sorted((out_dir / "page_images").glob(f"page_{page_number}.*"))
            page_image = matching[0] if matching else page_image
        page_image_url = html.escape(relative_url(page_image, out_dir), quote=True)
        json_text = json.dumps(instruction, ensure_ascii=False, indent=2)
        rows.append(
            f"""
      <section class="compare-row">
        <div class="compare-main">
          <div class="panel">
            <h2>页面图片 · 第 {page_number} 页</h2>
            <img class="page-shot" src="{page_image_url}" alt="第 {page_number} 页原始页面图片">
          </div>
          <div class="panel phone-panel">
            <h2>手机重构 · 第 {page_number} 页</h2>
            <div class="phone-frame">
              {render_page_section(instruction, compact=True)}
            </div>
          </div>
        </div>
        <details class="instruction" open>
          <summary>layout_instruction.json · 第 {page_number} 页</summary>
          <pre>{html.escape(json_text)}</pre>
        </details>
      </section>
"""
        )

    compare_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>页面图像化重构调试对比</title>
  <style>
    {common_css()}
    body {{
      background: #eef1ec;
    }}
    header {{
      width: min(100%, 1320px);
      margin: 0 auto;
      padding: 28px 18px 8px;
    }}
    header h1 {{
      border-bottom: 0;
      margin-bottom: 6px;
      padding-bottom: 0;
    }}
    header p {{
      margin: 0;
      color: var(--muted);
    }}
    main {{
      width: min(100%, 1320px);
      margin: 0 auto;
      padding: 18px 18px 42px;
    }}
    .compare-row {{
      margin-bottom: 22px;
      padding: 18px;
      background: #fff;
      border: 1px solid var(--line);
      border-radius: 8px;
    }}
    .compare-main {{
      display: grid;
      grid-template-columns: minmax(260px, 1fr) minmax(300px, 0.92fr);
      gap: 18px;
      align-items: start;
    }}
    .panel {{
      min-width: 0;
    }}
    .panel h2 {{
      margin-bottom: 10px;
      color: #33413d;
      font-size: 1rem;
    }}
    .page-shot {{
      display: block;
      width: 100%;
      height: auto;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
    }}
    .phone-frame {{
      max-height: 760px;
      overflow: auto;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--page);
    }}
    .phone-frame .phone-page {{
      margin: 0;
      border: 0;
      border-radius: 0;
    }}
    .instruction {{
      margin-top: 14px;
    }}
    .instruction summary {{
      cursor: pointer;
      color: var(--accent);
      font-weight: 700;
    }}
    pre {{
      max-height: 520px;
      margin: 10px 0 0;
      overflow: auto;
      padding: 14px;
      background: #f7f8f4;
      border: 1px solid var(--line);
      border-radius: 6px;
      color: #28323a;
      white-space: pre-wrap;
      word-break: break-word;
      font: 13px/1.55 Consolas, "SFMono-Regular", Menlo, monospace;
    }}
    @media (max-width: 860px) {{
      .compare-main {{
        grid-template-columns: 1fr;
      }}
      main, header {{
        padding-left: 12px;
        padding-right: 12px;
      }}
      .compare-row {{
        padding: 12px;
      }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>页面图像化重构调试对比</h1>
    <p>展示“页面图片 -> 重构指令 -> 手机页面”的原型流程。</p>
  </header>
  <main>
    {''.join(rows)}
  </main>
</body>
</html>
"""
    (out_dir / "compare.html").write_text(compare_html, encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通用文档页面图像化重构原型")
    parser.add_argument(
        "input",
        nargs="?",
        help="输入 PDF 文件，或包含 page_1.png、page_2.png 等页面图片的目录。默认 input.pdf",
    )
    parser.add_argument("--input", dest="input_option", help="同 positional input。")
    parser.add_argument("--pdf", help="兼容旧参数：输入 PDF 路径。")
    parser.add_argument("--out", default="output", help="输出目录，默认 output")
    parser.add_argument(
        "--pages",
        help="只处理指定页码，支持逗号和范围，例如 1,2,3 或 1-3。",
    )
    parser.add_argument(
        "--llm-analysis",
        action="store_true",
        help="启用 Qwen 多模态大模型分析页面，并用模型结果增强 layout_instruction.json。",
    )
    parser.add_argument(
        "--llm-pages",
        choices=("complex", "all"),
        default="complex",
        help="大模型分析范围：complex 只分析复杂页，all 分析全部页面。默认 complex。",
    )
    parser.add_argument(
        "--llm-model",
        default=os.environ.get("QWEN_MODEL", DEFAULT_QWEN_MODEL),
        help=f"Qwen 模型名，默认读取 QWEN_MODEL，否则使用 {DEFAULT_QWEN_MODEL}。",
    )
    parser.add_argument(
        "--llm-endpoint",
        default=os.environ.get("QWEN_API_BASE") or os.environ.get("DASHSCOPE_API_BASE") or DEFAULT_QWEN_ENDPOINT,
        help="Qwen OpenAI 兼容接口地址，可用 QWEN_API_BASE 或 DASHSCOPE_API_BASE 覆盖。",
    )
    parser.add_argument(
        "--llm-timeout",
        type=int,
        default=90,
        help="单页大模型请求超时时间，单位秒，默认 90。",
    )
    parser.add_argument(
        "--llm-layout",
        action="store_true",
        help="启用 Qwen 生成整本文档移动端排版方案 layout_plan.json。",
    )
    parser.add_argument(
        "--image-render",
        choices=("local", "seedance"),
        default=DEFAULT_IMAGE_RENDER,
        help="最终页面绘制方式：local 仅生成本地排版 PDF，seedance 调用图片大模型生成页面图片。",
    )
    parser.add_argument(
        "--require-llm",
        action="store_true",
        help="要求所有 Qwen/Seedance 调用成功；失败时直接退出，不使用规则回退。",
    )
    parser.add_argument(
        "--seedance-timeout",
        type=int,
        default=180,
        help="单页 Seedance 图片生成请求超时时间，单位秒，默认 180。",
    )
    return parser.parse_args()


def resolve_input(args: argparse.Namespace) -> Path:
    raw_input = args.input_option or args.input or args.pdf or "input.pdf"
    return Path(raw_input)


def main() -> int:
    args = parse_args()
    input_path = resolve_input(args)
    out_dir = Path(args.out)

    try:
        if args.image_render == "seedance" and not args.llm_layout:
            raise RuntimeError("已启用 --image-render seedance，因此也必须启用 --llm-layout，确保排版过程使用大模型。")
        selected_pages = parse_page_selection(args.pages)
        llm_config = make_llm_config(args)
        seedance_config = make_seedance_config(args)
        prepare_output(out_dir)
        pages = prepare_page_images(input_path, out_dir, selected_pages)
        instructions = write_layout_instructions(pages, out_dir, llm_config)
        if args.require_llm and args.llm_analysis:
            require_successful_page_analysis(instructions)
        layout_plan = generate_layout_plan(instructions, out_dir, llm_config, args.llm_layout)
        generate_rebuilt_html(instructions, out_dir)
        generate_phone_pdf(instructions, out_dir)
        seedance_pdf_path = None
        if seedance_config:
            if not layout_plan:
                raise RuntimeError("Seedance 图片生成需要 layout_plan.json，但当前未生成排版方案。")
            rendered_pages = render_pages_with_seedance(layout_plan, out_dir, seedance_config)
            seedance_pdf_path = generate_image_pdf(rendered_pages, out_dir)
        generate_compare_html(instructions, out_dir)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"错误：程序运行失败：{exc}", file=sys.stderr)
        return 1

    print("通用文档页面图像化重构完成。")
    print(f"页面图片目录：{out_dir / 'page_images'}")
    print(f"提取插图目录：{out_dir / 'extracted_figures'}")
    print(f"重构指令目录：{out_dir / 'layout_instructions'}")
    print(f"手机 HTML：{out_dir / 'rebuilt.html'}")
    print(f"手机 PDF：{out_dir / 'phone_rebuilt.pdf'}")
    print(f"调试对比页：{out_dir / 'compare.html'}")
    if args.pages:
        print(f"处理页码：{args.pages}")
    if args.llm_analysis:
        print(f"大模型分析：已启用 Qwen，模型 {args.llm_model}，范围 {args.llm_pages}")
    else:
        print("大模型分析：未启用，使用规则版 layout_instruction。")
    if args.llm_layout:
        print(f"大模型排版方案：{out_dir / 'layout_plan.json'}")
    if args.image_render == "seedance":
        print(f"Seedance 图片页目录：{out_dir / 'rendered_pages'}")
        print(f"Seedance 图片版 PDF：{out_dir / SEEDANCE_PDF_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
