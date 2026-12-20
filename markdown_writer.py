from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from threading import Event

from atomic_files import staged_text

from config import AppConfig
from converters.common import check_cancel
from file_detector import output_stem


def write_unique_markdown(
    source: Path, content: str, config: AppConfig, taken: set[Path] | None = None,
    *, cancel: Event | None = None,
) -> Path:
    """Publica a saída com um nome livre e registra o caminho usado pelo lote."""
    check_cancel(cancel)
    if config.output_mode != "same_folder":
        raise ValueError(f"output_mode inválido ou ainda não suportado: {config.output_mode}")

    output_dir = Path(config.output_dir).expanduser() if config.output_dir else source.parent
    output_dir = output_dir.resolve()
    stem = output_stem(source)
    candidate = output_dir / f"{stem}.md"
    used = taken if taken is not None else set()

    with staged_text(candidate, _normalized(content)) as temporary:
        index = 0
        while True:
            check_cancel(cancel)
            # Entrada .md: nunca sobrescrever o próprio original.
            if candidate not in used and candidate != source.resolve():
                try:
                    if index == 0 and config.overwrite:
                        os.replace(temporary, candidate)
                    elif os.name == "nt":
                        os.rename(temporary, candidate)  # no Windows, falha se o destino existir
                    else:
                        os.link(temporary, candidate)  # criação exclusiva no POSIX
                except FileExistsError:
                    if index == 0 and config.overwrite:
                        raise
                else:
                    used.add(candidate)
                    return candidate
            index += 1
            candidate = output_dir / f"{stem} ({index}).md"


def _normalized(content: str) -> str:
    normalized = content.strip()
    return normalized + "\n" if normalized else ""


def validate_output_path(path: Path, inputs: Iterable[Path]) -> None:
    if path.suffix.lower() != ".md":
        raise ValueError("O arquivo reunido precisa ter a extensão .md.")
    resolved = path.resolve()
    for source in inputs:
        try:
            same_file = path.samefile(source)
        except FileNotFoundError:
            same_file = False
        if same_file or resolved == source.resolve():
            raise ValueError("O destino do arquivo reunido coincide com um arquivo de entrada.")


def write_markdown(
    path: Path, content: str, *, inputs: tuple[Path, ...] = (), cancel: Event | None = None,
) -> None:
    """Publica um reunido no destino escolhido no diálogo de gravação."""
    check_cancel(cancel)
    validate_output_path(path, inputs)
    with staged_text(path, _normalized(content)) as temporary:
        validate_output_path(path, inputs)
        check_cancel(cancel)
        os.replace(temporary, path)
