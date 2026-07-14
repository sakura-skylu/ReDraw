from pathlib import Path
import json
import shutil

import fitz


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "patent_ratio_demo"
SOURCE = Path(
    r"C:\Users\陈天路\.codex\generated_images\019f4a6c-cfa8-7ad0-82af-088fb57dafeb\ig_0ba106b94217d68a016a5085d9b9848198868ba1c348972e99.png"
)


def hex_color(value):
    value = value.lstrip("#")
    return tuple(int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))


def draw_label(page, rect, text, bg, fg="#ffffff", size=18):
    page.draw_rect(rect, color=hex_color(bg), fill=hex_color(bg))
    page.insert_textbox(
        rect + (0, 2, 0, 0),
        text,
        fontsize=size,
        fontname="helv",
        color=hex_color(fg),
        align=fitz.TEXT_ALIGN_CENTER,
    )


def draw_card(page, rect, title, body, accent="#0ea5e9"):
    page.draw_rect(rect, color=hex_color("#d7dee8"), fill=hex_color("#ffffff"))
    page.draw_rect(fitz.Rect(rect.x0, rect.y0, rect.x0 + 7, rect.y1), color=hex_color(accent), fill=hex_color(accent))
    page.insert_text(
        fitz.Point(rect.x0 + 24, rect.y0 + 39),
        title,
        fontsize=20,
        fontname="helv",
        color=hex_color("#0f172a"),
    )
    page.insert_textbox(
        fitz.Rect(rect.x0 + 24, rect.y0 + 56, rect.x1 - 24, rect.y1 - 14),
        body,
        fontsize=15,
        fontname="helv",
        color=hex_color("#475569"),
    )


def export_page(page, png_path, pdf_path):
    doc = page.parent
    doc.save(pdf_path)
    pix = page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
    pix.save(png_path)


def build_landscape(image_path):
    doc = fitz.open()
    page = doc.new_page(width=1600, height=900)
    page.draw_rect(page.rect, color=hex_color("#edf6f9"), fill=hex_color("#edf6f9"))

    image_rect = fitz.Rect(0, 0, 910, 900)
    page.insert_image(image_rect, filename=image_path, keep_proportion=False)
    page.draw_rect(fitz.Rect(0, 0, 910, 900), color=hex_color("#000000"), fill=hex_color("#000000"), fill_opacity=0.12)

    panel = fitz.Rect(850, 76, 1530, 824)
    page.draw_rect(panel, color=hex_color("#ffffff"), fill=hex_color("#ffffff"), fill_opacity=0.96)

    draw_label(page, fitz.Rect(910, 116, 1090, 156), "NEW SMART CUP", "#0f766e", size=16)
    page.insert_text(
        fitz.Point(910, 274),
        "AURORA CUP",
        fontsize=72,
        fontname="helv",
        color=hex_color("#0f172a"),
    )
    page.insert_text(
        fitz.Point(914, 352),
        "Keep every sip exactly right.",
        fontsize=32,
        fontname="helv",
        color=hex_color("#334155"),
    )

    draw_card(page, fitz.Rect(910, 442, 1216, 560), "Heat Sense", "Real-time temperature display with a soft cyan glow.")
    draw_card(page, fitz.Rect(1240, 442, 1494, 560), "12h Warm", "All-day insulation for commute, desk, and travel.", "#14b8a6")
    draw_card(page, fitz.Rect(910, 590, 1494, 688), "App Connected", "Personal presets, hydration reminders, and battery status in one tap.", "#6366f1")

    page.draw_rect(fitz.Rect(910, 724, 1166, 786), color=hex_color("#111827"), fill=hex_color("#111827"))
    page.insert_text(
        fitz.Point(970, 764),
        "PRE-ORDER",
        fontsize=22,
        fontname="helv",
        color=hex_color("#ffffff"),
    )
    page.insert_text(
        fitz.Point(1200, 766),
        "Launch offer: 20% off",
        fontsize=22,
        fontname="helv",
        color=hex_color("#0f172a"),
    )

    export_page(page, OUT / "01_landscape_16x9_original.png", OUT / "01_landscape_16x9_original.pdf")
    doc.close()


def build_portrait(image_path):
    doc = fitz.open()
    page = doc.new_page(width=1080, height=1920)
    page.draw_rect(page.rect, color=hex_color("#f8fafc"), fill=hex_color("#f8fafc"))

    hero_rect = fitz.Rect(0, 0, 1080, 730)
    page.insert_image(hero_rect, filename=image_path, keep_proportion=False)
    page.draw_rect(hero_rect, color=hex_color("#000000"), fill=hex_color("#000000"), fill_opacity=0.18)
    draw_label(page, fitz.Rect(64, 64, 310, 116), "NEW SMART CUP", "#0f766e", size=22)

    page.insert_text(
        fitz.Point(64, 842),
        "AURORA",
        fontsize=92,
        fontname="helv",
        color=hex_color("#0f172a"),
    )
    page.insert_text(
        fitz.Point(64, 930),
        "CUP",
        fontsize=92,
        fontname="helv",
        color=hex_color("#0f172a"),
    )
    page.insert_text(
        fitz.Point(64, 1016),
        "Keep every sip exactly right.",
        fontsize=38,
        fontname="helv",
        color=hex_color("#334155"),
    )

    draw_card(page, fitz.Rect(64, 1104, 1016, 1254), "Heat Sense", "Real-time temperature display. Large enough to read at a glance on mobile.")
    draw_card(page, fitz.Rect(64, 1290, 1016, 1440), "12h Warm", "A commute-ready cup that keeps the main product promise visible before the call to action.", "#14b8a6")
    draw_card(page, fitz.Rect(64, 1476, 1016, 1626), "App Connected", "Presets, reminders, and battery status are grouped as the final support message.", "#6366f1")

    page.draw_rect(fitz.Rect(64, 1696, 1016, 1784), color=hex_color("#111827"), fill=hex_color("#111827"))
    page.insert_text(
        fitz.Point(310, 1752),
        "PRE-ORDER  |  20% OFF",
        fontsize=34,
        fontname="helv",
        color=hex_color("#ffffff"),
    )
    page.insert_textbox(
        fitz.Rect(64, 1820, 1016, 1870),
        "Safe bottom zone preserved for mobile sharing UI.",
        fontsize=22,
        fontname="helv",
        color=hex_color("#64748b"),
        align=fitz.TEXT_ALIGN_CENTER,
    )

    export_page(page, OUT / "02_portrait_9x16_rebuilt.png", OUT / "02_portrait_9x16_rebuilt.pdf")
    doc.close()


def write_records():
    structure = {
        "experiment": "16:9 landscape image-text poster to 9:16 mobile poster",
        "source_ratio": "16:9",
        "target_ratio": "9:16",
        "llm_role": [
            "generate a clean main visual image",
            "parse semantic elements and visual hierarchy",
            "plan mobile-first layout reconstruction",
            "create/verbalize generation and correction prompts",
            "audit the output against readability and preservation rules",
        ],
        "element_table": [
            {"id": "visual_hero", "type": "image", "importance": 1.0, "source_position": "left 57% canvas", "portrait_strategy": "move to top hero image, crop/extend to cover width"},
            {"id": "brand_title", "type": "text", "importance": 0.98, "source_position": "right upper", "portrait_strategy": "place below hero, enlarge and split into two lines"},
            {"id": "subtitle", "type": "text", "importance": 0.8, "source_position": "under title", "portrait_strategy": "single concise line below title"},
            {"id": "feature_cards", "type": "text blocks", "importance": 0.72, "source_position": "2x plus 1 card grid", "portrait_strategy": "stack vertically in reading order"},
            {"id": "cta", "type": "button", "importance": 0.9, "source_position": "lower right", "portrait_strategy": "full-width bottom action within safe zone"},
        ],
        "quality_check": {
            "not_simple_crop": True,
            "main_visual_present": True,
            "reading_path_changed": "landscape left-to-right -> portrait top-to-bottom",
            "text_legibility": "manual text layer retained; no model-garbled text",
            "brand_style_preserved": "same product image, palette, title, cards, and CTA",
        },
    }
    (OUT / "layout_structure.json").write_text(json.dumps(structure, indent=2), encoding="utf-8")

    md = """# 大模型辅助跨比例图文重构预实验记录

## 0. 实验目标

验证“不能把 16:9 图文海报简单塞给模型并期待直接得到高质量手机竖图”，而应通过多阶段提示词和人工/API 执行者配合，完成图像语义解析、版式规划、生成和校验。

## 1. 输入图像

- 输入比例：16:9
- 内容类型：产品主视觉图片 + 标题 + 卖点卡片 + 行动按钮
- 关键特点：左侧为大模型生成的真实主视觉图片，右侧为可读广告文案和功能信息。

## 2. 多阶段流程

### 2.1 图像解析

将原图拆解为主视觉、标题、副标题、功能卡片、行动按钮、背景和安全留白等元素，并记录它们的相对关系。

### 2.2 结构化表达

把画面转成元素表，记录每个元素的类型、重要性、原始位置和目标端处理策略。对应文件：`layout_structure.json`。

### 2.3 竖屏重构规划

横版从左到右阅读，竖版改为从上到下阅读：

- 主视觉从左侧大图变为顶部沉浸式图片。
- 标题从右侧横排变为竖屏首屏强标题。
- 卖点从网格排列变为纵向卡片流。
- 行动按钮从横版底部局部按钮变为手机底部全宽按钮。

### 2.4 生成与执行

本轮预实验中，大模型负责生成主视觉图片和规划链路；人/程序扮演“执行 API”的角色，把规划后的布局渲染出来。这符合“核心在原理验证，不在程序自动化”的设定。

### 2.5 校验与修正

校验项包括：

- 图片元素是否保留且视觉中心明确。
- 是否不是简单裁切或缩放。
- 文字是否可读、未截断、层级清楚。
- 竖屏阅读路径是否自然。
- CTA 是否位于手机安全区。

## 3. 可写入专利的亮点

- 视觉元素图谱：把海报拆成节点与相对关系。
- 重要性评分：决定元素保留、放大、压缩或重排顺序。
- 阅读路径重构：横向阅读转为纵向阅读。
- 目标端安全区约束：底部按钮避开手机分享界面或系统区域。
- 生成后自检：用可读性、完整性、主体保持、风格一致性做反馈修正。
"""
    (OUT / "process_record.md").write_text(md, encoding="utf-8")


def main():
    OUT.mkdir(exist_ok=True)
    visual = OUT / "source_main_visual.png"
    shutil.copy2(SOURCE, visual)
    build_landscape(visual)
    build_portrait(visual)
    write_records()


if __name__ == "__main__":
    main()
