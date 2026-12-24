"""Documento assinado (.p7s, CMS SignedData em DER, BER ou PEM): extrai e converte o conteúdo.

Leitura mínima de ASN.1 com a biblioteca padrão. A assinatura NÃO é verificada.
"""
from __future__ import annotations

import base64
import binascii
import io
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path

from converters.common import ConversionResult
from file_detector import SUPPORTED_EXTENSIONS

MAX_NIVEL = 3
AVISO = "assinatura digital não verificada"
_SIGNED_DATA = bytes.fromhex("2a864886f70d010702")  # 1.2.840.113549.1.7.2
_INVALID = "O arquivo .p7s está corrompido ou não é um documento assinado."


def _header(data: bytes, pos: int) -> tuple[int, int, int | None]:
    """(etiqueta, início do conteúdo, fim; None = tamanho indefinido do BER)."""
    tag = data[pos]
    if tag & 0x1F == 0x1F:
        raise ValueError(_INVALID)
    length = data[pos + 1]
    start = pos + 2
    if length == 0x80:
        if not tag & 0x20:
            raise ValueError(_INVALID)
        return tag, start, None
    if length & 0x80:
        size = length & 0x7F
        length = int.from_bytes(data[start:start + size], "big")
        start += size
    if start + length > len(data):
        raise ValueError(_INVALID)
    return tag, start, start + length


def _skip(data: bytes, pos: int, depth: int = 0) -> int:
    """Posição depois do elemento que começa em `pos`."""
    if depth > 64:
        raise ValueError(_INVALID)
    _, start, end = _header(data, pos)
    if end is not None:
        return end
    while data[start:start + 2] != b"\0\0":
        start = _skip(data, start, depth + 1)
    return start + 2


def _enter(data: bytes, pos: int, expected: int) -> int:
    tag, start, _ = _header(data, pos)
    if tag != expected:
        raise ValueError(_INVALID)
    return start


def _octets(data: bytes, pos: int, output: bytearray, depth: int = 0) -> int:
    """Junta um OCTET STRING, inteiro (DER) ou em pedaços (BER)."""
    tag, start, end = _header(data, pos)
    if depth > 16 or tag & ~0x20 != 0x04:
        raise ValueError(_INVALID)
    if not tag & 0x20:
        output += data[start:end]
        return end
    while start < end if end is not None else data[start:start + 2] != b"\0\0":
        start = _octets(data, start, output, depth + 1)
    return end if end is not None else start + 2


def extrair_conteudo(data: bytes) -> bytes:
    """Devolve o documento embutido no CMS."""
    if data[:1] != b"\x30":  # PEM ou base64 puro
        lines = (line.strip() for line in data.splitlines())
        text = b"".join(line for line in lines if not line.startswith(b"-----"))
        try:
            data = base64.b64decode(b"".join(text.split()), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(_INVALID) from None
    try:
        pos = _enter(data, 0, 0x30)  # ContentInfo
        tag, start, end = _header(data, pos)
        if tag != 0x06 or data[start:end] != _SIGNED_DATA:
            raise ValueError(_INVALID)
        pos = _enter(data, _enter(data, end, 0xA0), 0x30)  # [0] SignedData
        pos = _skip(data, _skip(data, pos))  # versão e algoritmos
        pos = _enter(data, pos, 0x30)  # encapContentInfo
        pos = _skip(data, pos)  # tipo do conteúdo
        if data[pos:pos + 1] != b"\xa0":
            raise ValueError(
                "Este .p7s tem só a assinatura, sem o documento dentro. Converta o arquivo original."
            )
        output = bytearray()
        _octets(data, _enter(data, pos, 0xA0), output)
    except IndexError:
        raise ValueError(_INVALID) from None
    if not output:
        raise ValueError("O documento dentro do .p7s está vazio.")
    return bytes(output)


def _sniff(content: bytes) -> str:
    """Extensão provável do documento, pelo começo do conteúdo."""
    head = content[:1024]
    if b"%PDF-" in head:
        return ".pdf"
    if head.startswith(b"PK"):
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as package:
                names = package.namelist()
        except zipfile.BadZipFile:
            return ".zip"
        for prefix, suffix in (("word/", ".docx"), ("xl/", ".xlsx"), ("ppt/", ".pptx")):
            if any(name.startswith(prefix) for name in names):
                return suffix
        return ".zip"
    for magic, suffix in ((b"\x89PNG", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"II*\x00", ".tif"),
                          (b"MM\x00*", ".tif"), (b"GIF8", ".gif"), (b"{\\rtf", ".rtf"),
                          (b"Rar!", ".rar"), (b"\xd0\xcf\x11\xe0", ".doc"), (b"0\x80", ".p7s"), (b"0\x82", ".p7s")):
        if head.startswith(magic):
            return suffix
    if head[:2] == b"BM" and head[6:10] == b"\0\0\0\0":  # "BMG Banco..." é texto
        return ".bmp"
    if head.lstrip(b"\xef\xbb\xbf \r\n\t").lower().startswith((b"<!doctype html", b"<html")):
        return ".html"
    return ".txt"


def nome_interno(source: Path, content: bytes) -> str:
    """Nome do documento embutido: tira o .p7s e confere a extensão pelo conteúdo."""
    name = source.stem or "documento"
    suffix = Path(name).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        return name + _sniff(content)
    if suffix not in {".pdf", ".p7s"} and _sniff(content) == ".pdf":
        return Path(name).stem + ".pdf"
    return name


def convert_p7s(source: Path, converter: Callable, *, nivel: int = 0) -> ConversionResult:
    if nivel >= MAX_NIVEL:
        raise RuntimeError("Arquivos compactados ou assinados aninhados demais.")
    content = extrair_conteudo(source.read_bytes())
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / nome_interno(source, content)
        path.write_bytes(content)
        inner = converter(path)
    note = "> Documento extraído de arquivo assinado (.p7s). A assinatura digital NÃO foi verificada."
    return ConversionResult(
        markdown=f"{note}\n\n{inner.body}", method=f"p7s+{inner.method}", used_ocr=inner.used_ocr,
        pages=inner.pages, warnings=tuple(dict.fromkeys((AVISO, *inner.warnings))),
        failed_pages=inner.failed_pages,
    )
