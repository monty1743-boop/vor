"""Plain-text PDF for one capture. No extra font files, no compression."""

from __future__ import annotations


def build_pdf(title: str, sections: list[tuple[str, list[str]]]) -> bytes:
    lines: list[str] = []
    for heading, body in sections:
        lines.append("")
        lines.append(heading.upper())
        if not body:
            lines.append("(none)")
            continue
        for paragraph in body:
            lines.extend(_wrap(paragraph))
    if not lines:
        lines = ["(empty)"]
    pages = [lines[index : index + 46] for index in range(0, len(lines), 46)]
    return _document(title, pages)


def _wrap(text: str, width: int = 92) -> list[str]:
    cleaned = " ".join(str(text).split())
    if not cleaned:
        return [""]
    rows: list[str] = []
    current = ""
    for word in cleaned.split(" "):
        piece = word[:width]
        trial = piece if not current else f"{current} {piece}"
        if len(trial) <= width:
            current = trial
            continue
        if current:
            rows.append(current)
        current = piece
    if current:
        rows.append(current)
    return rows


def _latin(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
        .encode("latin-1", "replace")
        .decode("latin-1")
    )


def _page(title: str, rows: list[str], number: int, total: int) -> bytes:
    commands = ["BT", "/F1 11 Tf", "48 760 Td", "14 TL", f"({_latin(title)}) Tj", "T*"]
    page_line = _latin(f"Page {number} of {total}")
    commands.append(f"({page_line}) Tj")
    commands.append("T*")
    for row in rows:
        commands.append(f"({_latin(row)}) Tj")
        commands.append("T*")
    commands.append("ET")
    return "\n".join(commands).encode("latin-1", "replace")


def _document(title: str, pages: list[list[str]]) -> bytes:
    total = len(pages)
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    content_ids: list[int] = []
    for index, rows in enumerate(pages, start=1):
        stream = _page(title[:80], rows, index, total)
        content_ids.append(
            add(b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream")
        )
        page_ids.append(0)
    for slot, content_id in enumerate(content_ids):
        page_ids[slot] = add(
            (
                "<< /Type /Page /Parent PAGES 0 R "
                f"/Contents {content_id} 0 R "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                "/MediaBox [0 0 612 792] >>"
            ).encode("ascii")
        )
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    pages_id = add(f"<< /Type /Pages /Count {total} /Kids [{kids}] >>".encode("ascii"))
    for page_id in page_ids:
        objects[page_id - 1] = objects[page_id - 1].replace(b"/Parent PAGES 0 R", f"/Parent {pages_id} 0 R".encode("ascii"))
    catalog_id = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii"))

    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii"))
        output.extend(body)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        (
            f"trailer << /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(output)
