"""Núcleo da conversão: arquivo -> texto Markdown -> arquivo .md."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from banco import adicionar as add_to_bank
from config import AppConfig, load_config
from converters.common import ConversionCancelled, ConversionResult, ProgressFn, check_cancel
from converters.processes import run_process
from errors import friendly_error
from file_detector import detect_file_type, output_stem
from logger import setup_logger
from plataforma import open_path
from markdown_writer import write_unique_markdown
from partes import dividir_saida
from postprocess import document_front_matter, estimate_tokens, front_matter, mask_data
from processo import gravar as write_events

_FORBIDDEN_LATEX_RE = re.compile(r"\\(?:input|include|import)\b")


@dataclass(frozen=True)
class Converted:
    source: Path
    markdown: str  # texto final, com cabeçalho YAML se estiver ligado
    body: str  # texto sem o cabeçalho YAML (para juntar vários em um só)
    method: str
    used_ocr: bool
    pages: int
    tokens: int
    masked: int  # quantos dados foram mascarados
    warnings: tuple[str, ...] = ()
    failed_pages: tuple[int, ...] = ()


def convert_text(
    input_path: str | Path,
    conversion_mode: str = "auto",
    *,
    config: AppConfig | None = None,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
    nivel: int = 0,
    orcamento: object | None = None,
) -> Converted:
    """Converte um arquivo e devolve o Markdown, sem gravar nada.

    `nivel` e `orcamento` são internos: contam o aninhamento e os limites de .zip/.rar/.p7s.
    """
    config = config or load_config()
    logger = setup_logger()

    source = Path(input_path).expanduser().resolve()
    check_cancel(cancel)
    try:
        if not source.exists():
            raise FileNotFoundError(f"Arquivo não encontrado: {source.name}")
        if not source.is_file():
            raise ValueError(f"O caminho não é um arquivo: {source.name}")

        file_type = _resolve_conversion_mode(source, conversion_mode)
        if source.stat().st_size == 0:
            raise ValueError("O arquivo está vazio (0 bytes).")
        with source.open("rb") as file:
            head = file.read(1024)
        if file_type == "pdf" and b"%PDF-" not in head:
            raise ValueError("O arquivo tem extensão .pdf, mas não é um PDF válido.")
        # Office com senha não é um ZIP, e sim um contêiner OLE com o fluxo "EncryptedPackage".
        if source.suffix.lower() in {".docx", ".xlsx", ".xlsm", ".xltx", ".xltm", ".pptx"} and head.startswith(b"\xd0\xcf\x11\xe0"):
            if "EncryptedPackage".encode("utf-16-le") in source.read_bytes():
                raise ValueError("O arquivo está protegido por senha. Salve uma cópia sem senha e tente de novo.")
        logger.info("Iniciando conversão: type=%s requested_mode=%s", file_type, conversion_mode)
        if file_type in {"p7s", "archive"}:
            result = _convert_container(source, file_type, conversion_mode, config, progress, cancel,
                                        nivel, orcamento)
        else:
            result = _convert_source(source, file_type, conversion_mode, config, progress, cancel)
    except ConversionCancelled:
        raise
    except Exception as exc:
        logger.exception("Falha ao converter documento.")
        translated = friendly_error(exc, source)
        if translated is exc:
            raise
        raise translated from exc
    check_cancel(cancel)

    body = result.markdown.strip()
    masked = 0
    if config.mask_data:
        body, masked = mask_data(body, config.mask_names)
    markdown = body
    if config.front_matter:
        origin = mask_data(source.name, config.mask_names)[0] if config.mask_data else source.name
        header = document_front_matter(origin, result.method, result.used_ocr, result.pages,
                                       body, config.mask_data, result.warnings)
        markdown = f"{header}\n\n{body}"

    check_cancel(cancel)
    logger.info("Conversão concluída: method=%s used_ocr=%s mascarados=%s",
                result.method, result.used_ocr, masked)
    return Converted(source=source, markdown=markdown, body=body, method=result.method,
                     used_ocr=result.used_ocr, pages=result.pages,
                     tokens=estimate_tokens(markdown), masked=masked, warnings=result.warnings,
                     failed_pages=result.failed_pages)


def _convert_container(
    source: Path, file_type: str, conversion_mode: str, config: AppConfig,
    progress: ProgressFn | None, cancel: threading.Event | None,
    nivel: int, orcamento: object | None,
) -> ConversionResult:
    """.p7s e .zip/.rar: converte o que está dentro com as mesmas regras."""
    from converters.archive_converter import Orcamento, convert_archive
    from converters.p7s_converter import convert_p7s

    orcamento = orcamento or Orcamento()
    # O cabeçalho e o mascaramento são aplicados uma vez só, no arquivo de fora.
    inner_config = replace(config, front_matter=False, mask_data=False)

    def inner(path: Path) -> Converted:
        mode = "auto"
        if conversion_mode == "pdf_ocr" and path.suffix.lower() in {".pdf", ".p7s", ".zip", ".rar"}:
            mode = "pdf_ocr"
        return convert_text(path, mode, config=inner_config, progress=progress, cancel=cancel,
                            nivel=nivel + 1, orcamento=orcamento)

    if file_type == "p7s":
        return convert_p7s(source, inner, nivel=nivel)
    return convert_archive(source, inner, orcamento=orcamento, nivel=nivel,
                           progress=progress, cancel=cancel)


def _read_text_file(source: Path) -> str:
    raw = source.read_bytes()
    if raw.startswith((b"\xff\xfe\0\0", b"\0\0\xfe\xff")):
        text = raw.decode("utf-32")
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = raw.decode("cp1252")
            except UnicodeDecodeError:  # 0x81, 0x8D...: sem letra no cp1252
                text = raw.decode("latin-1")
    if not text.strip():
        raise ValueError("O arquivo não tem texto.")
    if "\0" in text:
        raise ValueError("O arquivo não é um texto legível. Salve-o como UTF-8 e tente de novo.")
    return text


def _find_pandoc() -> str | None:
    exe = shutil.which("pandoc")
    if exe:
        return exe
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidate = Path(local_app_data) / "Pandoc" / "pandoc.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _convert_latex(source: Path, cancel: threading.Event | None = None) -> ConversionResult:
    check_cancel(cancel)
    tex_content = _read_text_file(source)
    if _FORBIDDEN_LATEX_RE.search(tex_content):
        raise ValueError(
            "Por segurança, arquivos .tex com \\input, \\include ou \\import não são permitidos."
        )
    pandoc = _find_pandoc()
    if not pandoc:
        raise RuntimeError(
            "Pandoc não encontrado. Instale o Pandoc ou adicione-o ao PATH para converter arquivos .tex."
        )
    check_cancel(cancel)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            entrada, saida = Path(tmp) / "entrada.tex", Path(tmp) / "saida.md"
            entrada.write_text(tex_content, encoding="utf-8")
            # run_process observa o Cancelar enquanto o Pandoc trabalha.
            code = run_process([pandoc, "--sandbox", "-f", "latex", "-t", "markdown",
                                "-o", str(saida), str(entrada)], timeout=120, cancel=cancel)
            markdown = saida.read_text(encoding="utf-8", errors="replace") if code == 0 else ""
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("A conversão do arquivo .tex pelo Pandoc excedeu o tempo limite.") from exc
    except OSError as exc:
        raise RuntimeError("Não foi possível executar o Pandoc para converter o arquivo .tex.") from exc
    check_cancel(cancel)
    if code != 0:
        raise RuntimeError(f"O Pandoc falhou ao converter o arquivo .tex (código {code}).")
    return ConversionResult(markdown=markdown, method="pandoc")


def _convert_source(
    source: Path, file_type: str, conversion_mode: str, config: AppConfig,
    progress: ProgressFn | None, cancel: threading.Event | None,
) -> ConversionResult:
    if file_type == "docx":
        from converters.docx_converter import convert_docx

        return convert_docx(source, cancel=cancel)
    if file_type == "pdf":
        from converters.pdf_converter import convert_pdf

        return convert_pdf(source, config, force_ocr=conversion_mode == "pdf_ocr",
                           progress=progress, cancel=cancel)
    if file_type == "image":
        from converters.image_converter import convert_image

        return convert_image(source, config, cancel=cancel)
    if file_type == "html":
        from converters.html_converter import convert_html

        return convert_html(source)
    if file_type == "excel":
        from converters.excel_converter import convert_excel

        return convert_excel(source, cancel=cancel)
    if file_type == "word_legacy":
        from converters.office_converter import convert_legacy_word

        return convert_legacy_word(source, cancel=cancel)
    if file_type == "markitdown":
        from converters.office_converter import convert_with_markitdown

        return convert_with_markitdown(source)
    if file_type == "email":
        from converters.office_converter import convert_eml

        return convert_eml(source)
    if file_type in {"text", "markdown"}:
        return ConversionResult(markdown=_read_text_file(source), method="text")
    if file_type == "latex":
        return _convert_latex(source, cancel=cancel)
    if file_type == "media":
        from converters.media_converter import convert_media

        return convert_media(source, config, progress=progress, cancel=cancel)
    raise ValueError(f"Formato não suportado: {source.suffix or source.name}")


def save_markdown(
    source: Path,
    markdown: str,
    output_dir: str | None = None,
    overwrite: bool | None = None,
    config: AppConfig | None = None,
    taken: set[Path] | None = None,
    *,
    cancel: threading.Event | None = None,
) -> Path:
    """Grava o .md ao lado da origem ou na pasta de destino e devolve o caminho."""
    config = config or load_config()
    if output_dir is not None:
        config = replace(config, output_dir=output_dir)
    if overwrite is not None:
        config = replace(config, overwrite=overwrite)
    output_path = write_unique_markdown(source, markdown, config, taken, cancel=cancel)
    setup_logger().info("Markdown gravado.")
    check_cancel(cancel)
    rotulo = mask_data(output_path.stem, config.mask_names)[0] if config.mask_data else None
    dividir_saida(output_path, markdown, config.limite_tokens_md, rotulo)
    _extras(source, markdown, output_path, config)
    return output_path


def _extras(source: Path, markdown: str, output_path: Path, config: AppConfig) -> None:
    """Índice por evento e banco de busca. Uma falha aqui não perde o .md já gravado."""
    if config.split_events:
        try:
            write_events(markdown, output_path.with_name(f"{output_path.stem} - eventos"))
        except (OSError, ValueError):
            setup_logger().warning("Não foi possível separar o processo por evento.", exc_info=True)
    if config.banco_pasta:
        try:
            add_to_bank(Path(config.banco_pasta), source, output_path, markdown)
        except (OSError, sqlite3.Error):
            setup_logger().warning("Não foi possível alimentar o banco de busca.", exc_info=True)


def convert_file(
    input_path: str | Path,
    conversion_mode: str = "auto",
    output_dir: str | None = None,
    *,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
    taken: set[Path] | None = None,
) -> Path:
    config = load_config()
    converted = convert_text(input_path, conversion_mode, config=config, progress=progress, cancel=cancel)
    output_path = save_markdown(
        converted.source, converted.markdown, output_dir, config=config, taken=taken, cancel=cancel,
    )
    if config.open_after_conversion:
        open_path(output_path)
    return output_path


def merge_documents(
    items: list[Converted], title: str, masked: bool, mask_names: dict[str, str] | None = None,
    repeated: list[tuple[str, str]] | None = None,
) -> str:
    """Junta vários documentos em um só Markdown, com índice, na ordem recebida."""
    lines = []
    sections = []
    if masked:
        title = mask_data(title, mask_names)[0]
    for number, item in enumerate(items, 1):
        name = mask_data(item.source.name, mask_names)[0] if masked else item.source.name
        label = f"Documento {number} — {name}"
        lines.append(f"{number}. {name}")
        body = item.body
        own_title = f"# {output_stem(item.source)}"
        if masked:
            own_title = mask_data(own_title, mask_names)[0]
        if body.startswith(own_title + "\n") or body == own_title:
            body = body[len(own_title):].lstrip()
        sections.append(f"# {label}\n\n{body}")
    index = "\n".join(lines)
    if repeated:
        copies = "\n".join(f"- {copy} é cópia idêntica de {original}" for copy, original in repeated)
        if masked:
            copies = mask_data(copies, mask_names)[0]
        index += f"\n\n## Cópias idênticas (incluídas uma vez só)\n\n{copies}"
    content = f"# {title}\n\n## Índice\n\n" + index + "\n\n---\n\n" + "\n\n---\n\n".join(sections)
    from datetime import datetime

    header = front_matter(
        {
            "reunido_em": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "documentos": len(items),
            "ocr": any(item.used_ocr for item in items),
            "tokens_aprox": estimate_tokens(content),
            "dados_mascarados": True if masked else None,
            "avisos": "; ".join(dict.fromkeys(warning for item in items for warning in item.warnings)),
        }
    )
    return f"{header}\n\n{content}"


def _resolve_conversion_mode(source: Path, conversion_mode: str) -> str:
    detected = detect_file_type(source)
    if conversion_mode == "auto" or conversion_mode == "pdf_ocr" and detected in {"p7s", "archive"}:
        return detected
    if conversion_mode == "docx":
        if detected not in {"docx", "word_legacy"}:
            raise ValueError("O modo Word aceita apenas .docx, .doc, .rtf ou .odt.")
        return detected
    if conversion_mode in {"pdf", "pdf_ocr"}:
        if source.suffix.lower() != ".pdf":
            raise ValueError("O modo PDF aceita apenas arquivos .pdf.")
        return "pdf"
    if conversion_mode == "image":
        if detected != "image":
            raise ValueError("O modo imagem aceita apenas .png, .jpg, .jpeg, .webp, .tif, .tiff, .bmp ou .gif.")
        return "image"
    if conversion_mode == "html":
        if detected != "html":
            raise ValueError("O modo HTML aceita apenas .html, .htm, .xhtml, .mhtml ou .mht.")
        return "html"
    if conversion_mode == "excel":
        if detected != "excel":
            raise ValueError("O modo Excel aceita apenas .xlsx, .xlsm, .xltx, .xltm, .xls, .csv ou .tsv.")
        return "excel"
    raise ValueError(f"Modo de conversão desconhecido: {conversion_mode}")
