"""Mensagens de falha exibidas pelo conversor."""
from __future__ import annotations

import re
import zipfile
from pathlib import Path

_RAW = re.compile(
    r"cannot|failed|empty file|not a dict|code=\d|traceback|errno|permission denied|"
    r"could not|no such file|invalid argument|~?[/\\][^/\n]+[/\\]|[A-Z]:\\|"
    r"^(?:unknown|invalid|unsupported|expected|file is|no module|bad)\b",
    re.I,
)


def friendly_error(exc: Exception, source: Path) -> Exception:
    if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33):
        return RuntimeError(
            "Não foi possível abrir o arquivo: ele está aberto em outro programa ou sem permissão de leitura. "
            "Feche o arquivo e tente de novo."
        )
    if isinstance(exc, zipfile.BadZipFile):
        return RuntimeError("O arquivo está corrompido ou não é do tipo que a extensão indica.")
    if isinstance(exc, MemoryError):
        return RuntimeError("Faltou memória para converter este arquivo.")
    if getattr(exc, "mensagem_pronta", False):
        return exc
    message = str(exc)
    if type(exc) in (RuntimeError, ValueError, FileNotFoundError) and message and not _RAW.search(message):
        return exc
    if type(exc).__module__.split(".")[0] in ("pymupdf", "fitz") or (
        source.suffix.lower() == ".pdf" and re.search(r"not a dict|code=\d", message, re.I)
    ):
        return RuntimeError("Não foi possível ler o PDF: o arquivo está danificado ou incompleto.")
    return RuntimeError("Não foi possível converter o arquivo. O detalhe técnico está em logs/app.log.")
