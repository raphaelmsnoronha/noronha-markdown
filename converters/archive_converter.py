"""Converte o conteúdo de .zip e .rar em um só Markdown.

Proteções: os nomes de dentro do .zip nunca viram caminho no disco (zip-slip), o .rar é
conferido antes de extrair, e há limite de quantidade, tamanho, compressão e aninhamento.
"""
from __future__ import annotations

import hashlib
import lzma
import os
import re
import subprocess
import tempfile
import threading
import unicodedata
import zipfile
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath

from converters.common import (
    ConversionCancelled, ConversionResult, ProgressFn, achar_programa, check_cancel, report,
)
from converters.processes import run_process
from file_detector import is_supported

MAX_NIVEL = 3
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(\.|$)")


class LimiteExcedido(RuntimeError):
    """Interrompe tudo; não é tratado como falha de um só arquivo de dentro."""

    mensagem_pronta = True  # errors.friendly_error mostra o texto como está


class Orcamento:
    """Limites somados de todo o conteúdo, inclusive o que está aninhado."""

    def __init__(self, arquivos: int = 2000, total: int = 2 * 1024**3, taxa: int = 200,
                 folga: int = 50 * 1024**2) -> None:
        self.arquivos, self.total, self.taxa, self.folga = arquivos, total, taxa, folga

    def contar(self) -> None:
        self.arquivos -= 1
        if self.arquivos < 0:
            raise LimiteExcedido("O arquivo compactado tem arquivos demais. Descompacte e converta por partes.")

    def gastar(self, size: int) -> None:
        self.total -= size
        if self.total < 0:
            raise LimiteExcedido("O conteúdo descompactado é grande demais (possível arquivo armadilha).")

    def conferir_taxa(self, size: int, compressed: int) -> None:
        if size > self.folga and size > self.taxa * max(1, compressed):
            raise LimiteExcedido("Taxa de compressão anormal: possível arquivo armadilha. Nada foi convertido.")


def _unsafe(name: str) -> bool:
    name = name.replace("\\", "/")
    return name.startswith("/") or bool(re.match(r"[A-Za-z]:", name)) or ".." in name.split("/")


def _safe_name(name: str) -> str:
    base = PurePosixPath(name.replace("\\", "/")).name
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).rstrip(". ") or "arquivo"
    if _RESERVED.match(base):
        base = "_" + base
    if len(base) > 120:
        suffix = Path(base).suffix[:12]
        base = base[:120 - len(suffix)] + suffix
    return base


def _wanted(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return "__MACOSX" not in parts and parts[-1] not in {".DS_Store", "Thumbs.db", "desktop.ini"}


def _zip_name(info: zipfile.ZipInfo) -> str:
    return unicodedata.normalize("NFC", _raw_zip_name(info))


def _raw_zip_name(info: zipfile.ZipInfo) -> str:
    """Sempre em NFC (o Finder compacta em NFD). Nomes sem a marca de UTF-8 vêm de programas antigos, em geral cp850 no Brasil."""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for encoding in ("utf-8", "cp850"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


def _zip_members(source: Path, folder: Path, budget: Orcamento, skipped: list,
                 cancel: threading.Event | None) -> Iterator[tuple[str, Path]]:
    with zipfile.ZipFile(source) as package:
        for number, info in enumerate(package.infolist(), 1):
            check_cancel(cancel)
            name = _zip_name(info)
            if info.is_dir() or not _wanted(name):
                continue
            budget.contar()
            if _unsafe(name):
                skipped.append((name, "caminho suspeito"))
                continue
            if info.flag_bits & 0x1:
                skipped.append((name, "protegido por senha"))
                continue
            if not is_supported(Path(_safe_name(name))):
                skipped.append((name, "formato não suportado"))
                continue
            target = folder / f"{number:05d}" / _safe_name(name)
            target.parent.mkdir()
            written = 0
            try:
                with package.open(info) as origin, target.open("wb") as destination:
                    while block := origin.read(1 << 20):
                        check_cancel(cancel)
                        written += len(block)
                        budget.conferir_taxa(written, info.compress_size)
                        budget.gastar(len(block))
                        destination.write(block)
            except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, NotImplementedError,
                    EOFError, OSError):
                skipped.append((name, "corrompido ou com compressão não suportada"))
                continue
            yield name, target


def _find_rar_tool() -> tuple[str, str] | None:
    for name in ("7z", "7zz", "7za"):
        if found := achar_programa(name):
            return "7z", found
    if os.name == "nt":
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            candidate = Path(os.environ.get(variable, "")) / "7-Zip" / "7z.exe"
            if candidate.is_absolute() and candidate.is_file():
                return "7z", str(candidate)
    if found := achar_programa("unrar"):
        return "unrar", found
    return None


def _run(command: list[str], output: Path, cancel: threading.Event | None, on_wait=None) -> int:
    try:
        with output.open("wb") as file:
            return run_process(command, timeout=1800, cancel=cancel, stdout=file, on_wait=on_wait)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("A descompactação excedeu o tempo limite.") from exc


def _listing(kind: str, text: str) -> list[dict[str, str]]:
    """Entradas da listagem do 7z (-slt) ou do unrar (lt)."""
    if kind == "7z":
        text = text.partition("\n----------\n")[2]
        line_re, name_key = re.compile(r"([A-Za-z ]+?) = (.*)$"), "Path"
    else:
        line_re, name_key = re.compile(r"\s*([A-Za-z ]+?): (.*)$"), "Name"
    entries: list[dict[str, str]] = []
    for line in text.splitlines():
        match = line_re.match(line)
        if not match:
            continue
        if match[1] == name_key:
            entries.append({"name": match[2]})
        elif entries:
            entries[-1][match[1]] = match[2]
    return entries


def _rar_members(source: Path, folder: Path, budget: Orcamento, skipped: list,
                 cancel: threading.Event | None) -> Iterator[tuple[str, Path]]:
    tool = _find_rar_tool()
    if not tool:
        raise RuntimeError(
            "Para abrir .rar é preciso ter o 7-Zip ou o UnRAR instalado. Instale um deles ou descompacte antes."
        )
    kind, exe = tool
    listing, extracted = folder / "lista.txt", folder / "x"
    extracted.mkdir()
    command = ([exe, "l", "-slt", "-sccUTF-8", "-p-", "--", str(source)] if kind == "7z"
               else [exe, "lt", "-p-", "--", str(source)])
    if _run(command, listing, cancel) != 0:
        raise RuntimeError("Não foi possível abrir o .rar: está corrompido ou protegido por senha.")
    total = 0
    # Confere tudo antes de extrair qualquer coisa.
    for entry in _listing(kind, listing.read_text(encoding="utf-8", errors="replace")):
        is_link = (any(entry.get(key) for key in ("Symbolic Link", "Hard Link", "Target"))
                   or "link" in entry.get("Type", "").lower()
                   or re.search(r"(^| )l[rwx-]{9}", entry.get("Attributes", "")))
        if _unsafe(entry["name"]) or is_link:
            raise RuntimeError("O .rar tem caminhos ou atalhos suspeitos. Nada foi extraído.")
        if entry.get("Encrypted") == "+":
            raise RuntimeError("O .rar é protegido por senha. Descompacte antes de converter.")
        if entry.get("Folder") == "+" or entry.get("Type") == "Directory":
            continue
        budget.contar()
        size = entry.get("Size", "")
        total += int(size) if size.isdigit() else 0
    budget.conferir_taxa(total, source.stat().st_size)
    if total > budget.total:
        budget.gastar(total)

    def watch(_: float) -> None:  # o tamanho declarado na listagem pode mentir
        size = 0
        for current, _dirs, names in os.walk(extracted):
            for name in names:
                try:
                    size += os.lstat(os.path.join(current, name)).st_size
                except OSError:
                    pass
        if size > budget.total:
            budget.gastar(size)

    command = ([exe, "x", "-y", "-aou", "-p-", f"-o{extracted}", "--", str(source)] if kind == "7z"
               else [exe, "x", "-y", "-p-", "-inul", "--", str(source), str(extracted) + os.sep])
    code = _run(command, listing, cancel, watch)
    if code != 0:
        skipped.append((source.name, f"parte do .rar não saiu (código {code})"))
    root = extracted.resolve()
    for current, dirs, names in os.walk(extracted):
        dirs.sort()
        for file_name in sorted(names):
            path = Path(current) / file_name
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            # O 7z no macOS devolve acentos decompostos (NFD); o texto sai sempre em NFC.
            name = unicodedata.normalize("NFC", path.relative_to(extracted).as_posix())
            if not _wanted(name):
                continue
            budget.gastar(path.stat().st_size)
            if is_supported(path):
                yield name, path
            else:
                skipped.append((name, "formato não suportado"))


def convert_archive(
    source: Path, converter: Callable, *, orcamento: Orcamento, nivel: int = 0,
    progress: ProgressFn | None = None, cancel: threading.Event | None = None,
) -> ConversionResult:
    if nivel >= MAX_NIVEL:
        raise RuntimeError("Arquivos compactados ou assinados aninhados demais.")
    members = _zip_members if source.suffix.lower() == ".zip" else _rar_members
    sections: list[str] = []
    names: list[str] = []
    skipped: list[tuple[str, str]] = []
    copies: list[tuple[str, str]] = []
    seen: dict[tuple[str, str], str] = {}
    warnings: list[str] = []
    used_ocr, pages = False, 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for name, path in members(source, Path(tmp), orcamento, skipped, cancel):
            with path.open("rb") as file:
                key = (hashlib.file_digest(file, "sha256").hexdigest(), path.suffix.lower())
            if key in seen:
                copies.append((name, seen[key]))
                continue
            report(progress, f"Compactado: {PurePosixPath(name).name}")
            try:
                inner = converter(path)
            except (ConversionCancelled, LimiteExcedido):
                raise
            except Exception as exc:
                skipped.append((name, str(exc)))
                continue
            seen[key] = name
            names.append(name)
            sections.append(f"## Arquivo {len(names)} — {name}\n\n{inner.body}")
            used_ocr = used_ocr or inner.used_ocr
            pages += inner.pages
            warnings.extend(inner.warnings)
            if inner.failed_pages:
                failed = ", ".join(map(str, inner.failed_pages))
                warnings.append(f"{name}: texto não convertido na(s) página(s) {failed}")
    if not sections:
        reasons = "; ".join(dict.fromkeys(reason for _, reason in skipped))
        raise RuntimeError(f"Nenhum arquivo de dentro foi convertido. {reasons}".strip())
    lines = [f"# {source.stem}", "", "## Conteúdo", ""]
    lines += [f"{number}. {name}" for number, name in enumerate(names, 1)]
    if copies:
        lines += ["", "## Cópias idênticas (convertidas uma vez)", ""]
        lines += [f"- {copy} é cópia idêntica de {original}" for copy, original in copies]
    if skipped:
        lines += ["", "## Não convertidos", ""]
        lines += [f"- {name}: {reason}" for name, reason in skipped]
        warnings.append(f"{len(skipped)} arquivo(s) não convertido(s), listados no .md")
    return ConversionResult(
        markdown="\n".join(lines) + "\n\n" + "\n\n---\n\n".join(sections),
        method=source.suffix.lower().lstrip("."), used_ocr=used_ocr, pages=pages,
        warnings=tuple(dict.fromkeys(warnings)),
    )
