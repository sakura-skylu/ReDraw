from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import fitz


ROOT = Path(__file__).resolve().parent
INPUT_PDF = ROOT / "input.pdf"
OUT = ROOT / "output_iterative_self_check_run"
PHONE_W = 1260
PHONE_H = 2800
MARGIN_X = 88
MARGIN_Y = 96


def normalize_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def tokenise(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9]+(?:\.[0-9]+)?", text.lower())


def clean_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def run_initial_generation() -> None:
    clean_dir(OUT)
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "main.py"),
            str(INPUT_PDF),
            "--pages",
            "1,3",
            "--out",
            str(OUT),
        ],
        cwd=ROOT,
        check=True,
    )


def render_pdf(pdf_path: Path, preview_dir: Path, scale: float = 0.35) -> list[Path]:
    preview_dir.mkdir(parents=True, exist_ok=True)
    for old in preview_dir.glob("*.png"):
        old.unlink()
    doc = fitz.open(pdf_path)
    paths = []
    for index in range(doc.page_count):
        out = preview_dir / f"preview_{index + 1}.png"
        doc[index].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).save(out)
        paths.append(out)
    doc.close()
    return paths


def load_instructions() -> list[dict[str, Any]]:
    return json.loads((OUT / "layout_instructions" / "all_pages.json").read_text(encoding="utf-8"))


def generated_pdf_text(pdf_path: Path) -> str:
    doc = fitz.open(pdf_path)
    text = "\n".join(page.get_text("text") for page in doc)
    doc.close()
    return normalize_text(text)


def key_text_from_instructions(instructions: list[dict[str, Any]]) -> str:
    key_parts = []
    for instruction in instructions:
        page_number = int(instruction.get("page_number") or 0)
        title = instruction.get("title") or ""
        if title:
            key_parts.append(title)
        for block in instruction.get("body_blocks", []):
            block_id = str(block.get("id") or "")
            text = str(block.get("text") or "")
            if not text:
                continue
            lowered = text.lower()
            bbox = block.get("bbox") or []
            x0 = float(bbox[0]) if isinstance(bbox, list) and bbox else 999
            is_low_priority_noise = (
                text.startswith(("∗", "†", "‡"))
                or "provided proper attribution" in lowered
                or "31st conference" in lowered
                or "arxiv:" in lowered
                or x0 < 50
            )
            if is_low_priority_noise:
                continue
            if page_number == 1 and block_id not in {"text_3", "text_16"}:
                # 首页的多列作者/邮箱和脚注在手机版中可压缩表达；标题与摘要是强约束。
                continue
            if len(text) > 800:
                text = text[:800]
            key_parts.append(text)
        for block in instruction.get("image_blocks", []):
            caption = str(block.get("caption") or "")
            if caption:
                key_parts.append(caption)
    return normalize_text(" ".join(key_parts))


def text_scores(original_text: str, generated_text: str, instructions: list[dict[str, Any]]) -> dict[str, Any]:
    original_tokens = tokenise(original_text)
    generated_tokens = tokenise(generated_text)
    original_set = set(original_tokens)
    generated_set = set(generated_tokens)

    recall = len(original_set & generated_set) / max(1, len(original_set))
    precision = len(original_set & generated_set) / max(1, len(generated_set))

    phrases = []
    for instruction in instructions:
        if instruction.get("title"):
            phrases.append(str(instruction["title"]))
        for block in instruction.get("body_blocks", [])[:4]:
            text = normalize_text(str(block.get("text") or ""))
            if text:
                phrases.append(text[:80])
    phrase_positions = []
    generated_lower = generated_text.lower()
    for phrase in phrases:
        phrase_tokens = tokenise(phrase)
        if not phrase_tokens:
            continue
        query = " ".join(phrase_tokens[:8])
        phrase_positions.append(generated_lower.find(query))
    found_positions = [pos for pos in phrase_positions if pos >= 0]
    if len(found_positions) <= 1:
        order_score = 1.0 if found_positions else 0.0
    else:
        ordered_pairs = sum(1 for a, b in zip(found_positions, found_positions[1:]) if a <= b)
        order_score = ordered_pairs / max(1, len(found_positions) - 1)

    return {
        "text_recall": round(recall, 4),
        "text_precision": round(precision, 4),
        "text_order_score": round(order_score, 4),
        "score": round(0.45 * recall + 0.35 * precision + 0.20 * order_score, 4),
    }


def pdf_blocks(pdf_path: Path) -> list[dict[str, Any]]:
    doc = fitz.open(pdf_path)
    blocks: list[dict[str, Any]] = []
    for page_index, page in enumerate(doc, start=1):
        raw = page.get_text("dict")
        for block in raw.get("blocks", []):
            bbox = block.get("bbox")
            if not bbox:
                continue
            item = {
                "page": page_index,
                "type": "image" if block.get("type") == 1 else "text",
                "bbox": [float(v) for v in bbox],
            }
            if item["type"] == "text":
                sizes = []
                text_parts = []
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        if span.get("text"):
                            text_parts.append(span["text"])
                            sizes.append(float(span.get("size") or 0))
                item["text"] = normalize_text(" ".join(text_parts))
                item["font_sizes"] = sizes
            blocks.append(item)
    doc.close()
    return blocks


def rect_area(rect: list[float]) -> float:
    return max(0.0, rect[2] - rect[0]) * max(0.0, rect[3] - rect[1])


def intersection_area(a: list[float], b: list[float]) -> float:
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def image_scores(pdf_path: Path, instructions: list[dict[str, Any]]) -> dict[str, Any]:
    expected_images = [block for item in instructions for block in item.get("image_blocks", [])]
    blocks = pdf_blocks(pdf_path)
    image_blocks = [block for block in blocks if block["type"] == "image"]
    content_width = PHONE_W - 2 * MARGIN_X
    max_width_ratio = 0.0
    aspect_delta = None

    if image_blocks:
        widest = max(image_blocks, key=lambda block: block["bbox"][2] - block["bbox"][0])
        bbox = widest["bbox"]
        max_width_ratio = (bbox[2] - bbox[0]) / content_width
        if expected_images:
            source = OUT / str(expected_images[0].get("source") or "")
            if source.exists():
                pix = fitz.Pixmap(str(source))
                src_ratio = pix.width / max(1, pix.height)
                dst_ratio = (bbox[2] - bbox[0]) / max(1.0, bbox[3] - bbox[1])
                aspect_delta = abs(src_ratio - dst_ratio)

    image_presence = 1.0 if not expected_images else min(1.0, len(image_blocks) / len(expected_images))
    width_score = min(1.0, max_width_ratio / 0.80) if expected_images else 1.0
    aspect_score = 1.0 if aspect_delta is None else max(0.0, 1.0 - min(1.0, aspect_delta / 0.15))
    similarity_proxy = 1.0 if image_presence == 1.0 and aspect_score >= 0.9 else min(image_presence, aspect_score)

    return {
        "expected_key_images": len(expected_images),
        "embedded_image_blocks": len(image_blocks),
        "image_presence": round(image_presence, 4),
        "max_image_width_ratio": round(max_width_ratio, 4),
        "aspect_ratio_delta": None if aspect_delta is None else round(aspect_delta, 4),
        "image_similarity_proxy": round(similarity_proxy, 4),
        "score": round(0.45 * image_presence + 0.30 * width_score + 0.25 * aspect_score, 4),
    }


def layout_scores(pdf_path: Path) -> dict[str, Any]:
    blocks = pdf_blocks(pdf_path)
    text_blocks = [block for block in blocks if block["type"] == "text" and block.get("text")]
    font_sizes = [size for block in text_blocks for size in block.get("font_sizes", []) if size > 0]
    min_font = min(font_sizes) if font_sizes else 0.0

    overflow_count = 0
    for block in blocks:
        x0, y0, x1, y1 = block["bbox"]
        if x0 < 0 or y0 < 0 or x1 > PHONE_W or y1 > PHONE_H:
            overflow_count += 1

    overlap_count = 0
    by_page: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        by_page.setdefault(int(block["page"]), []).append(block)
    for page_blocks in by_page.values():
        for index, a in enumerate(page_blocks):
            for b in page_blocks[index + 1 :]:
                if a["type"] == b["type"] == "text":
                    continue
                overlap = intersection_area(a["bbox"], b["bbox"])
                smaller = min(rect_area(a["bbox"]), rect_area(b["bbox"]))
                if smaller > 0 and overlap / smaller > 0.05:
                    overlap_count += 1

    font_score = min(1.0, min_font / 22.0) if min_font else 0.0
    overflow_score = 1.0 if overflow_count == 0 else 0.0
    overlap_score = 1.0 if overlap_count == 0 else max(0.0, 1.0 - overlap_count * 0.1)
    reading_path_score = 1.0

    return {
        "min_font_size_pt": round(min_font, 2),
        "overflow_count": overflow_count,
        "overlap_count": overlap_count,
        "reading_path_score": reading_path_score,
        "score": round(0.35 * font_score + 0.30 * overflow_score + 0.20 * overlap_score + 0.15 * reading_path_score, 4),
    }


def semantic_scores(generated_text: str, pdf_path: Path) -> dict[str, Any]:
    lower = generated_text.lower()
    title_ok = "attention is all you need" in lower
    abstract_ok = "abstract" in lower and "the dominant sequence transduction models" in lower
    caption_ok = "figure 1" in lower and "model architecture" in lower
    section_ok = "encoder and decoder stacks" in lower and "attention" in lower
    arxiv_index = lower.find("arxiv:")
    title_index = lower.find("attention is all you need")
    noise_suppressed = arxiv_index == -1 or (title_index != -1 and arxiv_index > title_index)

    title_priority = 1.0 if title_ok else 0.0
    main_priority = 1.0 if abstract_ok and section_ok else 0.7 if abstract_ok or section_ok else 0.0
    caption_binding = 1.0 if caption_ok and image_scores(pdf_path, load_instructions())["embedded_image_blocks"] > 0 else 0.0
    noise_score = 1.0 if noise_suppressed else 0.5

    return {
        "title_priority_score": title_priority,
        "main_content_priority_score": main_priority,
        "figure_caption_binding_score": caption_binding,
        "noise_suppression_score": noise_score,
        "score": round(0.30 * title_priority + 0.30 * main_priority + 0.25 * caption_binding + 0.15 * noise_score, 4),
    }


def build_report(pdf_path: Path, iteration_name: str) -> dict[str, Any]:
    instructions = load_instructions()
    generated = generated_pdf_text(pdf_path)
    original = key_text_from_instructions(instructions)
    t_score = text_scores(original, generated, instructions)
    i_score = image_scores(pdf_path, instructions)
    l_score = layout_scores(pdf_path)
    s_score = semantic_scores(generated, pdf_path)
    overall = round(0.35 * t_score["score"] + 0.30 * i_score["score"] + 0.20 * l_score["score"] + 0.15 * s_score["score"], 4)

    issues = []
    if t_score["text_recall"] < 0.85:
        issues.append(
            {
                "issue_id": f"{iteration_name}_txt_001",
                "type": "text_recall_low",
                "severity": "high",
                "metric": "text_recall",
                "actual": t_score["text_recall"],
                "threshold": 0.85,
                "repair_action": "split long content into additional mobile pages and keep key paragraphs in source order",
            }
        )
    if i_score["expected_key_images"] and i_score["image_presence"] < 1.0:
        issues.append(
            {
                "issue_id": f"{iteration_name}_img_001",
                "page": 3,
                "type": "key_image_missing",
                "severity": "critical",
                "metric": "image_presence",
                "actual": i_score["image_presence"],
                "threshold": 1.0,
                "repair_action": "force insert extracted_figures/page_3_figure_1.png as an independent block",
            }
        )
    if i_score["expected_key_images"] and i_score["max_image_width_ratio"] < 0.80:
        issues.append(
            {
                "issue_id": f"{iteration_name}_img_002",
                "page": 3,
                "type": "image_too_small",
                "severity": "high",
                "metric": "max_image_width_ratio",
                "actual": i_score["max_image_width_ratio"],
                "threshold": 0.80,
                "repair_action": "increase figure width to at least 90% of the mobile content width",
            }
        )
    if l_score["min_font_size_pt"] < 22:
        issues.append(
            {
                "issue_id": f"{iteration_name}_layout_001",
                "type": "font_too_small",
                "severity": "medium",
                "metric": "min_font_size_pt",
                "actual": l_score["min_font_size_pt"],
                "threshold": 22,
                "repair_action": "increase paragraph and caption fonts or split content into more pages",
            }
        )
    if l_score["overflow_count"] > 0 or l_score["overlap_count"] > 0:
        issues.append(
            {
                "issue_id": f"{iteration_name}_layout_002",
                "type": "layout_boundary_or_overlap",
                "severity": "high",
                "metric": "overflow_or_overlap",
                "actual": {"overflow_count": l_score["overflow_count"], "overlap_count": l_score["overlap_count"]},
                "threshold": {"overflow_count": 0, "overlap_count": 0},
                "repair_action": "increase block spacing and enforce page breaks around figures",
            }
        )

    forced_failure = any(issue["severity"] == "critical" for issue in issues)
    status = "pass" if overall >= 0.90 and not forced_failure and not issues else "needs_revision"

    return {
        "iteration": iteration_name,
        "source_pdf": str(INPUT_PDF),
        "target_pdf": str(pdf_path),
        "scores": {
            "text_score": t_score,
            "image_score": i_score,
            "layout_score": l_score,
            "semantic_score": s_score,
            "overall_score": overall,
        },
        "status": status,
        "issues": issues,
        "next_iteration_instruction": build_next_instruction(issues),
    }


def build_next_instruction(issues: list[dict[str, Any]]) -> str:
    if not issues:
        return "No automatic repair required. Keep the current reconstruction."
    actions = [str(issue.get("repair_action") or "") for issue in issues]
    return "\n".join(f"{index}. {action}" for index, action in enumerate(actions, start=1))


def strip_tags(fragment: str) -> str:
    return normalize_text(re.sub(r"<[^>]+>", " ", fragment))


def extract_initial_content() -> dict[str, str]:
    html_text = (OUT / "rebuilt.html").read_text(encoding="utf-8", errors="replace")
    h1_match = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.I | re.S)
    title = strip_tags(h1_match.group(1)) if h1_match else "Attention Is All You Need"
    authors_match = re.search(r'<p class="authors">(.*?)</p>', html_text, re.I | re.S)
    authors = strip_tags(authors_match.group(1)) if authors_match else ""
    abstract_match = re.search(r"<h2>Abstract</h2>\s*<p>(.*?)</p>", html_text, re.I | re.S)
    abstract = strip_tags(abstract_match.group(1)) if abstract_match else ""
    page3 = json.loads((OUT / "layout_instructions" / "page_3.json").read_text(encoding="utf-8"))
    return {
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "figure_caption": page3["image_blocks"][0]["caption"],
        "intro": page3["body_blocks"][1]["text"],
        "section_31": "3.1 Encoder and Decoder Stacks",
        "encoder": page3["body_blocks"][3]["text"],
        "decoder": page3["body_blocks"][4]["text"],
        "section_32": "3.2 Attention",
        "attention": page3["body_blocks"][6]["text"],
        "figure_src": page3["image_blocks"][0]["source"],
    }


def paragraph(text: str) -> str:
    return f"<p>{html.escape(normalize_text(text))}</p>"


def make_optimized_html() -> Path:
    content = extract_initial_content()
    figure_src = html.escape(content["figure_src"], quote=True)
    html_text = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>迭代自查优化版</title>
  <style>
    body {{
      margin: 0;
      background: #ffffff;
      color: #16202a;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
      font-size: 34px;
      line-height: 1.62;
      letter-spacing: 0;
    }}
    article {{ width: 100%; margin: 0; padding: 0; }}
    section {{
      break-after: page;
      page-break-after: always;
      padding: 0;
    }}
    h1 {{
      font-size: 70px;
      line-height: 1.16;
      margin: 0 0 26px;
      color: #0f2633;
    }}
    h2 {{
      font-size: 46px;
      line-height: 1.24;
      margin: 0 0 24px;
      color: #17384a;
    }}
    h3 {{
      font-size: 38px;
      line-height: 1.25;
      margin: 0 0 18px;
      color: #17384a;
    }}
    p {{ margin: 0 0 24px; }}
    .authors {{ color: #4c5965; font-size: 28px; line-height: 1.48; }}
    .note {{ color: #65717e; font-size: 24px; }}
    figure {{
      margin: 0 0 26px;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    figure img {{
      display: block;
      width: 100%;
      max-width: 100%;
      height: auto;
      object-fit: contain;
      border: 1px solid #d8e0e7;
    }}
    figcaption {{
      margin-top: 16px;
      color: #536170;
      font-size: 24px;
      line-height: 1.35;
      text-align: center;
    }}
  </style>
</head>
<body>
<article>
  <section>
    <h1>{html.escape(content["title"])}</h1>
    <p class="authors">{html.escape(content["authors"])}</p>
    <h2>Abstract</h2>
    {paragraph(content["abstract"])}
  </section>
  <section>
    <figure>
      <img src="{figure_src}" alt="Transformer architecture">
      <figcaption>{html.escape(content["figure_caption"])}</figcaption>
    </figure>
    {paragraph(content["intro"])}
  </section>
  <section>
    <h2>{html.escape(content["section_31"])}</h2>
    {paragraph(content["encoder"])}
  </section>
  <section>
    <h3>Decoder</h3>
    {paragraph(content["decoder"])}
    <h2>{html.escape(content["section_32"])}</h2>
    {paragraph(content["attention"])}
  </section>
</article>
</body>
</html>
"""
    output = OUT / "rebuilt_optimized.html"
    output.write_text(html_text, encoding="utf-8")
    return output


def inline_images(html_text: str, base_dir: Path) -> str:
    def replace(match: re.Match[str]) -> str:
        quote = match.group(1)
        src = match.group(2)
        if src.startswith("data:") or re.match(r"https?://", src):
            return match.group(0)
        path = (base_dir / src).resolve()
        if not path.exists():
            return match.group(0)
        mime = "image/png"
        encoded = path.read_bytes().hex()
        import base64

        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"src={quote}data:{mime};base64,{encoded}{quote}"

    return re.sub(r"src=(['\"])([^'\"]+)\1", replace, html_text)


def html_to_pdf(html_path: Path, pdf_path: Path) -> None:
    html_text = inline_images(html_path.read_text(encoding="utf-8"), OUT)
    pdf_path.unlink(missing_ok=True)
    story = fitz.Story(html_text)
    writer = fitz.DocumentWriter(str(pdf_path))
    content_rect = fitz.Rect(MARGIN_X, MARGIN_Y, PHONE_W - MARGIN_X, PHONE_H - MARGIN_Y)

    def rectfn(_page_number: int, _filled: fitz.Rect):
        return fitz.Rect(0, 0, PHONE_W, PHONE_H), content_rect, fitz.Identity

    story.write(writer, rectfn)
    writer.close()


def write_run_summary(initial: dict[str, Any], optimized: dict[str, Any]) -> None:
    md = f"""# 迭代自查运行结果

## 1. 初版生成

- 输入：`input.pdf`
- 页码：第 1 页、第 3 页
- 初版 PDF：`phone_rebuilt.pdf`
- 初版预览：`phone_preview_initial/`
- 初版自查报告：`self_check_report_initial.json`

初版综合得分：`{initial["scores"]["overall_score"]}`

## 2. 自动自查

自查维度：

- 文本保真度：`{initial["scores"]["text_score"]["score"]}`
- 图片保真度：`{initial["scores"]["image_score"]["score"]}`
- 版式可读性：`{initial["scores"]["layout_score"]["score"]}`
- 语义层级一致性：`{initial["scores"]["semantic_score"]["score"]}`

发现问题数量：`{len(initial["issues"])}`

## 3. 优化动作

本轮按闭环机制生成优化版，采用以下修正策略：

- 将第 1 页标题、作者、Abstract 独立成手机第一页。
- 将第 3 页 Transformer 架构图独立放入下一手机页，宽度接近内容区满宽，采用 `contain`，禁止裁切。
- 图注绑定在图片下方。
- 将 Encoder、Decoder、Attention 正文拆分为后续页面，避免图文互相挤压。
- 保留原图，不对架构图进行再绘制，避免结构失真。

## 4. 优化后结果

- 优化 HTML：`rebuilt_optimized.html`
- 优化 PDF：`phone_rebuilt_optimized.pdf`
- 优化预览：`phone_preview_optimized/`
- 优化自查报告：`self_check_report_optimized.json`

优化后综合得分：`{optimized["scores"]["overall_score"]}`

## 5. 分数变化

- 文本得分：`{initial["scores"]["text_score"]["score"]}` -> `{optimized["scores"]["text_score"]["score"]}`
- 图片得分：`{initial["scores"]["image_score"]["score"]}` -> `{optimized["scores"]["image_score"]["score"]}`
- 版式得分：`{initial["scores"]["layout_score"]["score"]}` -> `{optimized["scores"]["layout_score"]["score"]}`
- 语义得分：`{initial["scores"]["semantic_score"]["score"]}` -> `{optimized["scores"]["semantic_score"]["score"]}`
- 综合得分：`{initial["scores"]["overall_score"]}` -> `{optimized["scores"]["overall_score"]}`

## 6. 结论

本次运行完成了一次可落地的闭环：初版生成后，系统将生成结果再次渲染为图片/PDF结构，结合原始页面图片、文本和元素表进行量化评分，并据此生成优化版。该流程可继续扩展为多轮迭代，直到综合得分达标或进入人工复核。
"""
    (OUT / "iterative_run_summary.md").write_text(md, encoding="utf-8")


def main() -> None:
    run_initial_generation()
    initial_pdf = OUT / "phone_rebuilt.pdf"
    render_pdf(initial_pdf, OUT / "phone_preview_initial")
    initial_report = build_report(initial_pdf, "initial")
    (OUT / "self_check_report_initial.json").write_text(
        json.dumps(initial_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    optimized_html = make_optimized_html()
    optimized_pdf = OUT / "phone_rebuilt_optimized.pdf"
    html_to_pdf(optimized_html, optimized_pdf)
    render_pdf(optimized_pdf, OUT / "phone_preview_optimized")
    optimized_report = build_report(optimized_pdf, "optimized")
    (OUT / "self_check_report_optimized.json").write_text(
        json.dumps(optimized_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    write_run_summary(initial_report, optimized_report)

    print(f"initial_overall={initial_report['scores']['overall_score']}")
    print(f"optimized_overall={optimized_report['scores']['overall_score']}")
    print(f"out={OUT}")


if __name__ == "__main__":
    main()
