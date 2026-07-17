from __future__ import annotations

import json
from pathlib import Path

import fitz


ROOT = Path(__file__).resolve().parent
MODEL_DIR = ROOT / "output_three_model_hybrid"
OUTPUT_DIR = ROOT / "output" / "pdf"
OUTPUT_PDF = OUTPUT_DIR / "three_examples_manual_vs_model_hybrid.pdf"
OUTPUT_REPORT = MODEL_DIR / "manual_vs_model_findings.md"
PAGE_W = 1260
PAGE_H = 2800
MARGIN = 88


def font_path(bold: bool = False) -> Path | None:
    names = (
        ("Noto Sans SC Bold (TrueType).otf", "msyhbd.ttc", "arialbd.ttf")
        if bold
        else ("Noto Sans SC (TrueType).otf", "msyh.ttc", "arial.ttf")
    )
    for name in names:
        path = Path("C:/Windows/Fonts") / name
        if path.exists():
            return path
    return None


REGULAR = font_path(False)
BOLD = font_path(True)


def register_fonts(page: fitz.Page) -> tuple[str, str]:
    regular_name = "comparison_regular" if REGULAR else "helv"
    bold_name = "comparison_bold" if BOLD else "hebo"
    if REGULAR:
        page.insert_font(fontname=regular_name, fontfile=str(REGULAR))
    if BOLD:
        page.insert_font(fontname=bold_name, fontfile=str(BOLD))
    return regular_name, bold_name


def add_title_page(doc: fitz.Document, title: str, subtitle: str, body: str) -> None:
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    regular, bold = register_fonts(page)
    page.draw_rect(page.rect, color=None, fill=(0.97, 0.965, 0.94))
    page.insert_textbox(
        fitz.Rect(MARGIN, 350, PAGE_W - MARGIN, 720),
        title,
        fontsize=62,
        lineheight=1.25,
        fontname=bold,
        color=(0.12, 0.16, 0.18),
    )
    page.insert_textbox(
        fitz.Rect(MARGIN, 760, PAGE_W - MARGIN, 980),
        subtitle,
        fontsize=31,
        lineheight=1.45,
        fontname=regular,
        color=(0.38, 0.39, 0.36),
    )
    page.insert_textbox(
        fitz.Rect(MARGIN, 1060, PAGE_W - MARGIN, 2350),
        body,
        fontsize=28,
        lineheight=1.65,
        fontname=regular,
        color=(0.18, 0.21, 0.22),
    )


def add_image_page(doc: fitz.Document, image_path: Path, label: str) -> None:
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    regular, bold = register_fonts(page)
    page.insert_text((MARGIN, 70), label, fontsize=28, fontname=bold, color=(0.18, 0.22, 0.24))
    pix = fitz.Pixmap(str(image_path))
    max_w = PAGE_W - MARGIN * 2
    max_h = PAGE_H - 210
    scale = min(max_w / max(pix.width, 1), max_h / max(pix.height, 1))
    width = pix.width * scale
    height = pix.height * scale
    x = (PAGE_W - width) / 2
    y = 125 + (max_h - height) / 2
    page.insert_image(fitz.Rect(x, y, x + width, y + height), filename=str(image_path), keep_proportion=True)
    page.insert_text(
        (MARGIN, PAGE_H - 55),
        "原始像素内容保持不变",
        fontsize=18,
        fontname=regular,
        color=(0.48, 0.49, 0.47),
    )


def model_pages_for_source(plan: dict, source_page: int) -> list[int]:
    return [
        int(page["output_page"]) - 1
        for page in plan.get("rendered_pages", [])
        if source_page in page.get("source_pages", [])
    ]


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    plan = json.loads((MODEL_DIR / "layout_plan.json").read_text(encoding="utf-8"))
    model_pdf = fitz.open(MODEL_DIR / "hybrid_rebuilt.pdf")
    doc = fitz.open()

    add_title_page(
        doc,
        "三类横版素材：人工方案 vs 模型混合方案",
        "Qwen 多模态分析与分页规划 + 确定性裁切排版 + 完整性校验",
        (
            "对照方式\n\n"
            "人工方案：人工判断阅读顺序和视觉重点，再生成手机页。\n\n"
            "模型混合方案：模型识别素材类型和逻辑区域，输出归一化裁切坐标；程序执行原图裁切，"
            "禁止模型改写原稿文字；最后检查所有原始区域是否被覆盖。\n\n"
            "本次模型结果：海报 1 页、书衣 5 页、漫画 10 页。"
        ),
    )

    examples = [
        {
            "name": "示例 1 · 海报",
            "source": ROOT / "multi_asset_reflow" / "sources" / "poster_boob_mcnutt.jpg",
            "manual": [ROOT / "multi_asset_reflow" / "mobile" / "01_poster_mobile_9x16.png"],
            "source_page": 1,
            "finding": "模型选择保留整张原海报；人工方案进行了更明显的竖版视觉重构。",
        },
        {
            "name": "示例 2 · 书衣",
            "source": ROOT / "multi_asset_reflow" / "sources" / "book_there_is_confusion_working.jpg",
            "manual": sorted((ROOT / "multi_asset_reflow" / "mobile" / "02_book_sequence").glob("*.png")),
            "source_page": 2,
            "finding": "两种方案均拆成 5 页；人工方案的折线边界和面板命名更准确，模型方案依赖覆盖重叠避免漏字。",
        },
        {
            "name": "示例 3 · 漫画",
            "source": ROOT / "multi_asset_reflow" / "sources" / "comic_tarzan_first_strips.jpg",
            "manual": [ROOT / "multi_asset_reflow" / "mobile" / "03_comic_mobile_9x16.png"],
            "source_page": 3,
            "finding": "模型按两行五格拆成 10 页，逐格文字更易读；人工方案压成单页，浏览更快但细节字号更小。",
        },
    ]

    report_lines = ["# 三个示例：人工方案与模型混合方案对比", ""]
    for example in examples:
        model_pages = model_pages_for_source(plan, int(example["source_page"]))
        add_title_page(
            doc,
            str(example["name"]),
            f"人工 {len(example['manual'])} 页 / 模型 {len(model_pages)} 页",
            str(example["finding"]),
        )
        add_image_page(doc, Path(example["source"]), f"{example['name']} · 原始素材")
        for index, manual_path in enumerate(example["manual"], start=1):
            add_image_page(doc, Path(manual_path), f"人工方案 · {index}/{len(example['manual'])}")
        for page_index in model_pages:
            doc.insert_pdf(model_pdf, from_page=page_index, to_page=page_index)
        report_lines.extend(
            [
                f"## {example['name']}",
                "",
                f"- 人工页数：{len(example['manual'])}",
                f"- 模型页数：{len(model_pages)}",
                f"- 观察：{example['finding']}",
                "",
            ]
        )

    doc.set_metadata(
        {
            "title": "Three examples - manual vs model hybrid pagination",
            "subject": "Visual comparison of deterministic manual and multimodal planned mobile layouts",
            "creator": "Hybrid PDF reflow prototype",
        }
    )
    doc.save(OUTPUT_PDF, garbage=4, deflate=True)
    doc.close()
    model_pdf.close()
    OUTPUT_REPORT.write_text("\n".join(report_lines), encoding="utf-8")
    print(OUTPUT_PDF)
    print(OUTPUT_REPORT)


if __name__ == "__main__":
    main()
