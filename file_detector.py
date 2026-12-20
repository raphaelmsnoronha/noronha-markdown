from __future__ import annotations

from pathlib import Path


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif"}
HTML_EXTENSIONS = {".html", ".htm", ".xhtml", ".mhtml", ".mht"}
EXCEL_EXTENSIONS = {".xlsx", ".xlsm", ".xltx", ".xltm", ".xls", ".csv", ".tsv"}
LEGACY_WORD_EXTENSIONS = {".doc", ".rtf", ".odt"}
MARKITDOWN_EXTENSIONS = {".pptx", ".epub", ".msg"}
EMAIL_EXTENSIONS = {".eml"}
TEXT_EXTENSIONS = {".txt", ".md"}
LATEX_EXTENSIONS = {".tex"}
SIGNED_EXTENSIONS = {".p7s"}
ARCHIVE_EXTENSIONS = {".zip", ".rar"}
MEDIA_EXTENSIONS = {".m4a", ".mp3", ".ogg", ".opus", ".wav", ".mp4"}
SUPPORTED_EXTENSIONS = {
    ".docx", ".pdf", *IMAGE_EXTENSIONS, *HTML_EXTENSIONS, *EXCEL_EXTENSIONS,
    *LEGACY_WORD_EXTENSIONS, *MARKITDOWN_EXTENSIONS, *EMAIL_EXTENSIONS,
    *TEXT_EXTENSIONS, *LATEX_EXTENSIONS, *SIGNED_EXTENSIONS, *ARCHIVE_EXTENSIONS, *MEDIA_EXTENSIONS,
}


def detect_file_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return "docx"
    if suffix == ".pdf":
        return "pdf"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    if suffix in HTML_EXTENSIONS:
        return "html"
    if suffix in EXCEL_EXTENSIONS:
        return "excel"
    if suffix in LEGACY_WORD_EXTENSIONS:
        return "word_legacy"
    if suffix in MARKITDOWN_EXTENSIONS:
        return "markitdown"
    if suffix in EMAIL_EXTENSIONS:
        return "email"
    if suffix == ".txt":
        return "text"
    if suffix == ".md":
        return "markdown"
    if suffix in LATEX_EXTENSIONS:
        return "latex"
    if suffix in SIGNED_EXTENSIONS:
        return "p7s"
    if suffix in ARCHIVE_EXTENSIONS:
        return "archive"
    if suffix in MEDIA_EXTENSIONS:
        return "media"
    return "unsupported"


def output_stem(path: Path) -> str:
    """Nome base do .md: "peticao.pdf.p7s" vira "peticao"."""
    if path.suffix.lower() not in SIGNED_EXTENSIONS:
        return path.stem
    name = path.name
    while Path(name).suffix.lower() in SIGNED_EXTENSIONS:
        name = Path(name).stem
    return Path(name).stem if Path(name).suffix.lower() in SUPPORTED_EXTENSIONS else name


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in SUPPORTED_EXTENSIONS and not path.name.startswith("~$")


def _pattern(extensions: set[str]) -> str:
    return " ".join(f"*{ext}" for ext in sorted(extensions))


# Filtros para as janelas "Abrir arquivo" (um lugar só, para não ficarem desatualizados).
DIALOG_FILETYPES = [
    ("Arquivos suportados", _pattern(SUPPORTED_EXTENSIONS)),
    ("PDF", "*.pdf"),
    ("Word", _pattern({".docx", *LEGACY_WORD_EXTENSIONS})),
    ("Excel e planilhas", _pattern(EXCEL_EXTENSIONS)),
    ("Imagens", _pattern(IMAGE_EXTENSIONS)),
    ("E-mails", _pattern({".eml", ".msg"})),
    ("HTML e páginas salvas", _pattern(HTML_EXTENSIONS)),
    ("Texto e Markdown", _pattern(TEXT_EXTENSIONS)),
    ("LaTeX", _pattern(LATEX_EXTENSIONS)),
    ("Assinados (.p7s)", _pattern(SIGNED_EXTENSIONS)),
    ("Compactados", _pattern(ARCHIVE_EXTENSIONS)),
    ("Áudio e vídeo", _pattern(MEDIA_EXTENSIONS)),
    ("Todos os arquivos", "*.*"),
]

TYPE_LABELS = {
    "docx": "Word",
    "word_legacy": "Word",
    "pdf": "PDF",
    "image": "Imagem",
    "html": "HTML",
    "excel": "Planilha",
    "markitdown": "Office",
    "email": "E-mail",
    "text": "Texto",
    "markdown": "Markdown",
    "latex": "LaTeX",
    "p7s": "Assinado",
    "archive": "Compactado",
    "media": "Áudio/vídeo",
    "unsupported": "?",
}
