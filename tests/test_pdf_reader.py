import base64
import io
import unittest
from unittest.mock import patch

from PIL import Image

from pdf_reader import read_pdf_page
from result_limits import MAX_RESULT_BYTES


def sample_pdf(text):
    stream = f"BT /F1 12 Tf 12 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 300] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = len(data)
    data.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        data.extend(f"{offset:010} 00000 n \n".encode())
    data.extend(f"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF".encode())
    return bytes(data)


class PdfReaderTests(unittest.TestCase):
    def test_text_continuation(self):
        with patch("result_limits.TEXT_LIMIT", 5):
            data = sample_pdf("Hello world")
            first, = read_pdf_page(data, 1, False, 0).content
            second, = read_pdf_page(data, 1, False, 5).content
            self.assertIn("offset=5", first.text)
            self.assertTrue(first.text.endswith("Hello"))
            self.assertTrue(second.text.endswith(" worl"))

    def test_scan_and_explicit_visual_read_return_native_images(self):
        for text, render in [("", False), ("Typed label", True)]:
            with self.subTest(text=text):
                header, image = read_pdf_page(sample_pdf(text), 1, render, 0).content
                self.assertIn("Page 1 of 1", header.text)
                self.assertEqual(image.type, "image")
                with Image.open(io.BytesIO(base64.b64decode(image.data))) as page:
                    self.assertLessEqual(max(page.size), 1600)
                    self.assertEqual(page.format, "JPEG")

    def test_invalid_page_file_and_offset(self):
        data = sample_pdf("Hello")
        for args in [(data, 0, False, 0), (data, 2, False, 0), (b"oops", 1, False, 0),
                     (data, 1, False, -1), (data, 1, False, 100), (data, 1, True, 1)]:
            with self.subTest(args=args[1:]), self.assertRaises(ValueError):
                read_pdf_page(*args)

    def test_detailed_scan_and_zoom_fit_the_serialized_result_limit(self):
        with io.BytesIO() as pdf, Image.effect_noise((1300, 1600), 80) as scan:
            scan.save(pdf, format="PDF")
            for region in ("", "24"):
                result = read_pdf_page(pdf.getvalue(), 1, False, 0, region)
                self.assertEqual(result.content[1].type, "image")
                self.assertLessEqual(len(result.model_dump_json().encode()), MAX_RESULT_BYTES)
                if region:
                    self.assertIn("region 24", result.content[0].text)
