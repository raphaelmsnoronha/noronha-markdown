from __future__ import annotations

import logging
import os
import re
import traceback
from logging.handlers import RotatingFileHandler

from config import app_dir
from plataforma import user_data_dir

try:
    from file_detector import SUPPORTED_EXTENSIONS
except ImportError:
    SUPPORTED_EXTENSIONS = {
        ".docx", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif",
        ".html", ".htm", ".xhtml", ".mhtml", ".mht", ".xlsx", ".xlsm", ".xltx", ".xltm",
        ".xls", ".csv", ".tsv", ".doc", ".rtf", ".odt", ".pptx", ".epub", ".msg", ".eml",
        ".txt", ".md", ".tex",
    }

_EXT_PATTERN = "|".join(
    re.escape(ext.lstrip(".")) for ext in sorted(SUPPORTED_EXTENSIONS, key=len, reverse=True)
)

_FILE_URI_RE = re.compile(r"file://[^\s\"'<>|\r\n]+", re.IGNORECASE)
_PATH_OBJ_RE = re.compile(r"\b(?:Pure)?(?:Windows|Posix)?Path\((['\"]).*?\1\)")
_QUOTED_WIN_PATH_RE = re.compile(r"(['\"])[A-Za-z]:(?:\\\\|\\|/)(?:(?!\1)[^\r\n])*?\1")
_QUOTED_UNC_PATH_RE = re.compile(r"(['\"])(?:\\\\){1,2}(?:(?!\1)[^\\/\r\n])+(?:\\\\|\\|/)(?:(?!\1)[^\r\n])*?\1")
_QUOTED_POSIX_PATH_RE = re.compile(r"(['\"])/(?:(?!\1)[^/\r\n])+/(?:(?!\1)[^\r\n])*?\1")
_WIN_PATH_RE = re.compile(
    r"[A-Za-z]:(?:\\\\|\\|/)(?:[^\r\n\\/:*?\"<>|]+(?:\\\\|\\|/))*(?:[^\r\n\\/:*?\"<>|]+?\.[A-Za-z0-9]{1,10}(?![A-Za-z0-9])|[^\s\"'<>|\r\n]*)"
)
_UNC_PATH_RE = re.compile(
    r"(?:\\\\){1,2}[^\s\\/:*?\"'<>|\r\n]+(?:\\\\|\\|/)(?:[^\r\n\\/:*?\"<>|]+(?:\\\\|\\|/))*(?:[^\r\n\\/:*?\"<>|]+?\.[A-Za-z0-9]{1,10}(?![A-Za-z0-9])|[^\s\"'<>|\r\n]*)"
)
_POSIX_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s\"'=(\[:]))/(?:[^\s/\"'<>|\r\n]+/)+[^\s\"'<>|\r\n]*"
)
# Pastas do Mac costumam ter espaço no nome: some com o resto da linha.
_MAC_PATH_RE = re.compile(r"/(?:Users|Volumes|private|var|tmp|home)/[^\r\n\"'<>|]*")
_QUOTED_DOC_RE = re.compile(
    rf"(['\"])(?:(?!\1)[^\r\n\\/:*?<>|])+?\.({_EXT_PATTERN})\1",
    re.IGNORECASE,
)
_LABELED_DOC_RE = re.compile(
    rf"(?:(?<=[:=]\s)|(?<==))[^\r\n\\/:*?\"'<>|]+?\.({_EXT_PATTERN})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_UNQUOTED_DOC_RE = re.compile(
    rf"(?<![A-Za-z0-9_])[^\s\\/:*?\"'<>|\r\n()\[\]{{}}]+?\.({_EXT_PATTERN})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _sanitize_text(text: str) -> str:
    if not text:
        return text
    text = _FILE_URI_RE.sub("[caminho]", text)
    text = _PATH_OBJ_RE.sub("[caminho]", text)
    text = _QUOTED_WIN_PATH_RE.sub(r"\1[caminho]\1", text)
    text = _QUOTED_UNC_PATH_RE.sub(r"\1[caminho]\1", text)
    text = _QUOTED_POSIX_PATH_RE.sub(r"\1[caminho]\1", text)
    text = _WIN_PATH_RE.sub("[caminho]", text)
    text = _UNC_PATH_RE.sub("[caminho]", text)
    text = _MAC_PATH_RE.sub("[caminho]", text)
    text = _POSIX_PATH_RE.sub("[caminho]", text)
    text = _QUOTED_DOC_RE.sub(r"\1[documento]\1", text)
    text = _LABELED_DOC_RE.sub("[documento]", text)
    text = _UNQUOTED_DOC_RE.sub("[documento]", text)
    return text


def _sanitize_arg(value: object) -> object:
    if isinstance(value, os.PathLike):
        return "[caminho]"
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, BaseException):
        return _sanitize_text(str(value))
    if isinstance(value, tuple):
        return tuple(_sanitize_arg(item) for item in value)
    if isinstance(value, dict):
        return {key: _sanitize_arg(item) for key, item in value.items()}
    return value


class _PrivacyFilter(logging.Filter):
    """Remove caminhos e nomes de documentos de mensagens, argumentos e tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _sanitize_text(record.msg)
        else:
            record.msg = _sanitize_arg(record.msg)
        if record.args:
            record.args = _sanitize_arg(record.args)
        if record.exc_info and not record.exc_text:
            # A mensagem da exceção fica de fora: pode trazer o nome do documento sem caminho
            # nem aspas, que nenhum padrão reconhece com segurança.
            kind, _, trace = record.exc_info
            formatted = "".join(traceback.format_tb(trace)) + kind.__name__
            record.exc_text = _sanitize_text(formatted)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = _sanitize_text(record.exc_text)
        if record.stack_info:
            record.stack_info = _sanitize_text(record.stack_info)
        return True


class _PrivacyFormatter(logging.Formatter):
    """Garante que nenhum caminho ou nome de documento apareça na saída formatada."""

    def formatException(self, ei) -> str:  # type: ignore[override]
        return _sanitize_text(super().formatException(ei))

    def format(self, record: logging.LogRecord) -> str:
        return _sanitize_text(super().format(record))


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("markdown_converter")
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    privacy_filter = _PrivacyFilter()
    logger.addFilter(privacy_filter)

    log_dir = user_data_dir(app_dir()) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    handler = RotatingFileHandler(
        log_dir / "app.log",
        maxBytes=1_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    handler.addFilter(privacy_filter)
    handler.setFormatter(
        _PrivacyFormatter("%(asctime)s %(levelname)s %(name)s - %(message)s")
    )

    logger.addHandler(handler)
    return logger
