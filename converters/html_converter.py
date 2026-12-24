from __future__ import annotations

from email import policy
from email.parser import BytesParser
from pathlib import Path

from bs4 import BeautifulSoup
from markdownify import markdownify as html_to_markdown

from converters.common import ConversionResult


HTML_SUFFIXES = {".html", ".htm", ".xhtml"}
MHTML_SUFFIXES = {".mhtml", ".mht"}


def convert_html(path: Path) -> ConversionResult:
    suffix = path.suffix.lower()
    if suffix in HTML_SUFFIXES:
        html = _read_html_file(path)
        method = "html-markdownify"
    elif suffix in MHTML_SUFFIXES:
        html = _read_mhtml_file(path)
        method = "mhtml-markdownify"
    else:
        raise ValueError(f"Formato HTML não suportado: {path.suffix}")

    clean_html = _clean_html(html)
    markdown = html_to_markdown(
        clean_html,
        heading_style="ATX",
        bullets="-",
    )
    markdown = _normalize_markdown(markdown, path)
    return ConversionResult(markdown=markdown, method=method)


def _clean_html(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "meta", "link", "noscript", "title"]):
        tag.decompose()
    bodies = soup.find_all("body")  # MHTML junta várias páginas: nenhuma pode sumir
    return "\n".join(str(body) for body in bodies) if bodies else str(soup)


def _read_html_file(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_mhtml_file(path: Path) -> str:
    message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
    html_parts: list[str] = []

    for part in message.walk():
        content_type = part.get_content_type().lower()
        if content_type not in {"text/html", "application/xhtml+xml"}:
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            content = part.get_content()
            html_parts.append(str(content))
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            html_parts.append(payload.decode(charset, errors="replace"))
        except LookupError:  # charset desconhecido
            html_parts.append(payload.decode("utf-8", errors="replace"))

    if not html_parts:
        raise RuntimeError("Arquivo MHTML sem parte HTML legível.")
    return "\n\n".join(html_parts)


def _normalize_markdown(markdown: str, path: Path) -> str:
    normalized = markdown.strip()
    if not normalized:
        raise RuntimeError("HTML não retornou conteúdo de texto para Markdown.")
    if not normalized.startswith("#"):
        normalized = f"# {path.stem}\n\n{normalized}"
    return normalized
