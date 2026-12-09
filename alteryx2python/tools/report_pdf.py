"""Validate native page settings and render the supported report blocks to PDF."""
from __future__ import annotations

import base64
import html
import io
import math
import re


def pdf_page_options(settings):
    raw = settings.get("paper_type") or {}
    try:
        width, height, left, right, top, bottom = (
            float(raw.get(key, default)) for key, default in
            (("Width", 612), ("Height", 792), ("Left", 36), ("Right", 36), ("Top", 36), ("Bottom", 36))
        )
    except (TypeError, ValueError):
        raise ValueError("PDF page dimensions and margins must be numeric points") from None
    portrait = settings.get("portrait_mode")
    if (portrait is True and width > height) or (portrait is False and width < height):
        width, height = height, width
    if (not all(math.isfinite(x) and 0 <= x <= 14400 for x in (width, height, left, right, top, bottom))
            or width <= left + right or height <= top + bottom):
        raise ValueError("PDF margins leave no usable printable area")
    style = settings.get("text_style") or {}
    font_name = str(style.get("FontName") or "Helvetica").casefold()
    font = {"times new roman": "Times-Roman", "times-roman": "Times-Roman", "times": "Times-Roman",
            "verdana": "Helvetica", "arial": "Helvetica", "calibri": "Helvetica", "helvetica": "Helvetica",
            "microsoft sans serif": "Helvetica", "tahoma": "Helvetica", "segoe ui": "Helvetica",
            "courier": "Courier", "courier new": "Courier"}.get(font_name)
    if font is None:
        raise NotImplementedError(f"PDF default font is unsupported: {font_name!r}")
    try:
        size = float(style.get("FontSize", 10))
    except (TypeError, ValueError):
        raise ValueError("Invalid PDF default text size") from None
    align = str(style.get("Justify") or "Left").casefold()
    color = str(style.get("ForeColor") or "#000000")
    background = str(style.get("BackColor") or "")
    if (not 0 < size <= 1000 or align not in {"left", "center", "right", "justify"}
            or not re.fullmatch(r"#[0-9a-fA-F]{6}", color)
            or background and not re.fullmatch(r"#[0-9a-fA-F]{6}", background)):
        raise ValueError("Invalid PDF default text style")
    return {"width": width, "height": height, "left": left, "right": right, "top": top, "bottom": bottom,
            "font": font, "size": size, "align": align, "color": color, "background": background}


def _pdf_text(value):
    text = "" if value is None else str(value)
    try:
        text.encode("cp1252")
    except UnicodeEncodeError as error:
        raise ValueError(f"PDF standard fonts have no glyph for U+{ord(text[error.start]):04X}") from None
    if any(ord(char) < 32 and char not in "\n\t\r" or 127 <= ord(char) <= 159 for char in text):
        raise ValueError("PDF text contains unsupported control characters")
    return html.escape(text).replace("\n", "<br/>").replace("\t", "    ")


def pdf_document(fragments, options):
    """Build and validate the entire document before the caller writes any files."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.platypus import BaseDocTemplate, Frame, Image, PageTemplate, Paragraph, Spacer, Table
    except ImportError as error:
        raise ImportError("PDF Render requires ReportLab (install reportlab or the local extra)") from error

    width, height = options["width"], options["height"]
    left, right, top, bottom = (options[key] for key in ("left", "right", "top", "bottom"))
    body_width, body_height = width - left - right, height - top - bottom
    alignments = {"left": 0, "center": 1, "right": 2, "justify": 4}
    output = io.BytesIO()
    document = BaseDocTemplate(output, pagesize=(width, height), invariant=True)
    document.addPageTemplates(PageTemplate(
        id="Report", frames=[Frame(left, bottom, body_width, body_height,
                                   leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)]))

    def paragraph(runs, alignment, *, table=False):
        size = min(options["size"], 10) if table else options["size"]
        leading = max([size, *(run["size_pt"] for run in runs if run.get("size_pt"))]) * 1.2
        if leading > body_height - (6 if table else 0):
            raise ValueError("PDF font size exceeds the printable page height")
        style = ParagraphStyle("Report", fontName=options["font"], fontSize=size, leading=leading,
                               alignment=alignments[alignment], textColor=colors.HexColor(options["color"]),
                               backColor=colors.HexColor(options["background"]) if options["background"] else None)
        pieces = []
        for run in runs:
            content = _pdf_text(run["text"])
            for attribute, tag in (("bold", "b"), ("italic", "i"), ("underline", "u")):
                if run.get(attribute):
                    content = f"<{tag}>{content}</{tag}>"
            attributes = []
            if run.get("size_pt") is not None:
                attributes.append(f'size="{float(run["size_pt"]):g}"')
            if color := run.get("color"):
                if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                    raise ValueError("Invalid PDF text run color")
                attributes.append(f'color="{color}"')
            if attributes:
                content = "<font " + " ".join(attributes) + ">" + content + "</font>"
            pieces.append(content)
        return Paragraph("".join(pieces) or "&#160;", style)

    story = []
    for fragment in fragments:
        if "section_name" in fragment:
            raise NotImplementedError("PDF Render does not support report section breaks")
        for block in fragment["report_blocks"]:
            kind = block["kind"]
            if kind == "text":
                paragraphs = block.get("paragraphs") or [
                    {"align": options["align"], "runs": [{"text": line}]} for line in block["text"].split("\n")
                ]
                story.extend(paragraph(item["runs"], item["align"]) for item in paragraphs)
            elif kind == "table":
                count = len(block["columns"])
                rows = [*([block["columns"]] if block["header"] else []), *block["data"]]
                if not rows:
                    continue
                if not count or body_width / count < 14:
                    raise ValueError("PDF table has too many columns for the printable page width")
                data = [[paragraph([{"text": cell, "bold": block["header"] and index == 0}], "left", table=True)
                         for cell in row] for index, row in enumerate(rows)]
                table = Table(data, colWidths=[body_width / count] * count,
                              repeatRows=int(block["header"]), splitByRow=1, splitInRow=1)
                table.setStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                                ("GRID", (0, 0), (-1, -1), .3, colors.lightgrey)])
                story.append(table)
            elif kind == "image":
                if block["mime"] != "image/png":
                    raise ValueError("PDF Render supports PNG report images only")
                image_bytes = base64.b64decode(block["data_b64"], validate=True)
                if not image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("PDF report image is not a PNG")
                w, h = float(block["width_pt"]), float(block["height_pt"])
                if not all(math.isfinite(n) and n > 0 for n in (w, h)):
                    raise ValueError("PDF report image dimensions must be positive finite points")
                scale = min(1, body_width / w, body_height / h)
                story.append(Image(io.BytesIO(image_bytes), width=w * scale, height=h * scale))
            else:
                raise NotImplementedError(f"PDF Render does not support {kind} report blocks (including literal HTML)")
    document.build(story or [Spacer(1, 1)])
    return output.getvalue()
