from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from plataforma import user_data_dir
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from atomic_files import staged_text

APP_NAME = "Noronha Markdown"
APP_ID = "Noronha.NoronhaMarkdown"


@dataclass(frozen=True)
class AppConfig:
    hotkey: str = "ctrl+alt+m"
    output_mode: str = "same_folder"
    output_dir: str = ""
    overwrite: bool = False
    open_after_conversion: bool = False
    ocr_language: str = "por+eng"
    tesseract_cmd: str = ""
    tessdata_dir: str = ""
    min_pdf_text_chars: int = 40
    pdf_render_dpi: int = 300
    deskew: bool = True
    use_ocrmypdf: bool = False
    pdf_layout: str = "off"  # auto | on | off
    ocr_osd: bool = True
    ocr_osd_min_conf: float = 3.0
    ocr_preprocess: bool = True
    ocr_legal_fix: bool = True
    image_page_coverage: float = 0.5
    ocr_workers: int = 0  # 0 = automático (núcleos - 1)
    ocr_timeout_min: int = 180  # limite do OCR de PDF por arquivo; 0 = sem limite
    # Limpeza para IA
    front_matter: bool = True  # cabeçalho YAML com origem, data, método e OCR
    compact_page_marks: bool = True  # "[p. 3]" no lugar de "## Página 3"
    clean_headers_footers: bool = True  # tira cabeçalho/rodapé repetido de PDF
    mask_data: bool = False  # mascara CPF, CNPJ, e-mail e telefone (opcional)
    mask_names: dict[str, str] = field(default_factory=dict)  # "Nome real": "AUTOR"
    # Janela
    theme: str = "auto"  # auto | claro | escuro
    window_geometry: str = ""
    split_events: bool = True  # processo do eproc: uma peça por evento, com índice
    banco_pasta: str = ""  # pasta do banco de busca; vazio = não alimenta
    limite_tokens_md: int = 150000  # acima disso o .md vira índice + partes; 0 = não divide
    degravar_cmd: str = ""  # comando de degravação; vazio = "ferr degravar" ou faster_whisper


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resource_path(*parts: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", app_dir()))
    return base.joinpath(*parts)


def config_path() -> Path:
    return user_data_dir(app_dir()) / "config.json"


def _read_raw(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("O conteúdo do config.json precisa ser um objeto JSON.")
    return data


def _valid_setting(key: str, value: Any, default: Any) -> bool:
    if type(default) is float:
        return type(value) in (int, float) and 0 <= value <= 100
    if type(value) is not type(default):
        return False
    if type(value) is int:
        minimum = 1 if key == "pdf_render_dpi" else 0
        return minimum <= value <= 2**31 - 1
    if key == "mask_names":
        return all(isinstance(name, str) and isinstance(alias, str) for name, alias in value.items())
    if key == "theme":
        return value in ("auto", "claro", "escuro")
    if key == "pdf_layout":
        return value in ("auto", "on", "off")
    if key == "output_mode":
        return value == "same_folder"
    return True


@contextmanager
def _config_lock(path: Path) -> Iterator[None]:
    # O lock fica em um arquivo estável, pois o JSON é substituído a cada gravação.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield  # fechar o descritor libera o lock, inclusive em caso de erro


def _write_config(path: Path, data: dict[str, Any]) -> None:
    with staged_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n") as temporary:
        os.replace(temporary, path)


def _config_snapshot() -> tuple[dict[str, Any], str]:
    path = config_path()
    try:
        with _config_lock(path):
            try:
                return _read_raw(path), ""
            except FileNotFoundError:
                _write_config(path, asdict(AppConfig()))
                return {}, ""
    except OSError:
        # Uma instalação somente para leitura ainda pode usar seu config.json.
        try:
            return _read_raw(path), ""
        except (OSError, ValueError) as exc:
            return {}, f"Falha ao ler o config.json. Usando os padrões: {exc}"
    except ValueError as exc:
        return {}, f"O config.json tem um erro. Usando os padrões: {exc}"


def load_config() -> AppConfig:
    defaults = asdict(AppConfig())
    raw, _ = _config_snapshot()
    for key, value in raw.items():
        if key in defaults and _valid_setting(key, value, defaults[key]):
            defaults[key] = value
    return AppConfig(**defaults)


def config_error() -> str:
    """Mensagem sobre erros de leitura ou opções que voltaram ao valor padrão."""
    raw, problem = _config_snapshot()
    if problem:
        return problem
    defaults = asdict(AppConfig())
    invalid = [key for key, default in defaults.items()
               if key in raw and not _valid_setting(key, raw[key], default)]
    return f"Opções inválidas no config.json. Usando os padrões para {', '.join(invalid)}." if invalid else ""


def save_setting(key: str, value: Any) -> None:
    """Grava uma opção no config.json sem mexer nas outras."""
    defaults = asdict(AppConfig())
    if key not in defaults or not _valid_setting(key, value, defaults[key]):
        raise ValueError(f"Valor inválido para a opção {key}.")
    path = config_path()
    with _config_lock(path):
        try:
            data = _read_raw(path)
        except FileNotFoundError:
            data = defaults
        data[key] = value
        _write_config(path, data)
