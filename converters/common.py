from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ProgressFn = Callable[[str], None]


class ConversionCancelled(Exception):
    """Conversão interrompida a pedido do usuário."""


@dataclass(frozen=True)
class ConversionResult:
    markdown: str
    method: str
    used_ocr: bool = False
    pages: int = 0  # 0 = não se aplica
    warnings: tuple[str, ...] = ()
    failed_pages: tuple[int, ...] = ()


def achar_programa(nome: str) -> str | None:
    """Procura só nas pastas absolutas do PATH, nunca na pasta atual: o Windows olharia
    primeiro a pasta do cliente, onde alguém pode ter deixado um "ferr.cmd"."""
    path = Path(nome)
    if path.is_absolute():
        return str(path) if path.is_file() else None
    if path.name != nome:
        return None
    suffixes = ("",) if os.name != "nt" or path.suffix else (".exe", ".cmd", ".bat")
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        for suffix in suffixes:
            candidate = Path(folder) / (nome + suffix)
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ConversionCancelled("Conversão cancelada.")


def report(progress: ProgressFn | None, message: str) -> None:
    if progress is not None:
        try:
            progress(message)
        except Exception:
            pass
