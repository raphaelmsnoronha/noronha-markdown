"""Extração de texto digital e OCR por página de PDF."""
from __future__ import annotations

from collections import Counter

import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import fitz
from PIL import Image, ImageDraw

from config import AppConfig
from converters.common import ConversionCancelled, ConversionResult, ProgressFn, check_cancel, report
from converters.conferencia import MARK, aviso_conferencia, marcar_numeros
from converters.ocr import recognize_image, tessdata_env
from converters.ocr_fix import fix_legal_ocr, legal_fix_warning
from converters.processes import run_process
from postprocess import clean_page_furniture, page_heading

logger = logging.getLogger("markdown_converter")
_pdf_lock = threading.Lock()
_LIGATURES = str.maketrans({"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl"})


def _workers(config: AppConfig) -> int:
    return config.ocr_workers or max(1, (os.cpu_count() or 2) - 1)


def _text_blocks(page: fitz.Page) -> list[tuple]:
    return [block for block in page.get_text("blocks", sort=True) if block[6] == 0 and block[4].strip()]


def _classify(page: fitz.Page, config: AppConfig) -> str:
    rect = page.rect * page.derotation_matrix
    area = abs(rect)
    if not area:
        return "branca"
    chars = sum(len(word[4]) for word in page.get_text("words"))
    cover = max((abs(fitz.Rect(info["bbox"]) & rect) / area for info in page.get_image_info()), default=0.0)
    if not chars:
        if cover > 0 or page.get_drawings():
            return "ocr"
        # Anotação ou campo de formulário pode ter conteúdo: não é página em branco.
        return "texto" if page.first_annot or page.first_widget else "branca"
    if chars < config.min_pdf_text_chars and cover >= 0.02:
        return "ocr"
    if cover > 0 and cover >= config.image_page_coverage:
        text_area = sum(abs(fitz.Rect(block[:4]) & rect) for block in _text_blocks(page)) / area
        if text_area <= 0.15:
            return "mista"
    return "texto"


def _unread_image(page: fitz.Page) -> bool:
    """Imagem que ocupa boa parte de uma página digital e não tem texto em cima (comprovante, print)."""
    try:
        rect = page.rect * page.derotation_matrix
        words = [fitz.Rect(word[:4]) for word in page.get_text("words")]
        for info in page.get_image_info():
            box = fitz.Rect(info["bbox"]) & rect
            if abs(box) >= 0.2 * abs(rect) and sum(box.contains((w.tl + w.br) / 2) for w in words) < 3:
                return True
    except (RuntimeError, ValueError):
        pass
    return False


def _classify_pages(
    document: fitz.Document, config: AppConfig, force_ocr: bool, cancel: threading.Event | None = None,
) -> dict[int, str]:
    pages = {}
    for index, page in enumerate(document):
        check_cancel(cancel)
        try:
            kind = _classify(page, config)
            pages[index] = "branca" if kind == "branca" else ("ocr" if force_ocr else kind)
        except (RuntimeError, ValueError):
            logger.warning("Não foi possível classificar a página %s do PDF.", index + 1, exc_info=True)
            pages[index] = "texto"
    return pages


def _ocr_timeout(config: AppConfig) -> RuntimeError:
    return RuntimeError(
        f"O OCR passou do limite de {config.ocr_timeout_min} minutos e foi interrompido. "
        "Aumente 'ocr_timeout_min' no config.json ou divida o PDF."
    )


def _remaining(deadline: float | None, config: AppConfig) -> float:
    if deadline is None:
        return 0.0
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _ocr_timeout(config)
    return remaining


def _run_ocrmypdf(
    source: Path,
    target: Path,
    config: AppConfig,
    mode: str,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
    page_count: int = 0,
    deadline: float | None = None,
) -> bool:
    exe = shutil.which("ocrmypdf")
    if not exe:
        logger.warning("OCRmyPDF não encontrado; usando o OCR interno.")
        return False
    cmd = [exe, "-l", config.ocr_language, "--rotate-pages", "--rotate-pages-threshold", "3",
           "--output-type", "pdf", "--optimize", "0", "--jobs", str(_workers(config) + 1), mode]
    if mode != "--redo-ocr":
        cmd.append("--deskew")
    cmd.extend(("-q", str(source), str(target)))
    env = os.environ.copy()
    env.pop("TESSDATA_PREFIX", None)
    env.update(tessdata_env(config, need_configs=True))
    # O processo pode ser encerrado antes que o OCRmyPDF remova seus próprios temporários.
    for name in ("TMPDIR", "TEMP", "TMP"):
        env[name] = str(target.parent.resolve())
    errors_path = target.with_suffix(".stderr.txt")
    pages = f" de {page_count} página(s)" if page_count else ""

    def on_wait(elapsed: float) -> None:
        report(progress, f"OCR{pages}… {int(elapsed // 60):02d}:{int(elapsed % 60):02d}")

    try:
        with errors_path.open("wb") as errors:
            code = run_process(cmd, env=env, stderr=errors, timeout=_remaining(deadline, config),
                               cancel=cancel, on_wait=on_wait)
    except subprocess.TimeoutExpired as exc:
        raise _ocr_timeout(config) from exc
    except OSError:
        logger.warning("Não foi possível executar o OCRmyPDF.", exc_info=True)
        return False
    if code == 0 and target.is_file():
        return True
    logger.warning("OCRmyPDF falhou (código %s); usando o OCR interno.", code)
    return False


def _raw_pages(document: fitz.Document, indexes: list[int], cancel: threading.Event | None = None) -> dict[int, str]:
    texts = {}
    for index in indexes:
        check_cancel(cancel)
        try:
            texts[index] = document[index].get_text().strip()
        except (RuntimeError, ValueError):
            logger.warning("Não foi possível recuperar a página %s.", index + 1, exc_info=True)
            texts[index] = ""
    return texts


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.findall(r"[^\W\d_]{3,}", text)


def _numbers(text: str) -> Counter[str]:
    return Counter(re.findall(r"\d+(?:[.,]\d+)*", unicodedata.normalize("NFKC", text)))


def _repair_legacy_tables(text: str) -> str:
    def repair(match: re.Match[str]) -> str:
        columns = match[1].split("|")
        merged = match[3].split("|")
        if (len(columns) < 2 or len(merged) != len(columns) or not merged[0].strip() or len(set(merged)) != 1
                or any(label.strip() != f"Col{i}" for i, label in enumerate(columns[1:], 2))):
            return match[0]
        # O legado promove texto acima da tabela a cabeçalho e repete a célula mesclada.
        header = "|" + merged[0] + "|" * len(columns)
        return f"{columns[0].strip()}\n\n{header}\n{match[2]}"

    return re.sub(r"^\|([^\\\n]+)\|\n(\|(?: *---+ *\|)+)\n\|([^\\\n]+)\|$", repair, text, flags=re.M)


_TEXT_BLOCK = 10  # páginas digitais por chamada do extrator (para mostrar o andamento)


_PARALLEL_PAGES = 60  # abaixo disso, abrir processos custa mais do que ler em fila
_TEXT_PROCESSES = 6  # cada processo abre o PDF inteiro: limita a memória


_STALL_SECONDS = 180  # sem nenhum bloco pronto nesse tempo, os processos travaram


def _extract_block(document: fitz.Document, page_numbers: list[int], layout: bool) -> dict[int, str]:
    import pymupdf4llm

    if hasattr(pymupdf4llm, "use_layout"):
        pymupdf4llm.use_layout(layout)
    options = {"use_ocr": False} if layout else {}
    # ignore_images: o programa só gera texto, e PDFs de processo referenciam centenas de
    # imagens repetidas em cada página (sem isso, ~13 s por página em vez de ~0,8 s).
    chunks = pymupdf4llm.to_markdown(document, pages=page_numbers, page_chunks=True,
                                     show_progress=False, ignore_images=True, **options)
    if len(chunks) != len(page_numbers):
        raise RuntimeError("O extrator retornou um número de páginas diferente do solicitado.")
    texts = [chunk.get("text", "").strip() for chunk in chunks]
    if not layout:
        texts = [_repair_legacy_tables(text) for text in texts]
    return dict(zip(page_numbers, texts))


_worker_document: fitz.Document | None = None  # só existe dentro dos processos de leitura


def _open_in_worker(path: str) -> None:
    global _worker_document
    _worker_document = fitz.open(path)


def _block_in_worker(page_numbers: list[int], layout: bool) -> dict[int, str]:
    return _extract_block(_worker_document, page_numbers, layout)


def _parallel_blocks(
    path: str, blocks: list[list[int]], layout: bool, workers: int, total: int,
    cancel: threading.Event | None, progress: ProgressFn | None,
) -> dict[int, str]:
    """Os mesmos blocos da leitura em fila (o resultado não muda), em vários processos."""
    pages: dict[int, str] = {}
    pool = ProcessPoolExecutor(max_workers=workers, initializer=_open_in_worker, initargs=(path,))
    finished = False
    try:
        pending = {pool.submit(_block_in_worker, block, layout) for block in blocks}
        last = time.monotonic()
        while pending:
            done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
            check_cancel(cancel)
            if done:
                last = time.monotonic()
            elif time.monotonic() - last > _STALL_SECONDS:
                raise BrokenProcessPool("Os processos de leitura pararam de responder.")
            for future in done:
                pages.update(future.result())
                report(progress, f"Texto: página {len(pages)} de {total}")
        finished = True
        return pages
    finally:
        if not finished:  # cancelado ou com erro: não espera o bloco em andamento
            for process in list((getattr(pool, "_processes", None) or {}).values()):
                process.terminate()
        pool.shutdown(wait=True, cancel_futures=True)


def _markdown_pages(
    document: fitz.Document, config: AppConfig, indexes: list[int], warnings: list[str],
    cancel: threading.Event | None = None, progress: ProgressFn | None = None,
) -> dict[int, str]:
    if not indexes:
        return {}
    import pymupdf4llm

    def to_markdown(page_numbers: list[int], layout: bool) -> dict[int, str]:
        return _extract_block(document, page_numbers, layout)

    previous_layout = getattr(pymupdf4llm, "_use_layout", False)
    layout = previous_layout and config.pdf_layout != "off"
    try:
        try:
            pages = {}
            blocks = [indexes[start:start + _TEXT_BLOCK] for start in range(0, len(indexes), _TEXT_BLOCK)]
            workers = min(_workers(config), _TEXT_PROCESSES, len(blocks))
            if len(indexes) >= _PARALLEL_PAGES and workers > 1 and Path(document.name).is_file():
                try:
                    pages = _parallel_blocks(document.name, blocks, layout, workers, len(indexes), cancel, progress)
                except (BrokenProcessPool, OSError):
                    logger.warning("Leitura em paralelo falhou; lendo uma página de cada vez.", exc_info=True)
                    pages = {}
            for block in blocks:
                if block[0] in pages:
                    continue
                check_cancel(cancel)
                pages.update(to_markdown(block, layout))
                report(progress, f"Texto: página {len(pages)} de {len(indexes)}")
        except (RuntimeError, ValueError, TypeError, IndexError, KeyError, ImportError, OSError):
            logger.warning("Falha ao extrair Markdown do PDF; tentando recuperar o texto.", exc_info=True)
            pages = _raw_pages(document, indexes, cancel)
            warnings.append("PDF com defeito")
            return pages
        raw = _raw_pages(document, indexes, cancel)
        raw_words = {index: _words(text) for index, text in raw.items()}

        raw_numbers = {index: _numbers(text) for index, text in raw.items()}

        def recall(index: int, text: str) -> float:
            found = set(_words(text))
            words = sum(word in found for word in raw_words[index]) / max(1, len(raw_words[index])) \
                if raw_words[index] else 1.0
            # Valor que some é pior que palavra: cada ocorrência conta, e faltar 2% já reprova.
            total = sum(raw_numbers[index].values())
            kept = total - sum((raw_numbers[index] - _numbers(text)).values())
            return min(words, 1.0 if not total or kept >= 0.98 * total else kept / total * 0.9)

        # O extrator às vezes troca letras pelo símbolo U+FFFD que o texto simples lê certo.
        broken = [index for index in indexes if pages[index].count("\ufffd") > raw[index].count("\ufffd")]
        for index in broken:
            pages[index] = raw[index]
        if broken:
            warnings.append(f"{len(broken)} página(s): usado o texto simples (letras quebradas no extrator)")

        if not layout:
            # O extrator às vezes descarta trechos (ou a página inteira); aí vale o texto simples.
            lost = [index for index in indexes
                    if len(raw_words[index]) + len(raw_numbers[index]) >= 20 and recall(index, pages[index]) < 0.9]
            for index in lost:
                pages[index] = raw[index]
            if lost:
                if len(lost) <= 8:
                    where = "Página(s) " + ", ".join(str(index + 1) for index in lost)
                else:
                    where = f"{len(lost)} páginas"
                warnings.append(f"{where}: usado o texto simples (o extrator perdia palavras)")
            return pages

        weak = []
        for index in indexes:
            # Uma tabela curta pode concentrar quase todo o conteúdo útil da página.
            minimum_words = 8 if re.search(r"^\|(?: *---+ *\|)+", pages[index], re.M) else 20
            if index not in broken and len(raw_words[index]) + len(raw_numbers[index]) >= minimum_words and recall(index, pages[index]) < 0.985:
                weak.append(index)
        if weak:
            try:
                legacy = to_markdown(weak, False)
            except (RuntimeError, ValueError, TypeError, IndexError, KeyError, ImportError, OSError):
                logger.warning("Falha no modo legado; tentando recuperar o texto do PDF.", exc_info=True)
                legacy = {}
            for index in weak:
                recovered = legacy.get(index, "")
                best = recall(index, recovered) >= max(0.9, recall(index, pages[index]))
                pages[index] = recovered if best else raw[index]
            page_numbers = ", ".join(str(index + 1) for index in weak)
            warnings.append(f"Página(s) {page_numbers}: texto refeito por divergência do modo layout")
        return pages
    finally:
        if hasattr(pymupdf4llm, "use_layout"):
            pymupdf4llm.use_layout(previous_layout)


def _render_page(page: fitz.Page, kind: str, config: AppConfig) -> tuple[Image.Image, list[str], list[str]]:
    zoom = min(config.pdf_render_dpi / 72, 5000 / max(page.rect.width, page.rect.height, 1))
    scale = fitz.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=scale, colorspace=fitz.csRGB, alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    above, below = [], []
    if kind == "mista":
        draw = ImageDraw.Draw(image)
        for block in _text_blocks(page):
            rect = fitz.Rect(block[:4]) * page.rotation_matrix
            (above if (rect.y0 + rect.y1) / 2 < (page.rect.y0 + page.rect.y1) / 2 else below).append(block[4].strip())
            mask = (rect + (-2, -2, 2, 2)) * scale
            draw.rectangle((mask.x0 - pix.x, mask.y0 - pix.y, mask.x1 - pix.x, mask.y1 - pix.y), fill="white")
    return image, above, below


_OCR_FAILED = "[OCR falhou nesta página; confira o original.]"
_BLANK_PAGE = "[Página em branco]"


def _internal_ocr(
    document: fitz.Document,
    kinds: dict[int, str],
    config: AppConfig,
    progress: ProgressFn | None,
    cancel: threading.Event | None,
    deadline: float | None,
) -> dict[int, tuple[str, int]]:
    if not kinds:
        return {}
    queue = iter(kinds.items())
    texts = {}
    pending = {}  # leitura em andamento -> impressão digital da imagem
    waiting = {}  # impressão digital -> páginas que esperam essa leitura
    done_images = {}  # páginas idênticas (folha repetida, carimbo) são lidas uma vez só
    stop = threading.Event()
    workers = _workers(config)
    report(progress, f"OCR: página 0 de {len(kinds)}")  # marca o início do OCR (tempo estimado)

    def place(index: int, above: list[str], below: list[str], result: tuple[str, int]) -> None:
        text, changes = result
        parts = ("\n".join(above), text.strip(), "\n".join(below))
        texts[index] = ("\n\n".join(part for part in parts if part), changes)
        report(progress, f"OCR: página {len(texts)} de {len(kinds)}")

    def read(image: Image.Image) -> tuple[str, int]:
        with image:
            try:
                return recognize_image(image, config, cancel=stop)
            except ConversionCancelled:
                raise
            except (RuntimeError, ValueError, OSError, Image.DecompressionBombError):
                # Uma página ruim não derruba o documento; o texto digital dela é mantido.
                logger.warning("Falha no OCR de uma página.", exc_info=True)
                return _OCR_FAILED, 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            while True:
                while len(pending) < workers * 2 and (job := next(queue, None)) is not None:
                    check_cancel(cancel)
                    _remaining(deadline, config)
                    index, kind = job
                    try:
                        image, above, below = _render_page(document[index], kind, config)
                    except (RuntimeError, ValueError, OSError, Image.DecompressionBombError):
                        logger.warning("Falha ao preparar a página %d.", index + 1, exc_info=True)
                        texts[index] = (_OCR_FAILED, 0)
                        continue
                    if image.getextrema() == ((255, 255),) * 3:
                        image.close()
                        texts[index] = ("\n\n".join(above + below) or _BLANK_PAGE, 0)
                    else:
                        key = (image.size, hashlib.sha256(image.tobytes()).digest())
                        if key in done_images:
                            image.close()
                            place(index, above, below, done_images[key])
                        elif key in waiting:
                            image.close()
                            waiting[key].append((index, above, below))
                        else:
                            waiting[key] = [(index, above, below)]
                            pending[pool.submit(read, image)] = key
                if not pending:
                    break
                done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                check_cancel(cancel)
                _remaining(deadline, config)
                for future in done:
                    key = pending.pop(future)
                    done_images[key] = future.result()
                    for index, above, below in waiting.pop(key):
                        place(index, above, below, done_images[key])
            check_cancel(cancel)
            _remaining(deadline, config)
        finally:
            stop.set()
            for future in pending:
                future.cancel()
            # A saída do executor aguarda a limpeza dos Jobs do Windows, também ao cancelar.
    return texts


def _extract_pdf(
    path: Path, config: AppConfig, force_ocr: bool, progress: ProgressFn | None,
    cancel: threading.Event | None,
) -> tuple[list[str], str, list[str], tuple[int, ...], set[int]]:
    warnings: list[str] = []
    method = "pdf-text"
    fixes: dict[int, int] = {}
    with fitz.open(path) as document:
        if document.needs_pass:
            raise RuntimeError("PDF protegido por senha.")
        classes = _classify_pages(document, config, force_ocr, cancel)
        blank = {index for index, kind in classes.items() if kind == "branca"}
        ocr = {index: kind for index, kind in classes.items() if kind not in {"texto", "branca"}}
        digital = [index for index, kind in classes.items() if kind == "texto"]
        mixed = sum(kind == "mista" for kind in ocr.values())
        unread = [index + 1 for index, kind in classes.items() if kind == "texto" and _unread_image(document[index])]
        if unread:
            shown = ", ".join(map(str, unread[:20])) + (" e outras" if len(unread) > 20 else "")
            warnings.append(f"Imagem não lida na(s) página(s) {shown}; se tiver texto, use Forçar OCR")
        report(progress, f"Lendo {document.page_count} página(s)…")
        pages = _markdown_pages(document, config, digital, warnings, cancel, progress)
        deadline = time.monotonic() + config.ocr_timeout_min * 60 if config.ocr_timeout_min else None
        if ocr:
            method = "pdf-ocr"
            fallback = ocr
            if config.use_ocrmypdf:
                mode = "--force-ocr" if force_ocr else "--redo-ocr" if mixed else "--skip-text"
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                    target = Path(tmp) / "ocr.pdf"
                    if _run_ocrmypdf(path, target, config, mode, progress, cancel, len(ocr), deadline):
                        try:
                            with fitz.open(target) as ocred:
                                if ocred.page_count != document.page_count:
                                    raise ValueError("O OCRmyPDF mudou a quantidade de páginas.")
                                for index in ocr:
                                    check_cancel(cancel)
                                    extracted = marcar_numeros(ocred[index].get_text().strip())
                                    if config.ocr_legal_fix:
                                        extracted, fixes[index] = fix_legal_ocr(extracted)
                                    pages[index] = extracted
                                fallback = {index: kind for index, kind in ocr.items() if len(pages[index].split()) < 80}
                                method = "pdf-ocrmypdf"
                        except (RuntimeError, ValueError, OSError):
                            logger.warning("Não foi possível verificar a saída do OCRmyPDF.", exc_info=True)
                    if method == "pdf-ocr":
                        warnings.append("OCRmyPDF falhou; usado o OCR interno")
                        for index in ocr:
                            pages.pop(index, None)
                            fixes.pop(index, None)
            if fallback:
                replaced = 0
                for index, (text, count) in _internal_ocr(document, fallback, config, progress, cancel, deadline).items():
                    if _OCR_FAILED in text and pages.get(index):
                        continue  # fica o texto do OCRmyPDF
                    if len(text) > len(pages.get(index, "")):
                        pages[index] = text
                        fixes[index] = count
                        replaced += 1
                if method == "pdf-ocrmypdf" and replaced:
                    method = "pdf-ocrmypdf+interno"
                    warnings.append(f"OCRmyPDF deixou {replaced} página(s) com pouco texto; refeitas pelo OCR interno")
            if mixed:
                warnings.append(f"{mixed} página(s) escaneada(s) com carimbo em texto: OCR aplicado ao corpo")
            failed = [index for index in ocr if _OCR_FAILED in pages.get(index, "")]
            if failed:
                if not any(text and _OCR_FAILED not in text for text in pages.values()):
                    raise RuntimeError("O OCR falhou em todas as páginas do PDF.")
                warnings.append("OCR falhou na(s) página(s) " + ", ".join(str(index + 1) for index in failed)
                                + "; confira o original")
            missing = [index for index in ocr if not pages.get(index)]
            pages.update(_raw_pages(document, missing, cancel))
        if document.is_repaired or "PDF com defeito" in warnings:
            if len(blank) < len(classes) and not any(pages.values()):
                raise RuntimeError("Não foi possível ler o PDF: o arquivo está danificado ou incompleto.")
            if "PDF com defeito" in warnings:
                warnings.remove("PDF com defeito")
            recovered = sum(bool(pages.get(index)) or index in blank for index in classes)
            warnings.append(f"PDF com defeito: {recovered} de "
                            f"{document.page_count} páginas recuperadas")
        count = sum(fixes.values())
        if count:
            warnings.append(legal_fix_warning(count))
        marks = {index + 1: pages.get(index, "").count(MARK) for index in ocr}
        if any(marks.values()):
            warnings.append(aviso_conferencia(marks))
        normalized = [
            unicodedata.normalize("NFC", pages.get(index, "").translate(_LIGATURES))
            for index in classes
        ]
        failed_pages = tuple(
            index + 1
            for index in classes
            if index not in blank and (not normalized[index].strip() or _OCR_FAILED in normalized[index])
        )
        return normalized, method, warnings, failed_pages, blank


_PJE_FOOTER = re.compile(r"Num\.\s*(\d+)\s*-\s*P[áa]g\.\s*\d+")
_PJE_SIGNED = re.compile(r"Assinado eletronicamente por:.*?(\d\d/\d\d/\d{4})", re.S)


def _pje_starts(path: Path, cancel: threading.Event | None) -> dict[int, str]:
    """Página em que começa cada documento do PJe -> marcador com id, data e título."""
    import pymupdf

    starts: dict[int, str] = {}
    ids: set[str] = set()
    current = ""
    with pymupdf.open(path) as document:
        titles: dict[int, str] = {}
        for _, title, page_number in document.get_toc():
            titles.setdefault(page_number - 1, " ".join(title.split()))
        for index, page in enumerate(document):
            check_cancel(cancel)
            area = pymupdf.Rect(0, page.rect.height * 0.85, page.rect.width, page.rect.height)
            try:
                footer = page.get_text(clip=area)
            except (RuntimeError, ValueError):
                continue
            found = _PJE_FOOTER.findall(footer)
            if not found or found[-1] == current:
                continue
            current = found[-1]
            ids.add(current)
            signed = _PJE_SIGNED.search(footer)
            title = titles.get(index, "").replace("|", "/").replace("]", ")")
            starts[index] = f"[doc PJe {current} | {signed[1] if signed else ''} | {title}]"
    return starts if len(ids) > 1 else {}


def _page_notes(path: Path, cancel: threading.Event | None) -> dict[int, list[str]]:
    """Comentários (balões e marcações) que não fazem parte do texto da página."""
    import pymupdf

    notes: dict[int, list[str]] = {}
    with pymupdf.open(path) as document:
        for index, page in enumerate(document):
            check_cancel(cancel)
            found = [" ".join((annot.info.get("content") or "").split()) for annot in page.annots()
                     if annot.type[1] != "FreeText"]  # a caixa de texto já sai no corpo
            if found := [note for note in found if note]:
                notes[index] = found
    return notes


def convert_pdf(
    path: Path,
    config: AppConfig,
    force_ocr: bool = False,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
) -> ConversionResult:
    # PyMuPDF e a seleção do motor de layout são globais ao processo.
    while not _pdf_lock.acquire(timeout=0.2):
        check_cancel(cancel)
    try:
        check_cancel(cancel)
        pages, method, warnings, failed_pages, blank = _extract_pdf(path, config, force_ocr, progress, cancel)
        pje = _pje_starts(path, cancel)
        notes = _page_notes(path, cancel)
    finally:
        _pdf_lock.release()

    if not pages or (len(blank) < len(pages) and not any(text for index, text in enumerate(pages) if index not in blank)):
        raise RuntimeError("Nenhuma página retornou texto.")
    if config.clean_headers_footers:
        pages, removed = clean_page_furniture(pages)
        if removed:
            logger.info("Cabeçalho/rodapé removido (%d item(ns)).", len(removed))
    parts = [f"# {path.stem}"]
    for index, text in enumerate(pages):
        number = index + 1
        heading = page_heading(number, config.compact_page_marks)
        page_text = _BLANK_PAGE if index in blank else (text or "[Sem texto extraído nesta página.]")
        mark = f"{pje[index]}\n\n" if index in pje else ""
        extra = "".join(f"\n\n> Comentário no PDF: {note}" for note in notes.get(index, []))
        parts.append(f"{heading}\n\n{mark}{page_text}{extra}")
    return ConversionResult(markdown="\n\n".join(parts), method=method, used_ocr=method != "pdf-text",
                            pages=len(pages), warnings=tuple(warnings), failed_pages=failed_pages)
