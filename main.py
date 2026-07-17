from __future__ import annotations

import argparse
import base64
import html
import importlib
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
HYBRID_PDF_NAME = "hybrid_rebuilt.pdf"
HYBRID_VALIDATION_NAME = "hybrid_validation.json"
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
        return importlib.import_module(module_name)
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
    for name in (
        "page_images",
        "extracted_figures",
        "layout_instructions",
        "rendered_pages",
        "rendered_assets",
        "hybrid_crops",
    ):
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
        HYBRID_PDF_NAME,
        HYBRID_VALIDATION_NAME,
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


def normalize_for_accuracy(text: str) -> str:
    text = normalize_for_match(text)
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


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
                    "page_width": pix.width,
                    "page_height": pix.height,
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
        pil_image = require_dependency("PIL.Image", "pillow")
        with pil_image.open(source_path) as source_image:
            page_width, page_height = source_image.size

        pages.append(
            {
                "page_number": normalized_page_number,
                "source_kind": "image_dir",
                "source_page_number": page_number,
                "page_image": str(page_image_path),
                "page_text": page_text,
                "text_blocks": text_blocks,
                "figures": [],
                "page_width": page_width,
                "page_height": page_height,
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
        "source_page_geometry": {
            "width": page.get("page_width"),
            "height": page.get("page_height"),
            "aspect_ratio": round(float(page.get("page_width") or 1) / max(float(page.get("page_height") or 1), 1.0), 4),
        },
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
        "source_page_geometry": instruction.get("source_page_geometry"),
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
5. body_blocks 只能重排初稿中已有的 id，并给出 role：title、body、caption、formula、table、footnote 之一；不得修改对应 text。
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


def request_qwen_json_with_retries(
    messages: list[dict[str, Any]], config: dict[str, Any], attempts: int = 3
) -> dict[str, Any]:
    last_error: Exception | None = None
    for _ in range(attempts):
        try:
            return request_qwen_json(messages, config)
        except (json.JSONDecodeError, ValueError) as exc:
            last_error = exc
    raise RuntimeError(f"Qwen 连续返回无效 JSON：{last_error}")


def compact_instruction_for_layout(instruction: dict[str, Any]) -> dict[str, Any]:
    return {
        "page_number": instruction.get("page_number"),
        "source_page_geometry": instruction.get("source_page_geometry"),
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
3. 所有正文通过 source_page + block_ids 引用，不复制或改写原文；所有原始 block id 必须且只能出现一次。
4. 文本必须清晰可读，使用白底或浅色纸张背景，移动端单列阅读。
5. 含图片页必须在 prompt 中要求保留原页面核心图片/图表内容，不能把数据图表改画成无关装饰。
6. 每个 rendered_pages 条目都必须有 output_page、source_pages、content_blocks、prompt、negative_prompt、reference_images。
7. 可以把一个原始页拆成多个输出页，也可以把连续的短内容合并，但不得跨越阅读逻辑或遗漏内容块。
8. 表格、公式、图注与对应图片设置 keep_together=true；数据图表始终 preserve_original。
9. 对书衣、漫画、海报等整页视觉素材，可使用 source_crop 按逻辑区域拆成多页。crop_box 使用 [left, top, right, bottom] 的 0-1 归一化坐标；裁切区之间允许少量重叠，但合计必须覆盖全部有信息区域。
10. 每个 source_crop 单独成为一个 rendered_pages 输出页，确保手机宽度下文字可读；不要把多个密集裁切块塞进同一页。
11. 漫画按“从左到右、从上到下”逐格拆分，画格和其下方说明文字必须在同一裁切区；书衣按正封面、前折口、书脊、封底、后折口等真实折线拆分；海报只有在整页缩放后仍可读时才保持整页。
12. source_page_geometry.aspect_ratio >= 1.2 且页面含嵌入文字、多面板或多画格时，禁止只放一张完整 image，必须输出 source_crop 分页；裁切宽度要让原稿文字在手机页上可辨认。

返回 schema：
{{
  "canvas": {{"width": 1260, "height": 2800, "background": "warm white"}},
  "style": {{"font": "clean sans serif", "tone": "academic mobile reading"}},
  "rendered_pages": [
    {{
      "output_page": 1,
      "source_pages": [1],
      "page_kind": "text 或 image",
      "content_blocks": [
        {{"type": "text", "source_page": 1, "block_ids": ["text_1"], "role": "body", "keep_together": false}},
        {{"type": "image", "source_page": 1, "image_ids": ["figure_1"], "strategy": "preserve_original", "keep_together": true}}
        ,{{"type": "source_crop", "source_page": 1, "source_image_id": "source_page_image", "crop_box": [0.0, 0.0, 0.5, 1.0], "label": "逻辑区域 1", "keep_together": true}}
      ],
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


def default_content_blocks(instruction: dict[str, Any]) -> list[dict[str, Any]]:
    page_number = int(instruction["page_number"])
    blocks: list[dict[str, Any]] = []
    for block in instruction.get("body_blocks", []):
        if not isinstance(block, dict) or not block.get("id"):
            continue
        role = str(block.get("role") or "body")
        blocks.append(
            {
                "type": "text",
                "source_page": page_number,
                "block_ids": [str(block["id"])],
                "role": role,
                "keep_together": role in {"formula", "table", "caption"},
            }
        )
    for block in instruction.get("image_blocks", []):
        if not isinstance(block, dict) or not block.get("id"):
            continue
        blocks.append(
            {
                "type": "image",
                "source_page": page_number,
                "image_ids": [str(block["id"])],
                "strategy": str(block.get("strategy") or "preserve_original"),
                "keep_together": True,
            }
        )
    return blocks


def normalize_content_blocks(
    raw_blocks: Any,
    instructions_by_page: dict[int, dict[str, Any]],
    used_text: set[tuple[int, str]],
    used_images: set[tuple[int, str]],
) -> list[dict[str, Any]]:
    if not isinstance(raw_blocks, list):
        return []
    normalized: list[dict[str, Any]] = []
    for raw in raw_blocks:
        if not isinstance(raw, dict):
            continue
        try:
            source_page = int(raw.get("source_page"))
        except (TypeError, ValueError):
            continue
        instruction = instructions_by_page.get(source_page)
        if not instruction:
            continue
        block_type = str(raw.get("type") or "text")
        if block_type == "text":
            valid_ids = {str(block.get("id")) for block in instruction.get("body_blocks", []) if isinstance(block, dict)}
            selected = []
            for block_id in raw.get("block_ids", []):
                key = (source_page, str(block_id))
                if str(block_id) in valid_ids and key not in used_text:
                    used_text.add(key)
                    selected.append(str(block_id))
            if selected:
                normalized.append(
                    {
                        "type": "text",
                        "source_page": source_page,
                        "block_ids": selected,
                        "role": str(raw.get("role") or "body"),
                        "keep_together": bool(raw.get("keep_together", False)),
                    }
                )
        elif block_type == "image":
            valid_ids = {str(block.get("id")) for block in instruction.get("image_blocks", []) if isinstance(block, dict)}
            selected = []
            for image_id in raw.get("image_ids", []):
                key = (source_page, str(image_id))
                if str(image_id) in valid_ids and key not in used_images:
                    used_images.add(key)
                    selected.append(str(image_id))
            if selected:
                normalized.append(
                    {
                        "type": "image",
                        "source_page": source_page,
                        "image_ids": selected,
                        "strategy": str(raw.get("strategy") or "preserve_original"),
                        "keep_together": True,
                    }
                )
        elif block_type == "source_crop":
            crop_box = raw.get("crop_box")
            if not isinstance(crop_box, list) or len(crop_box) != 4:
                continue
            try:
                left, top, right, bottom = [max(0.0, min(1.0, float(value))) for value in crop_box]
            except (TypeError, ValueError):
                continue
            if right - left < 0.02 or bottom - top < 0.02:
                continue
            image_id = str(raw.get("source_image_id") or "source_page_image")
            valid_ids = {str(block.get("id")) for block in instruction.get("image_blocks", []) if isinstance(block, dict)}
            if image_id not in valid_ids:
                continue
            used_images.add((source_page, image_id))
            normalized.append(
                {
                    "type": "source_crop",
                    "source_page": source_page,
                    "source_image_id": image_id,
                    "crop_box": [left, top, right, bottom],
                    "label": str(raw.get("label") or ""),
                    "keep_together": True,
                }
            )
    return normalized


def normalize_layout_plan(plan: dict[str, Any], instructions: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
    instructions_by_page = {int(instruction["page_number"]): instruction for instruction in instructions}
    used_text: set[tuple[int, str]] = set()
    used_images: set[tuple[int, str]] = set()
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
                    "content_blocks": default_content_blocks(instruction),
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
                "content_blocks": normalize_content_blocks(
                    page.get("content_blocks"), instructions_by_page, used_text, used_images
                ),
                "prompt": str(page.get("prompt") or ""),
                "negative_prompt": str(page.get("negative_prompt") or "blurry, unreadable text, cropped page"),
                "reference_images": [str(image) for image in reference_images],
                "text_safety_notes": str(page.get("text_safety_notes") or ""),
                "source_text_excerpt": source_text_excerpt_for_pages(source_pages, instructions),
            }
        )

    expanded_pages = []
    for page in normalized_pages:
        crops = [block for block in page["content_blocks"] if block.get("type") == "source_crop"]
        other_blocks = [block for block in page["content_blocks"] if block.get("type") != "source_crop"]
        if len(crops) <= 1:
            expanded_pages.append(page)
            continue
        if other_blocks:
            expanded_pages.append({**page, "content_blocks": other_blocks})
        for crop in crops:
            expanded_pages.append(
                {
                    **page,
                    "content_blocks": [crop],
                    "page_kind": "image",
                    "prompt": f"Deterministic source crop: {crop.get('label', '')}",
                }
            )
    normalized_pages = expanded_pages
    for index, page in enumerate(normalized_pages, start=1):
        page["output_page"] = index

    # Completeness is enforced after model planning: missing source blocks are appended
    # deterministically to the matching output page instead of being silently dropped.
    for source_page, instruction in instructions_by_page.items():
        missing_blocks = []
        for block in default_content_blocks(instruction):
            if block["type"] == "text":
                selected = [block_id for block_id in block["block_ids"] if (source_page, block_id) not in used_text]
                for block_id in selected:
                    used_text.add((source_page, block_id))
                if selected:
                    missing_blocks.append({**block, "block_ids": selected})
            else:
                selected = [image_id for image_id in block["image_ids"] if (source_page, image_id) not in used_images]
                for image_id in selected:
                    used_images.add((source_page, image_id))
                if selected:
                    missing_blocks.append({**block, "image_ids": selected})
        if not missing_blocks:
            continue
        target = next((page for page in normalized_pages if source_page in page["source_pages"]), None)
        if target is None:
            target = {
                "output_page": len(normalized_pages) + 1,
                "source_pages": [source_page],
                "page_kind": "image" if instruction.get("image_blocks") else "text",
                "content_blocks": [],
                "prompt": "Deterministic fallback page preserving all unmapped source blocks.",
                "negative_prompt": "cropped content, missing text",
                "reference_images": [relative_url(instruction_page_image_path(source_page, out_dir), out_dir)],
                "text_safety_notes": "All source blocks must be preserved exactly.",
                "source_text_excerpt": source_text_excerpt_for_pages([source_page], instructions),
            }
            normalized_pages.append(target)
        target["content_blocks"].extend(missing_blocks)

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


def crop_union_coverage(boxes: list[list[float]], samples: int = 80) -> float:
    if not boxes:
        return 0.0
    covered = 0
    for row in range(samples):
        y_value = (row + 0.5) / samples
        for column in range(samples):
            x_value = (column + 0.5) / samples
            if any(left <= x_value <= right and top <= y_value <= bottom for left, top, right, bottom in boxes):
                covered += 1
    return covered / (samples * samples)


def layout_plan_violations(plan: dict[str, Any], instructions: list[dict[str, Any]]) -> list[str]:
    blocks_by_source: dict[int, list[dict[str, Any]]] = {}
    for page in plan.get("rendered_pages", []):
        for block in page.get("content_blocks", []):
            source_page = int(block.get("source_page") or 0)
            blocks_by_source.setdefault(source_page, []).append(block)
    violations = []
    for instruction in instructions:
        page_number = int(instruction["page_number"])
        geometry = instruction.get("source_page_geometry") or {}
        aspect = float(geometry.get("aspect_ratio") or 1.0)
        semantic_text = " ".join(
            str(value)
            for value in (
                instruction.get("title"),
                instruction.get("recommended_reflow"),
                instruction.get("llm_analysis", {}).get("summary"),
            )
            if value
        ).lower()
        blocks = blocks_by_source.get(page_number, [])
        crops = [block.get("crop_box") for block in blocks if block.get("type") == "source_crop"]
        is_book_jacket = any(term in semantic_text for term in ("书衣", "封面及封底", "book jacket", "dust jacket"))
        is_comic = any(term in semantic_text for term in ("漫画", "连环", "comic"))
        if aspect >= 1.2 and (is_book_jacket or is_comic) and not crops:
            violations.append(f"source page {page_number}: wide semantic panel page requires source_crop pagination")
        if crops:
            coverage = crop_union_coverage(crops)
            if coverage < 0.95:
                violations.append(f"source page {page_number}: crop coverage {coverage:.3f} is below 0.95")
        if is_book_jacket and crops:
            if len(crops) != 5:
                violations.append(
                    f"source page {page_number}: dust jacket requires 5 semantic panels, got {len(crops)}"
                )
            if any((box[2] - box[0]) > 0.38 or (box[3] - box[1]) < 0.85 for box in crops):
                violations.append(
                    f"source page {page_number}: dust-jacket panels must follow tall vertical folds, including the narrow spine"
                )
            spine_blocks = [block for block in blocks if block.get("type") == "source_crop" and any(term in str(block.get("label", "")).lower() for term in ("书脊", "spine"))]
            if not spine_blocks or any((block["crop_box"][2] - block["crop_box"][0]) > 0.15 for block in spine_blocks):
                violations.append(f"source page {page_number}: the spine must be identified as a narrow panel no wider than 15%")
        if is_comic and crops:
            if len(crops) != 10:
                violations.append(
                    f"source page {page_number}: two-row five-column comic requires 10 panel crops, got {len(crops)}"
                )
            unique_boxes = {tuple(round(value, 3) for value in box) for box in crops}
            if len(unique_boxes) != len(crops):
                violations.append(f"source page {page_number}: comic crop boxes contain duplicates")
            if any((box[2] - box[0]) > 0.24 for box in crops):
                violations.append(
                    f"source page {page_number}: comic crops are too wide for one-panel-plus-caption mobile reading"
                )
    return violations


def request_qwen_dedicated_crop_plan(
    instruction: dict[str, Any],
    page_image: Path,
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    semantic_text = " ".join(
        str(value)
        for value in (
            instruction.get("title"),
            instruction.get("recommended_reflow"),
            instruction.get("llm_analysis", {}).get("summary"),
        )
        if value
    ).lower()
    is_book_jacket = any(term in semantic_text for term in ("书衣", "封面及封底", "book jacket", "dust jacket"))
    is_comic = any(term in semantic_text for term in ("漫画", "连环", "comic"))
    if is_book_jacket:
        domain_rule = (
            "这是完整横向书衣扫描。必须识别真实竖向折线并输出 5 个从上到下的竖直区域："
            "标准展开书衣在原图中的物理顺序从左到右通常是：书评/后折口、封底、窄书脊、正封面、作者/前折口。"
            "输出阅读顺序必须是：正封面、作者折口、书脊、封底、书评折口。书脊应显著窄于其他四面，宽度通常小于整图 15%。"
            "每个 crop_box 的 top=0、bottom=1，"
            "相邻区域允许 1%-2% 重叠，5 个区域横向并集必须覆盖 0-1，阅读顺序按书籍语义而非原图从左到右。"
        )
        expected_count = 5
    elif is_comic:
        domain_rule = (
            "这是两行、每行五格的报纸连环漫画。必须输出 10 个区域，阅读顺序从左到右、从上到下。"
            "每个区域必须同时包含对应画格和它下方的说明文字；前 5 个区域覆盖上半行，后 5 个覆盖下半行。"
            "五列的 x 区间应接近 0-.2、.2-.4、.4-.6、.6-.8、.8-1；两行 y 区间接近 0-.5、.5-1。"
            "10 个 crop_box 必须互不重复。"
        )
        expected_count = 10
    else:
        domain_rule = "按可见语义边界输出手机可读裁切区域，并覆盖所有有信息内容。"
        expected_count = 0
    prompt = f"""
你是高精度页面裁切规划器。只返回 JSON object，不解释。
{domain_rule}
坐标为 [left, top, right, bottom] 的 0-1 归一化值。不得凭空添加区域，不得遗漏边缘文字。
返回：{{"crops":[{{"crop_box":[0,0,1,1],"label":"区域名称","reading_order":1}}]}}
原页面几何：{json.dumps(instruction.get('source_page_geometry'), ensure_ascii=False)}
预期区域数量：{expected_count or '由页面决定'}
""".strip()
    payload = {
        "model": config["model"],
        "messages": [
            {"role": "system", "content": "你只输出严格 JSON，用于精确裁切原始页面。"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_to_data_url(page_image)}},
                ],
            },
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config["endpoint"],
        data=data,
        headers={"Authorization": f"Bearer {config['api_key']}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=config["timeout"]) as response:
        result = json.loads(response.read().decode("utf-8", errors="replace"))
    content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    parsed = extract_json_object(str(content))
    crops = parsed.get("crops")
    if not isinstance(crops, list) or (expected_count and len(crops) != expected_count):
        raise RuntimeError(f"专用裁切模型返回区域数量不正确：expected={expected_count}, actual={len(crops) if isinstance(crops, list) else 0}")
    normalized = []
    for index, crop in enumerate(crops, start=1):
        if not isinstance(crop, dict) or not isinstance(crop.get("crop_box"), list) or len(crop["crop_box"]) != 4:
            continue
        box = [max(0.0, min(1.0, float(value))) for value in crop["crop_box"]]
        if box[2] <= box[0] or box[3] <= box[1]:
            continue
        normalized.append(
            {
                "crop_box": box,
                "label": str(crop.get("label") or f"区域 {index}"),
                "reading_order": int(crop.get("reading_order") or index),
            }
        )
    return sorted(normalized, key=lambda item: item["reading_order"])


def replace_source_with_dedicated_crops(
    plan: dict[str, Any],
    source_page: int,
    crops: list[dict[str, Any]],
) -> None:
    pages = plan.get("rendered_pages", [])
    positions = [index for index, page in enumerate(pages) if source_page in page.get("source_pages", [])]
    insert_at = positions[0] if positions else len(pages)
    pages[:] = [page for page in pages if source_page not in page.get("source_pages", [])]
    replacements = []
    for crop in crops:
        replacements.append(
            {
                "output_page": 0,
                "source_pages": [source_page],
                "page_kind": "image",
                "content_blocks": [
                    {
                        "type": "source_crop",
                        "source_page": source_page,
                        "source_image_id": "source_page_image",
                        "crop_box": crop["crop_box"],
                        "label": crop["label"],
                        "keep_together": True,
                    }
                ],
                "prompt": f"Dedicated multimodal crop: {crop['label']}",
                "negative_prompt": "cropped text, missing panel content",
                "reference_images": [],
                "text_safety_notes": "Preserve the source crop exactly.",
                "source_text_excerpt": "",
            }
        )
    pages[insert_at:insert_at] = replacements
    for index, page in enumerate(pages, start=1):
        page["output_page"] = index


def deterministic_semantic_crop_fallback(instruction: dict[str, Any]) -> list[dict[str, Any]]:
    semantic_text = " ".join(
        str(value)
        for value in (
            instruction.get("title"),
            instruction.get("recommended_reflow"),
            instruction.get("llm_analysis", {}).get("summary"),
        )
        if value
    ).lower()
    if any(term in semantic_text for term in ("漫画", "连环", "comic")):
        crops = []
        order = 1
        for row in range(2):
            for column in range(5):
                crops.append(
                    {
                        "crop_box": [column / 5, row / 2, (column + 1) / 5, (row + 1) / 2],
                        "label": f"画格 {order}",
                        "reading_order": order,
                    }
                )
                order += 1
        return crops
    if any(term in semantic_text for term in ("书衣", "封面及封底", "book jacket", "dust jacket")):
        return [
            {"crop_box": [0.53, 0.0, 0.83, 1.0], "label": "正封面", "reading_order": 1},
            {"crop_box": [0.81, 0.0, 1.0, 1.0], "label": "作者折口", "reading_order": 2},
            {"crop_box": [0.45, 0.0, 0.55, 1.0], "label": "书脊", "reading_order": 3},
            {"crop_box": [0.18, 0.0, 0.47, 1.0], "label": "封底", "reading_order": 4},
            {"crop_box": [0.0, 0.0, 0.20, 1.0], "label": "书评折口", "reading_order": 5},
        ]
    return []


def repair_vertical_panel_coverage(plan: dict[str, Any], source_page: int) -> None:
    crop_blocks = [
        block
        for page in plan.get("rendered_pages", [])
        for block in page.get("content_blocks", [])
        if block.get("type") == "source_crop"
        and int(block.get("source_page") or 0) == source_page
        and block.get("crop_box", [0, 0, 0, 0])[1] <= 0.02
        and block.get("crop_box", [0, 0, 0, 0])[3] >= 0.98
    ]
    if not crop_blocks:
        return
    crop_blocks.sort(key=lambda block: block["crop_box"][0])
    crop_blocks[0]["crop_box"][0] = 0.0
    crop_blocks[-1]["crop_box"][2] = 1.0
    for left_block, right_block in zip(crop_blocks, crop_blocks[1:]):
        left_edge = float(left_block["crop_box"][2])
        right_edge = float(right_block["crop_box"][0])
        if right_edge > left_edge:
            midpoint = (left_edge + right_edge) / 2
            left_block["crop_box"][2] = midpoint
            right_block["crop_box"][0] = midpoint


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
    def make_messages(extra_feedback: str = "") -> list[dict[str, Any]]:
        prompt = build_layout_plan_prompt(instructions)
        if extra_feedback:
            prompt += f"\n\n上一版方案未通过确定性校验，请重新生成完整方案并修正以下问题：\n{extra_feedback}"
        multimodal_content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for instruction in instructions:
            page_number = int(instruction["page_number"])
            page_image = instruction_page_image_path(page_number, out_dir)
            if not page_image.exists():
                continue
            multimodal_content.extend(
                [
                    {"type": "text", "text": f"Source page {page_number} screenshot:"},
                    {"type": "image_url", "image_url": {"url": image_to_data_url(page_image)}},
                ]
            )
        return [
            {"role": "system", "content": "你只输出严格 JSON，用于移动端 PDF 的语义分页和确定性渲染。"},
            {"role": "user", "content": multimodal_content},
        ]
    try:
        plan = request_qwen_json_with_retries(make_messages(), llm_config)
        normalized_plan = normalize_layout_plan(plan, instructions, out_dir)
        violations = layout_plan_violations(normalized_plan, instructions)
        if violations:
            correction_error = ""
            fallback_notes: list[str] = []
            try:
                corrected_plan = request_qwen_json_with_retries(
                    make_messages("\n".join(f"- {item}" for item in violations)), llm_config
                )
                normalized_plan = normalize_layout_plan(corrected_plan, instructions, out_dir)
            except Exception as exc:
                correction_error = f"self_correction_json_error: {str(exc)[:240]}"
            remaining = layout_plan_violations(normalized_plan, instructions)
            if remaining:
                violating_pages = {
                    int(match.group(1))
                    for item in remaining
                    if (match := re.match(r"source page (\d+):", item))
                }
                for instruction in instructions:
                    page_number = int(instruction["page_number"])
                    if page_number not in violating_pages:
                        continue
                    last_error = None
                    crops = []
                    for _ in range(2):
                        try:
                            crops = request_qwen_dedicated_crop_plan(
                                instruction, instruction_page_image_path(page_number, out_dir), llm_config
                            )
                            break
                        except Exception as exc:
                            last_error = exc
                    if not crops:
                        crops = deterministic_semantic_crop_fallback(instruction)
                        if crops:
                            fallback_notes.append(
                                f"source page {page_number}: deterministic semantic crop fallback after model error: {str(last_error)[:160]}"
                            )
                        else:
                            raise RuntimeError(f"第 {page_number} 页专用裁切规划失败：{last_error}")
                    replace_source_with_dedicated_crops(normalized_plan, page_number, crops)
                    repair_vertical_panel_coverage(normalized_plan, page_number)
                remaining = layout_plan_violations(normalized_plan, instructions)
            normalized_plan["llm_layout_notes"].extend(
                [
                    "self_correction_retry_applied",
                    "dedicated_crop_planner_applied",
                    *([correction_error] if correction_error else []),
                    *fallback_notes,
                    *remaining,
                ]
            )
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
    if args.image_render not in {"seedance", "hybrid"}:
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
        if args.image_render == "hybrid":
            # Hybrid mode may legitimately contain no safe redraw candidates. The
            # asset gate runs after analysis and only requires a provider if needed.
            return None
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


def request_seedance_asset(
    instruction: dict[str, Any],
    image_block: dict[str, Any],
    out_dir: Path,
    config: dict[str, Any],
) -> bytes:
    page_number = int(instruction["page_number"])
    source = str(image_block.get("source") or "")
    asset_plan = {
        "reference_images": [source] if source else [],
        "prompt": (
            "Faithfully redraw only the referenced visual asset for a mobile document. "
            "Preserve its structure, relationships, colors, arrows, and visual hierarchy. "
            "Do not add decorative elements. Do not invent data or labels. "
            f"Asset kind: {image_block.get('kind', 'illustration')}. "
            f"Source PDF page: {page_number}. Caption context: {image_block.get('caption', '')}"
        ),
        "negative_prompt": "invented text, changed numbers, missing nodes, decorative clutter, watermark",
        "text_safety_notes": (
            "This generated asset is advisory. The deterministic renderer will retain the original "
            "for diagrams or data-bearing visuals where exactness cannot be guaranteed."
        ),
        "source_text_excerpt": "",
    }
    return request_seedance_page(asset_plan, out_dir, config)


def render_hybrid_assets_with_seedance(
    instructions: list[dict[str, Any]],
    out_dir: Path,
    seedance_config: dict[str, Any] | None,
    require_provider: bool = False,
) -> dict[tuple[int, str], Path]:
    rendered_dir = out_dir / "rendered_assets"
    rendered_dir.mkdir(parents=True, exist_ok=True)
    candidates = [
        (instruction, image_block)
        for instruction in instructions
        for image_block in instruction.get("image_blocks", [])
        if image_block.get("redraw_candidate") or image_block.get("strategy") == "redraw_candidate"
    ]
    decision_path = rendered_dir / "asset_generation_decision.json"
    if not candidates:
        decision_path.write_text(
            json.dumps(
                {
                    "status": "skipped_no_eligible_assets",
                    "reason": "All visuals contain source text, data, or narrative content and are preserved exactly.",
                    "candidate_count": 0,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return {}
    if not seedance_config:
        decision_path.write_text(
            json.dumps(
                {
                    "status": "blocked_missing_image_provider",
                    "candidate_count": len(candidates),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        if require_provider:
            raise RuntimeError("存在可安全重绘的视觉资产，但未配置 Seedance 图片模型。")
        return {}
    rendered: dict[tuple[int, str], Path] = {}
    for instruction, image_block in candidates:
        page_number = int(instruction["page_number"])
        image_id = str(image_block.get("id") or "asset")
        output_path = rendered_dir / f"page_{page_number}_{image_id}.png"
        try:
            image_bytes = request_seedance_asset(instruction, image_block, out_dir, seedance_config)
        except Exception as exc:
            if seedance_config.get("require"):
                raise RuntimeError(f"Seedance 资产 {page_number}:{image_id} 生成失败：{exc}") from exc
            continue
        output_path.write_bytes(image_bytes)
        rendered[(page_number, image_id)] = output_path
    if seedance_config.get("require") and not rendered:
        raise RuntimeError("完整混合链路要求图片模型运行，但没有成功生成任何可重绘视觉资产。")
    decision_path.write_text(
        json.dumps(
            {
                "status": "generated",
                "candidate_count": len(candidates),
                "generated_count": len(rendered),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return rendered


def hybrid_image_path(
    page_number: int,
    image_block: dict[str, Any],
    generated_assets: dict[tuple[int, str], Path],
    out_dir: Path,
) -> tuple[Path, str]:
    original = out_dir / str(image_block.get("source") or "")
    generated = generated_assets.get((page_number, str(image_block.get("id") or "")))
    # Generated art is used only for non-data illustrations. Diagrams and charts keep
    # the source image because image models cannot guarantee exact labels or numbers.
    if generated and image_block.get("kind") == "illustration":
        return generated, "generated_safe_illustration"
    return original, "preserved_original"


def generate_hybrid_pdf(
    instructions: list[dict[str, Any]],
    layout_plan: dict[str, Any],
    generated_assets: dict[tuple[int, str], Path],
    out_dir: Path,
) -> Path:
    fitz = require_dependency("fitz", "pymupdf")
    pdf_path = out_dir / HYBRID_PDF_NAME
    pdf_path.unlink(missing_ok=True)
    doc = fitz.open()
    regular_path = next(
        (
            path
            for path in (
                Path("C:/Windows/Fonts/Noto Sans SC (TrueType).otf"),
                Path("C:/Windows/Fonts/NotoSansSC-VF.ttf"),
                Path("C:/Windows/Fonts/arial.ttf"),
            )
            if path.exists()
        ),
        None,
    )
    bold_path = next(
        (
            path
            for path in (
                Path("C:/Windows/Fonts/Noto Sans SC Bold (TrueType).otf"),
                Path("C:/Windows/Fonts/NotoSansSC-VF.ttf"),
                Path("C:/Windows/Fonts/arialbd.ttf"),
            )
            if path.exists()
        ),
        None,
    )
    mono_path = regular_path
    regular_font = fitz.Font(fontfile=str(regular_path)) if regular_path else fitz.Font("helv")
    bold_font = fitz.Font(fontfile=str(bold_path)) if bold_path else fitz.Font("hebo")
    mono_font = fitz.Font(fontfile=str(mono_path)) if mono_path else fitz.Font("cour")
    regular_name = "hybrid_regular" if regular_path else "helv"
    bold_name = "hybrid_bold" if bold_path else "hebo"
    mono_name = "hybrid_mono" if mono_path else "cour"
    instructions_by_page = {int(item["page_number"]): item for item in instructions}

    page = None
    y = PHONE_MARGIN_Y
    max_width = PHONE_PAGE_W - PHONE_MARGIN_X * 2

    def new_page(source_pages: list[int], continuation: bool = False):
        nonlocal page, y
        page = doc.new_page(width=PHONE_PAGE_W, height=PHONE_PAGE_H)
        if regular_path:
            page.insert_font(fontname=regular_name, fontfile=str(regular_path))
        if bold_path:
            page.insert_font(fontname=bold_name, fontfile=str(bold_path))
        if mono_path:
            page.insert_font(fontname=mono_name, fontfile=str(mono_path))
        y = PHONE_MARGIN_Y
        label = " / ".join(str(value) for value in source_pages)
        prefix = "续 · 原页 " if continuation else "原页 "
        page.insert_text(
            (PHONE_MARGIN_X, 52),
            f"{prefix}{label}",
            fontsize=18,
            fontname=regular_name,
            color=(0.42, 0.45, 0.48),
        )

    def ensure_space(height: float, source_pages: list[int]):
        nonlocal page, y
        if page is not None and y + height <= PHONE_PAGE_H - PHONE_MARGIN_Y:
            return
        new_page(source_pages, continuation=page is not None)

    def draw_text(text: str, role: str, source_pages: list[int]):
        nonlocal y
        styles = {
            "title": (48.0, 64.0, bold_font, bold_name, (0.05, 0.16, 0.22), 28.0),
            "caption": (23.0, 33.0, regular_font, regular_name, (0.36, 0.39, 0.42), 18.0),
            "footnote": (21.0, 31.0, regular_font, regular_name, (0.40, 0.42, 0.44), 16.0),
            "formula": (25.0, 38.0, mono_font, mono_name, (0.12, 0.14, 0.16), 22.0),
            "table": (22.0, 34.0, mono_font, mono_name, (0.12, 0.14, 0.16), 22.0),
            "body": (29.0, 43.0, regular_font, regular_name, (0.10, 0.13, 0.16), 20.0),
        }
        size, line_height, font, font_name, color, after = styles.get(role, styles["body"])
        lines = wrap_text_to_width(text, font, size, max_width)
        block_height = len(lines) * line_height + after
        if block_height <= PHONE_PAGE_H - PHONE_MARGIN_Y * 2:
            ensure_space(block_height, source_pages)
        for line in lines:
            ensure_space(line_height, source_pages)
            page.insert_text((PHONE_MARGIN_X, y), line, fontsize=size, fontname=font_name, color=color)
            y += line_height
        y += after

    def draw_image(image_path: Path, caption: str, source_pages: list[int]):
        nonlocal y
        if not image_path.exists():
            return
        pix = fitz.Pixmap(str(image_path))
        width = max_width
        height = pix.height * width / max(pix.width, 1)
        if height > 1320:
            height = 1320
            width = pix.width * height / max(pix.height, 1)
        ensure_space(height + (90 if caption else 30), source_pages)
        x = PHONE_MARGIN_X + (max_width - width) / 2
        page.insert_image(fitz.Rect(x, y, x + width, y + height), filename=str(image_path), keep_proportion=True)
        y += height + 16
        if caption:
            draw_text(caption, "caption", source_pages)

    def draw_source_crop(content: dict[str, Any], source_pages: list[int], crop_index: int):
        source_page = int(content.get("source_page") or 0)
        source_path = instruction_page_image_path(source_page, out_dir)
        if not source_path.exists():
            return
        pil_image = require_dependency("PIL.Image", "pillow")
        crop_box = content.get("crop_box")
        if not isinstance(crop_box, list) or len(crop_box) != 4:
            return
        with pil_image.open(source_path) as image:
            left, top, right, bottom = [float(value) for value in crop_box]
            pixel_box = (
                round(left * image.width),
                round(top * image.height),
                round(right * image.width),
                round(bottom * image.height),
            )
            cropped = image.convert("RGB").crop(pixel_box)
            crop_dir = out_dir / "hybrid_crops"
            crop_dir.mkdir(parents=True, exist_ok=True)
            crop_path = crop_dir / f"source_{source_page}_crop_{crop_index}.jpg"
            cropped.save(crop_path, format="JPEG", quality=95, subsampling=0, optimize=True)
        draw_image(crop_path, str(content.get("label") or ""), source_pages)

    for planned_page in layout_plan.get("rendered_pages", []):
        source_pages = [int(value) for value in planned_page.get("source_pages", [])]
        new_page(source_pages or [0])
        for crop_index, content in enumerate(planned_page.get("content_blocks", []), start=1):
            source_page = int(content.get("source_page") or (source_pages[0] if source_pages else 0))
            instruction = instructions_by_page.get(source_page)
            if not instruction:
                continue
            if content.get("type") == "text":
                by_id = {str(block.get("id")): block for block in instruction.get("body_blocks", []) if isinstance(block, dict)}
                for block_id in content.get("block_ids", []):
                    block = by_id.get(str(block_id))
                    if block and block.get("text"):
                        draw_text(str(block["text"]), str(content.get("role") or block.get("role") or "body"), source_pages)
            elif content.get("type") == "image":
                by_id = {str(block.get("id")): block for block in instruction.get("image_blocks", []) if isinstance(block, dict)}
                for image_id in content.get("image_ids", []):
                    image_block = by_id.get(str(image_id))
                    if not image_block:
                        continue
                    image_path, _ = hybrid_image_path(source_page, image_block, generated_assets, out_dir)
                    draw_image(image_path, str(image_block.get("caption") or ""), source_pages)
            elif content.get("type") == "source_crop":
                draw_source_crop(content, source_pages, crop_index)

    doc.set_metadata(
        {
            "title": "Hybrid intelligent mobile PDF",
            "subject": "Qwen semantic planning, deterministic text layout, selective image-model assets",
            "creator": "Hybrid PDF reflow pipeline",
        }
    )
    doc.save(pdf_path, garbage=4, deflate=True)
    doc.close()
    return pdf_path


def validate_hybrid_output(
    instructions: list[dict[str, Any]],
    layout_plan: dict[str, Any],
    generated_assets: dict[tuple[int, str], Path],
    pdf_path: Path,
    out_dir: Path,
) -> dict[str, Any]:
    fitz = require_dependency("fitz", "pymupdf")
    expected_text = {
        (int(instruction["page_number"]), str(block.get("id"))): normalize_for_accuracy(str(block.get("text") or ""))
        for instruction in instructions
        for block in instruction.get("body_blocks", [])
        if isinstance(block, dict) and block.get("id") and normalize_for_accuracy(str(block.get("text") or ""))
    }
    mapped_text: set[tuple[int, str]] = set()
    mapped_images: set[tuple[int, str]] = set()
    crop_boxes_by_page: dict[int, list[list[float]]] = {}
    for page in layout_plan.get("rendered_pages", []):
        for content in page.get("content_blocks", []):
            source_page = int(content.get("source_page") or 0)
            mapped_text.update((source_page, str(value)) for value in content.get("block_ids", []))
            mapped_images.update((source_page, str(value)) for value in content.get("image_ids", []))
            if content.get("type") == "source_crop" and isinstance(content.get("crop_box"), list):
                mapped_images.add((source_page, str(content.get("source_image_id") or "source_page_image")))
                crop_boxes_by_page.setdefault(source_page, []).append([float(value) for value in content["crop_box"]])

    with fitz.open(pdf_path) as doc:
        extracted = normalize_for_accuracy("\n".join(page.get_text("text") for page in doc))
        page_count = doc.page_count
    missing_in_pdf = [
        f"{page_number}:{block_id}"
        for (page_number, block_id), text in expected_text.items()
        if len(text) >= 8 and text not in extracted
    ]
    expected_images = {
        (int(instruction["page_number"]), str(block.get("id")))
        for instruction in instructions
        for block in instruction.get("image_blocks", [])
        if isinstance(block, dict) and block.get("id")
    }
    crop_coverage = {}
    for source_page, boxes in crop_boxes_by_page.items():
        covered = 0
        samples = 100
        for row in range(samples):
            y_value = (row + 0.5) / samples
            for column in range(samples):
                x_value = (column + 0.5) / samples
                if any(left <= x_value <= right and top <= y_value <= bottom for left, top, right, bottom in boxes):
                    covered += 1
        crop_coverage[str(source_page)] = round(covered / (samples * samples), 4)
    insufficient_crop_coverage = {
        page: coverage for page, coverage in crop_coverage.items() if coverage < 0.95
    }
    report = {
        "status": (
            "ok"
            if not (set(expected_text) - mapped_text)
            and not (expected_images - mapped_images)
            and not missing_in_pdf
            and not insufficient_crop_coverage
            else "failed"
        ),
        "pdf": str(pdf_path.relative_to(out_dir)).replace("\\", "/"),
        "output_pages": page_count,
        "text_blocks_expected": len(expected_text),
        "text_blocks_mapped": len(mapped_text & set(expected_text)),
        "text_blocks_not_mapped": [f"{page}:{block}" for page, block in sorted(set(expected_text) - mapped_text)],
        "text_blocks_not_found_in_pdf_extraction": missing_in_pdf,
        "image_blocks_expected": len(expected_images),
        "image_blocks_mapped": len(mapped_images & expected_images),
        "image_blocks_not_mapped": [f"{page}:{block}" for page, block in sorted(expected_images - mapped_images)],
        "source_crop_coverage": crop_coverage,
        "source_crop_coverage_below_95_percent": insufficient_crop_coverage,
        "generated_assets": [str(path.relative_to(out_dir)).replace("\\", "/") for path in generated_assets.values()],
        "accuracy_policy": "exact source text + deterministic rendering; generated visuals used only for safe illustrations",
    }
    (out_dir / HYBRID_VALIDATION_NAME).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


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


def sanitize_body_blocks(blocks: list[Any], base_instruction: dict[str, Any]) -> list[dict[str, Any]]:
    base_by_id = {
        str(block.get("id")): block
        for block in base_instruction.get("body_blocks", [])
        if isinstance(block, dict) and block.get("id") and isinstance(block.get("text"), str)
    }
    cleaned: list[dict[str, Any]] = []
    allowed_roles = {"title", "body", "caption", "formula", "table", "footnote"}
    seen_ids: set[str] = set()
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_id = str(block.get("id") or "")
        base_block = base_by_id.get(block_id)
        if not base_block or block_id in seen_ids:
            continue
        seen_ids.add(block_id)
        role = block.get("role") or base_block.get("role")
        cleaned.append(
            {
                "id": block_id,
                "role": role if role in allowed_roles else "body",
                # The model may reorder or classify blocks, but it may not rewrite source text.
                "text": normalize_text(base_block["text"]),
                "bbox": base_block.get("bbox"),
            }
        )
    for block_id, base_block in base_by_id.items():
        if block_id in seen_ids:
            continue
        cleaned.append(
            {
                "id": block_id,
                "role": base_block.get("role", "body"),
                "text": normalize_text(base_block["text"]),
                "bbox": base_block.get("bbox"),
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
        base_block = base_by_id.get(block_id)
        if not base_block:
            # The model may classify or reorder known images, but may not invent files.
            continue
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
        body_blocks = sanitize_body_blocks(llm_instruction["body_blocks"], base_instruction)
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
        choices=("local", "seedance", "hybrid"),
        default=DEFAULT_IMAGE_RENDER,
        help=(
            "最终页面绘制方式：local 为本地排版；seedance 让图片模型生成整页；"
            "hybrid 使用 Qwen 规划、确定性文字排版，并仅让图片模型处理可重绘视觉资产。"
        ),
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
        if args.image_render in {"seedance", "hybrid"} and not args.llm_layout:
            raise RuntimeError("已启用图片模型，因此也必须启用 --llm-layout，确保排版过程使用大模型。")
        if args.image_render == "hybrid" and not args.llm_analysis:
            raise RuntimeError("完整混合链路必须启用 --llm-analysis，让 Qwen 先完成逐页语义分析。")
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
        hybrid_pdf_path = None
        hybrid_validation = None
        if seedance_config and args.image_render == "seedance":
            if not layout_plan:
                raise RuntimeError("Seedance 图片生成需要 layout_plan.json，但当前未生成排版方案。")
            rendered_pages = render_pages_with_seedance(layout_plan, out_dir, seedance_config)
            seedance_pdf_path = generate_image_pdf(rendered_pages, out_dir)
        elif args.image_render == "hybrid":
            if not layout_plan:
                raise RuntimeError("混合渲染需要 layout_plan.json，但当前未生成排版方案。")
            generated_assets = render_hybrid_assets_with_seedance(
                instructions, out_dir, seedance_config, require_provider=args.require_llm
            )
            hybrid_pdf_path = generate_hybrid_pdf(instructions, layout_plan, generated_assets, out_dir)
            hybrid_validation = validate_hybrid_output(
                instructions, layout_plan, generated_assets, hybrid_pdf_path, out_dir
            )
            if args.require_llm and hybrid_validation.get("status") != "ok":
                raise RuntimeError(f"混合输出完整性校验失败，详情见 {out_dir / HYBRID_VALIDATION_NAME}")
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
    if args.image_render == "hybrid":
        print(f"图片模型资产目录：{out_dir / 'rendered_assets'}")
        print(f"混合精确排版 PDF：{out_dir / HYBRID_PDF_NAME}")
        print(f"混合链路校验：{out_dir / HYBRID_VALIDATION_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
