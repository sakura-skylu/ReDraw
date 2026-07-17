from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


ROOT = Path(__file__).resolve().parent
SOURCE_DIR = ROOT / "multi_asset_reflow" / "sources"
MOBILE_DIR = ROOT / "multi_asset_reflow" / "mobile"
BOOK_OUTPUT_DIR = MOBILE_DIR / "02_book_sequence"
PDF_OUTPUT_DIR = ROOT / "output" / "pdf"

SOURCE_BOOK = SOURCE_DIR / "book_there_is_confusion.png"
PAGE_SIZE = (941, 1672)

# Coordinates are normalized against the complete dust-jacket scan. Slight overlaps
# at the folds deliberately prevent narrow strips of original information being lost.
PANELS = [
    {
        "id": "front_cover",
        "label": "正封面",
        "reading_order": 1,
        "box": (0.527, 0.000, 0.817, 1.000),
    },
    {
        "id": "front_flap",
        "label": "作者折口",
        "reading_order": 2,
        "box": (0.804, 0.000, 1.000, 1.000),
    },
    {
        "id": "spine",
        "label": "书脊",
        "reading_order": 3,
        "box": (0.458, 0.000, 0.545, 1.000),
    },
    {
        "id": "back_cover",
        "label": "封底推荐",
        "reading_order": 4,
        "box": (0.185, 0.000, 0.475, 1.000),
    },
    {
        "id": "back_flap",
        "label": "书评折口",
        "reading_order": 5,
        "box": (0.000, 0.000, 0.198, 1.000),
    },
]


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        Path("C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size=size)
    return ImageFont.load_default()


def normalized_box(image: Image.Image, box: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
    left, top, right, bottom = box
    return (
        round(left * image.width),
        round(top * image.height),
        round(right * image.width),
        round(bottom * image.height),
    )


def validate_full_width_coverage() -> None:
    intervals = sorted((float(panel["box"][0]), float(panel["box"][2])) for panel in PANELS)
    if intervals[0][0] > 0.0 or intervals[-1][1] < 1.0:
        raise ValueError("Panel definitions do not cover both outer edges of the source page")
    covered_until = intervals[0][1]
    for left, right in intervals[1:]:
        if left > covered_until:
            raise ValueError(f"Uncovered horizontal source interval: {covered_until:.4f}-{left:.4f}")
        covered_until = max(covered_until, right)


def make_mobile_page(panel_image: Image.Image, label: str, index: int, total: int) -> Image.Image:
    width, height = PAGE_SIZE
    page = Image.new("RGB", PAGE_SIZE, "#17130f")
    draw = ImageDraw.Draw(page)

    title_font = load_font(34, bold=True)
    meta_font = load_font(19)
    header_top = 27
    draw.text((38, header_top), label, fill="#f0d6a6", font=title_font)
    progress = f"原书衣阅读顺序  {index}/{total}"
    progress_box = draw.textbbox((0, 0), progress, font=meta_font)
    draw.text(
        (width - 38 - (progress_box[2] - progress_box[0]), header_top + 10),
        progress,
        fill="#bda77d",
        font=meta_font,
    )

    image_area = (38, 92, width - 38, height - 82)
    area_width = image_area[2] - image_area[0]
    area_height = image_area[3] - image_area[1]
    fitted = ImageOps.contain(panel_image, (area_width, area_height), method=Image.Resampling.LANCZOS)
    x = image_area[0] + (area_width - fitted.width) // 2
    y = image_area[1] + (area_height - fitted.height) // 2

    # A restrained frame separates the historical paper edge from the dark reader UI.
    draw.rounded_rectangle(
        (x - 7, y - 7, x + fitted.width + 6, y + fitted.height + 6),
        radius=10,
        fill="#30271d",
        outline="#6e5a3f",
        width=2,
    )
    page.paste(fitted, (x, y))

    dot_y = height - 42
    dot_gap = 27
    start_x = width // 2 - dot_gap * (total - 1) // 2
    for dot_index in range(total):
        radius = 5 if dot_index == index - 1 else 3
        color = "#e7c17b" if dot_index == index - 1 else "#665641"
        cx = start_x + dot_index * dot_gap
        draw.ellipse((cx - radius, dot_y - radius, cx + radius, dot_y + radius), fill=color)
    return page


def image_page_size(image: Image.Image, max_width: float = 864.0, max_height: float = 864.0) -> tuple[float, float]:
    scale = min(max_width / image.width, max_height / image.height)
    return image.width * scale, image.height * scale


def write_image_pdf(images: list[Path], destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(destination), pageCompression=1)
    pdf.setTitle(destination.stem.replace("_", " "))
    pdf.setAuthor("Logical pagination prototype")
    for image_path in images:
        with Image.open(image_path) as image:
            image = image.convert("RGB")
            page_width, page_height = image_page_size(image)
            encoded = BytesIO()
            image.save(encoded, format="JPEG", quality=94, subsampling=0, optimize=True)
            encoded.seek(0)
        pdf.setPageSize((page_width, page_height))
        pdf.drawImage(
            ImageReader(encoded),
            0,
            0,
            width=page_width,
            height=page_height,
            preserveAspectRatio=True,
            mask="auto",
        )
        pdf.showPage()
    pdf.save()


def main() -> None:
    validate_full_width_coverage()
    BOOK_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    PDF_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    with Image.open(SOURCE_BOOK) as source:
        source = source.convert("RGB")
        generated_pages: list[Path] = []
        manifest_panels: list[dict[str, object]] = []
        for panel in PANELS:
            crop_box = normalized_box(source, panel["box"])
            crop = source.crop(crop_box)
            page = make_mobile_page(
                crop,
                str(panel["label"]),
                int(panel["reading_order"]),
                len(PANELS),
            )
            path = BOOK_OUTPUT_DIR / f"{panel['reading_order']:02d}_{panel['id']}.png"
            page.save(path, format="PNG", optimize=True)
            generated_pages.append(path)
            manifest_panels.append(
                {
                    **panel,
                    "pixel_box": crop_box,
                    "output": str(path.relative_to(ROOT)).replace("\\", "/"),
                    "content_policy": "lossless_panel_crop_no_generated_text",
                }
            )

    manifest = {
        "source": str(SOURCE_BOOK.relative_to(ROOT)).replace("\\", "/"),
        "strategy": "logical_panel_pagination",
        "page_size": PAGE_SIZE,
        "reading_order": [panel["id"] for panel in PANELS],
        "panels": manifest_panels,
    }
    (BOOK_OUTPUT_DIR / "pagination_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    write_image_pdf(generated_pages, PDF_OUTPUT_DIR / "book_logical_mobile_sequence.pdf")

    comparison_images = [
        SOURCE_DIR / "poster_boob_mcnutt.jpg",
        MOBILE_DIR / "01_poster_mobile_9x16.png",
        SOURCE_DIR / "book_there_is_confusion_working.jpg",
        *generated_pages,
        SOURCE_DIR / "comic_tarzan_first_strips.jpg",
        MOBILE_DIR / "03_comic_mobile_9x16.png",
        SOURCE_DIR / "illustration_panoramic_estate.jpg",
        MOBILE_DIR / "04_illustration_mobile_9x16.png",
    ]
    write_image_pdf(comparison_images, PDF_OUTPUT_DIR / "output_logical_pagination_optimized.pdf")

    print(f"Generated {len(generated_pages)} book pages in {BOOK_OUTPUT_DIR}")
    print(f"Standalone PDF: {PDF_OUTPUT_DIR / 'book_logical_mobile_sequence.pdf'}")
    print(f"Comparison PDF: {PDF_OUTPUT_DIR / 'output_logical_pagination_optimized.pdf'}")


if __name__ == "__main__":
    main()
