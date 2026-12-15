"""从产品销售册中提取纯文本。不保存原文件。"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

_DOC_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_TEXT_LIMIT = 100_000


class BrochureError(ValueError):
    """销售册无法读取。"""


def extract_brochure(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in {".txt", ".md", ".markdown", ".csv", ".json"}:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise BrochureError("文本文件须使用 UTF-8 编码") from exc
    elif suffix == ".docx":
        text = _docx_text(data)
    elif suffix == ".pdf":
        text = _pdf_text(data)
    else:
        raise BrochureError("只支持 txt、md、docx 和带文字层的 pdf")
    text = text.replace("\x00", "").strip()
    if not text:
        raise BrochureError("没有提取到文字。扫描件请先另存为 Word 或文本后再上传。")
    return text[:_TEXT_LIMIT]


def _docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            document = package.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise BrochureError("这个 Word 文件无法读取") from exc
    try:
        root = ElementTree.fromstring(document)
    except ElementTree.ParseError as exc:
        raise BrochureError("这个 Word 文件无法读取") from exc
    paragraphs: list[str] = []
    for paragraph in root.iter(f"{_DOC_NS}p"):
        pieces = [node.text or "" for node in paragraph.iter(f"{_DOC_NS}t")]
        line = "".join(pieces).strip()
        if line:
            paragraphs.append(line)
    return "\n".join(paragraphs)


def _pdf_text(data: bytes) -> str:
    if not data.startswith(b"%PDF"):
        raise BrochureError("这个 PDF 无法读取")
    import zlib

    blobs = [data]
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", data, re.DOTALL):
        chunk = match.group(1).strip(b"\r\n")
        try:
            blobs.append(zlib.decompress(chunk))
        except zlib.error:
            blobs.append(chunk)
    pieces: list[str] = []
    for blob in blobs:
        for match in re.finditer(rb"\((?:\\.|[^\\)]){1,800}\)", blob):
            raw = _unescape_pdf(match.group(0)[1:-1])
            text = _decode_pdf_literal(raw)
            cleaned = "".join(ch for ch in text if ch.isprintable() or ch in "\n\t")
            if _useful(cleaned):
                pieces.append(cleaned.strip())
    return "\n".join(pieces)


def _unescape_pdf(raw: bytes) -> bytes:
    output = bytearray()
    index = 0
    while index < len(raw):
        current = raw[index]
        if current != 0x5C or index + 1 >= len(raw):
            output.append(current)
            index += 1
            continue
        nxt = raw[index + 1]
        mapping = {
            ord("n"): b"\n",
            ord("r"): b"\r",
            ord("t"): b"\t",
            ord("("): b"(",
            ord(")"): b")",
            ord("\\"): b"\\",
        }
        if nxt in mapping:
            output.extend(mapping[nxt])
            index += 2
            continue
        if 48 <= nxt <= 55:
            digits = raw[index + 1 : index + 4]
            take = 0
            for byte in digits:
                if 48 <= byte <= 55:
                    take += 1
                else:
                    break
            output.append(int(digits[:take], 8) & 0xFF)
            index += 1 + take
            continue
        output.append(nxt)
        index += 2
    return bytes(output)


def _decode_pdf_literal(raw: bytes) -> str:
    if raw.startswith(b"\xfe\xff") and len(raw) % 2 == 0:
        return raw[2:].decode("utf-16-be", errors="ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="ignore")


def _useful(text: str) -> bool:
    letters = [ch for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff"]
    return len(letters) >= 2
