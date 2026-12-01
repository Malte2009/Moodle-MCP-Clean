"""Read one Moodle PDF page into a bounded model-facing result."""

import base64
import io
import math
import threading

import pypdfium2 as pdfium
from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image
from result_limits import MAX_RESULT_BYTES, text_page

MAX_IMAGE_EDGE = 1600
# PDFium requires serialized access even for independent documents.
_pdfium_lock = threading.Lock()


def read_pdf_page(data: bytes, page: int, render: bool, offset: int, region: str = "") -> CallToolResult:
    if len(region) > 4 or any(digit not in "1234" for digit in region):
        raise ValueError("Use up to four quadrant digits (1=upper left, 2=upper right, 3=lower left, 4=lower right).")
    render = render or bool(region)
    if page < 1 or offset < 0 or (render and offset):
        raise ValueError("Use a positive page number and a nonnegative text offset. Images require offset=0.")
    with _pdfium_lock:
        try:
            document = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as exc:
            raise ValueError("Cannot open this PDF. It may be damaged, encrypted, or a different file type.") from exc
        with document:
            if page > len(document):
                raise ValueError(f"This PDF has {len(document)} pages. Choose a page in that range.")
            header = f"Page {page} of {len(document)}"
            pdf_page = document[page - 1]
            if not render:
                text = pdf_page.get_textpage().get_text_bounded().replace("\r\n", "\n")
                if offset and offset >= len(text):
                    raise ValueError("The text offset is beyond the end of this page.")
                if text.strip():
                    return CallToolResult(content=[TextContent(type="text", text=header + "\n" + text_page(text, offset))])

            width, height = pdf_page.get_size()
            if not all(math.isfinite(edge) and edge > 0 for edge in (width, height)):
                raise ValueError("This page has invalid dimensions.")
            bitmap = pdf_page.render(scale=min(3, MAX_IMAGE_EDGE / max(width, height)))
            try:
                with bitmap.to_pil() as image:
                    tile = image.convert("RGB")
                    for digit in region:
                        w, h = tile.size
                        mid_x, mid_y = w // 2, h // 2
                        right, bottom = digit in "24", digit in "34"
                        tile = tile.crop((mid_x if right else 0, mid_y if bottom else 0,
                                          w if right else max(1, mid_x), h if bottom else max(1, mid_y)))
                    while True:
                        with io.BytesIO() as output:
                            tile.save(output, format="JPEG", quality=80, optimize=True)
                            if output.tell() <= (MAX_RESULT_BYTES - 1024) * 3 // 4:
                                encoded = base64.b64encode(output.getvalue()).decode("ascii")
                                break
                        tile = tile.resize(tuple(max(1, n * 3 // 4) for n in tile.size), Image.Resampling.LANCZOS)
            finally:
                bitmap.close()
            return CallToolResult(content=[
                TextContent(type="text", text=header + (f", region {region}" if region else "") +
                            ". For more detail, append a quadrant to region (1=UL, 2=UR, 3=LL, 4=LR; max 4 digits)."),
                ImageContent(type="image", mimeType="image/jpeg", data=encoded),
            ])
