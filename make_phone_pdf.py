from __future__ import annotations

import base64
import gc
import mimetypes
import re
import tempfile
import time
import urllib.parse
from pathlib import Path

import fitz


OUT_DIR = Path("output")
HTML_PATH = OUT_DIR / "rebuilt.html"
PDF_PATH = OUT_DIR / "phone_rebuilt.pdf"
PREVIEW_DIR = OUT_DIR / "phone_pdf_preview"
PAGE_W = 1260
PAGE_H = 2800
MARGIN_X = 88
MARGIN_Y = 96
PDF_EXPORT_CSS = """
<style>
  body {
    padding: 0;
    background: #ffffff;
    font-size: 36px;
    line-height: 1.72;
  }
  article {
    width: 100%;
    max-width: none;
    margin: 0;
    padding: 0;
    border: 0;
    border-radius: 0;
    box-shadow: none;
  }
  h1 {
    font-size: 72px;
    margin: 0 0 34px;
    padding-bottom: 24px;
  }
  h2 {
    font-size: 48px;
    margin: 64px 0 28px;
    padding-left: 22px;
    border-left-width: 8px;
  }
  h3 {
    font-size: 40px;
    margin: 48px 0 22px;
  }
  p {
    margin: 0 0 28px;
  }
  li {
    margin-bottom: 16px;
  }
  figure {
    margin: 42px 0 48px;
    break-before: page;
    page-break-before: always;
    break-inside: avoid;
    page-break-inside: avoid;
  }
  figure img,
  p > img {
    display: block;
    width: 1000px;
    max-width: 1000px;
    max-height: 1500px;
    object-fit: contain;
  }
  figcaption {
    margin-top: 16px;
    font-size: 28px;
  }
  .table-scroll {
    margin: 34px 0;
    overflow: visible;
  }
  table {
    min-width: 0;
    font-size: 25px;
  }
  th, td {
    padding: 12px 14px;
  }
  pre {
    font-size: 28px;
  }
</style>
"""


def image_to_data_uri(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def inline_local_images(html_text: str, out_dir: Path) -> str:
    base_dir = out_dir.resolve()

    def replace_src(match: re.Match[str]) -> str:
        quote = match.group(1)
        src = match.group(2)
        parsed = urllib.parse.urlparse(src)
        if parsed.scheme in {"data", "http", "https"} or parsed.netloc:
            return match.group(0)

        relative_path = urllib.parse.unquote(parsed.path)
        image_path = (base_dir / relative_path).resolve()
        try:
            image_path.relative_to(base_dir)
        except ValueError:
            return match.group(0)

        if not image_path.exists() or not image_path.is_file():
            return match.group(0)
        return f"src={quote}{image_to_data_uri(image_path)}{quote}"

    return re.sub(r"src=(['\"])([^'\"]+)\1", replace_src, html_text)


def extract_title(html_text: str) -> str:
    match = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return "Document mobile reading edition"
    title = re.sub(r"<[^>]+>", "", match.group(1))
    title = re.sub(r"\s+", " ", title).strip()
    return title or "Document mobile reading edition"


def add_pdf_export_css(html_text: str) -> str:
    if "</head>" not in html_text:
        return PDF_EXPORT_CSS + html_text
    return html_text.replace("</head>", f"{PDF_EXPORT_CSS}\n</head>", 1)


def make_pdf(out_dir: Path = OUT_DIR) -> Path:
    html_path = out_dir / "rebuilt.html"
    if not html_path.exists():
        raise FileNotFoundError(f"Missing {html_path}. Run main.py to generate the rebuilt phone HTML first.")

    html_text = html_path.read_text(encoding="utf-8", errors="replace")
    html_text = inline_local_images(html_text, out_dir)
    html_text = add_pdf_export_css(html_text)
    title = extract_title(html_text)

    temp_file = tempfile.NamedTemporaryFile(
        prefix="phone_rebuilt_",
        suffix=".tmp.pdf",
        delete=False,
    )
    content_pdf_path = Path(temp_file.name)
    temp_file.close()
    pdf_path = out_dir / PDF_PATH.name
    content_pdf_path.unlink(missing_ok=True)
    pdf_path.unlink(missing_ok=True)

    story = fitz.Story(html_text)
    writer = fitz.DocumentWriter(str(content_pdf_path))
    content_rect = fitz.Rect(MARGIN_X, MARGIN_Y, PAGE_W - MARGIN_X, PAGE_H - MARGIN_Y)

    def rectfn(_page_number: int, _filled: fitz.Rect) -> tuple[fitz.Rect, fitz.Rect, fitz.Matrix]:
        mediabox = fitz.Rect(0, 0, PAGE_W, PAGE_H)
        return mediabox, content_rect, fitz.Identity

    story.write(writer, rectfn)
    writer.close()

    doc = fitz.open(content_pdf_path)
    doc.set_metadata(
        {
            "title": f"{title} - mobile reading edition",
            "subject": "Phone-sized document rebuilt from page images",
            "creator": "Generic document page-image rebuild prototype",
        }
    )
    doc.save(pdf_path)
    doc.close()
    del doc
    gc.collect()
    for _ in range(8):
        try:
            content_pdf_path.unlink(missing_ok=True)
            break
        except PermissionError:
            time.sleep(0.15)
    return pdf_path


def render_preview(out_dir: Path = OUT_DIR) -> Path:
    pdf_path = out_dir / PDF_PATH.name
    if not pdf_path.exists():
        raise FileNotFoundError(f"Missing {pdf_path}")

    preview_dir = out_dir / PREVIEW_DIR.name
    preview_dir.mkdir(parents=True, exist_ok=True)
    for old_preview in preview_dir.glob("preview_page_*.png"):
        old_preview.unlink()

    doc = fitz.open(pdf_path)
    for index in range(min(15, doc.page_count)):
        pix = doc[index].get_pixmap(matrix=fitz.Matrix(0.35, 0.35), alpha=False)
        pix.save(preview_dir / f"preview_page_{index + 1}.png")
    doc.close()
    return preview_dir


if __name__ == "__main__":
    pdf_path = make_pdf()
    preview_dir = render_preview()
    print(f"生成完成：{pdf_path}")
    print(f"预览目录：{preview_dir}")
