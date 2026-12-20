"""Acha cópias idênticas (SHA-256) no mesmo lote, para converter uma vez só."""
from __future__ import annotations

import hashlib
import threading
from pathlib import Path

from converters.common import check_cancel


def sha256(path: Path, cancel: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while block := file.read(1 << 20):
            check_cancel(cancel)
            digest.update(block)
    return digest.hexdigest()


def repetidos(paths: list[Path], cancel: threading.Event | None = None) -> dict[int, int]:
    """{posição da cópia: posição do primeiro igual}. Só calcula o hash quando o tamanho coincide."""
    groups: dict[tuple[int, str], list[int]] = {}
    for index, path in enumerate(paths):
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size:  # vazios dão erro cada um por si
            groups.setdefault((size, path.suffix.lower()), []).append(index)
    copies: dict[int, int] = {}
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        first: dict[str, int] = {}
        for index in indexes:
            try:
                original = first.setdefault(sha256(paths[index], cancel), index)
            except OSError:
                continue
            if original != index:
                copies[index] = original
    return copies
