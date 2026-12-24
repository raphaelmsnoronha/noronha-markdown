"""OCR de imagem com Tesseract."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event

from PIL import Image, ImageChops, ImageFilter, ImageOps

from config import AppConfig, app_dir, resource_path
from converters.common import check_cancel
from converters.conferencia import marcar_numeros
from converters.ocr_fix import fix_legal_ocr, legal_fix_warning
from converters.processes import run_process

_OCR_TIMEOUT_SECONDS = 120
_DOUBTFUL_CONF = 75  # número lido abaixo disso ganha "[conferir]"
logger = logging.getLogger("markdown_converter")


@dataclass(frozen=True)
class _Word:
    block: int
    par: int
    line: int
    box: tuple[int, int, int, int]  # esquerda, topo, largura, altura
    conf: float
    text: str


@dataclass(frozen=True)
class _Reading:
    """Uma passada do Tesseract: texto corrido e palavras com posição e confiança."""

    text: str
    words: tuple[_Word, ...]


class _OcrTimeoutError(RuntimeError):
    """Erro interno para sinalizar estouro de tempo do Tesseract mantendo RuntimeError."""


def _is_timeout_error(exc: RuntimeError) -> bool:
    return (
        isinstance(exc, _OcrTimeoutError)
        or isinstance(exc.__cause__, subprocess.TimeoutExpired)
        or "passou do limite de" in str(exc)
    )


def _scale_image(image: Image.Image, factor: float) -> Image.Image:
    width = max(1, round(image.width * factor))
    height = max(1, round(image.height * factor))
    return image.resize((width, height), Image.Resampling.LANCZOS)


def tessdata_env(config: AppConfig, *, need_configs: bool = False) -> dict[str, str]:
    tessdata_dir = _resolve_tessdata_dir(config)
    if need_configs and tessdata_dir and not (tessdata_dir / "configs" / "hocr").is_file():
        try:
            tessdata_dir = _tessdata_with_configs(tessdata_dir, _find_tesseract(config))
        except OSError:
            logger.warning("Não foi possível preparar a pasta de dados do OCRmyPDF.", exc_info=True)
            return {}
        if tessdata_dir is None:
            logger.warning("Configurações do Tesseract para OCRmyPDF indisponíveis (configs/hocr).")
    return {"TESSDATA_PREFIX": str(tessdata_dir)} if tessdata_dir else {}


def image_to_text(image: Image.Image | Path, config: AppConfig, *, cancel: Event | None = None) -> str:
    return recognize_image(image, config, cancel=cancel)[0]


def _denoise(image: Image.Image) -> Image.Image:
    """Digitalização granulada: sem limpar o grão, o Tesseract devolve lixo ou nada.

    Grão fechado (mais de um quarto dos pontos destoa dos vizinhos) leva filtro de mediana.
    Grão esparso (pontos soltos) é apagado sem tocar nos traços, para não comer vírgulas.
    Página limpa tem menos de 0,03% de pontos soltos e fica como está.
    """
    gray = ImageOps.grayscale(image)
    smooth = gray.filter(ImageFilter.MedianFilter(3))
    histogram = ImageChops.difference(gray, smooth).histogram()
    if sum(histogram[12:]) > 0.25 * sum(histogram):
        logger.info("Página granulada: ruído filtrado antes do OCR.")
        return smooth.point(lambda value: max(0, min(255, round((value - 76) * 255 / 128))))
    dark = gray.point(lambda value: 255 if value < 150 else 0)
    # Ponto solto: escuro, com quase todos os 25 vizinhos claros.
    lone = ImageChops.multiply(
        dark, gray.filter(ImageFilter.RankFilter(5, 8)).point(lambda value: 255 if value > 200 else 0))
    if lone.histogram()[255] <= 0.001 * gray.width * gray.height:
        return image
    logger.info("Página com pontos soltos: apagados antes do OCR.")
    # Fica o que é denso o bastante para ser traço, mais o que se liga a ele.
    kept = ImageChops.multiply(
        dark, gray.filter(ImageFilter.RankFilter(5, 7)).point(lambda value: 255 if value < 150 else 0))
    for _ in range(3):
        kept = ImageChops.multiply(dark, kept.filter(ImageFilter.MaxFilter(3)))
    return Image.composite(gray, Image.new("L", gray.size, 255), kept.filter(ImageFilter.MaxFilter(3)))


def recognize_image(
    image: Image.Image | Path, config: AppConfig, *, cancel: Event | None = None,
) -> tuple[str, int]:
    check_cancel(cancel)
    if isinstance(image, Path):
        with Image.open(image) as opened:
            return recognize_image(opened, config, cancel=cancel)
    command = str(_find_tesseract(config) or "tesseract")
    # Uma thread por processo: o texto é o mesmo e páginas em paralelo não disputam núcleos.
    env = {**os.environ, "OMP_THREAD_LIMIT": os.environ.get("OMP_THREAD_LIMIT") or "1",
           **tessdata_env(config)}
    dpi = image.info.get("dpi") or ()
    if "A" in image.getbands() or "transparency" in image.info:
        rgba = image.convert("RGBA")
        image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), rgba).convert("RGB")
    elif image.mode not in ("L", "RGB"):
        image = image.convert("RGB")

    def prepare(candidate: Image.Image) -> Image.Image:
        if config.ocr_preprocess:
            candidate = _denoise(candidate)
        if config.deskew:
            candidate = deskew(candidate, cancel=cancel)
        return _normalize_background(candidate) if config.ocr_preprocess else candidate

    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "imagem.png"

        def run(candidate: Image.Image, psm: int) -> _Reading:
            check_cancel(cancel)
            candidate.save(source, dpi=dpi, compress_level=1)  # sem perdas, só mais rápido
            return _ocr(command, source, config.ocr_language, psm, env, cancel)

        def first_pass(candidate: Image.Image) -> tuple[Image.Image, _Reading]:
            try:
                return candidate, run(candidate, 3)
            except RuntimeError as exc:
                if not _is_timeout_error(exc):
                    raise
                logger.warning(
                    "Tesseract estourou o tempo na primeira passada; "
                    "tentando novamente com a imagem reduzida a 60%."
                )
                candidate = _scale_image(candidate, 0.6)
                return candidate, run(candidate, 3)

        def second_pass(candidate: Image.Image, reading: _Reading) -> _Reading:
            """PSM 6 recupera texto que a segmentação automática deixa para trás."""
            words = len(reading.text.split())
            if words >= 200 or (words >= 100 and _mean_conf(reading.words) >= 92):
                return reading
            try:
                alt = run(candidate, 6)
            except RuntimeError as exc:
                if not _is_timeout_error(exc):
                    raise
                logger.warning(
                    "Tesseract estourou o tempo na tentativa alternativa (PSM 6); "
                    "mantendo o resultado já obtido."
                )
                return reading
            # Mais palavras com confiança bem menor é lixo de grão, não texto recuperado.
            recovered = len(alt.text.split()) > words * 1.3
            return alt if recovered and _mean_conf(alt.words) >= _mean_conf(reading.words) - 5 else reading

        working_image, reading = first_pass(prepare(image))
        rotation = 0
        # A detecção de orientação (~4 s) só roda quando a leitura não prova que a página está em pé.
        if config.ocr_osd and not _clearly_upright(reading):
            rotation = _detect_rotation(image, command, env, config, cancel)
            if rotation:
                working_image, reading = first_pass(
                    prepare(image.rotate(-rotation, expand=True, fillcolor="white")))
        reading = second_pass(working_image, reading)

        text = reading.text
        if config.ocr_osd and not rotation and (_text_quality(text) < 0.5 or len(text.split()) < 15):
            gray = ImageOps.grayscale(working_image)
            if sum(gray.histogram()[:200]):
                turned = working_image.transpose(Image.Transpose.ROTATE_180)
                try:
                    alt = second_pass(turned, run(turned, 3))
                except RuntimeError as exc:
                    if not _is_timeout_error(exc):
                        raise
                    logger.warning(
                        "Tesseract estourou o tempo na tentativa com rotação de 180°; "
                        "mantendo o resultado já obtido."
                    )
                else:
                    if _text_quality(alt.text) * len(alt.text.split()) > _text_quality(text) * len(text.split()):
                        working_image, reading = turned, alt
        reading = _repair_paragraphs(working_image, reading, run)
    text = marcar_numeros(reading.text, [(word.text, word.conf) for word in reading.words], _DOUBTFUL_CONF)
    if not config.ocr_legal_fix:
        return text, 0
    text, changes = fix_legal_ocr(text)
    if changes:
        logger.info(legal_fix_warning(changes))
    return text, changes


def _mean_conf(words: tuple[_Word, ...]) -> float:
    size = sum(len(word.text) for word in words)
    return sum(word.conf * len(word.text) for word in words) / size if size else 0.0


def _clearly_upright(reading: _Reading) -> bool:
    """Leitura boa em linhas horizontais: página de lado ou de ponta-cabeça não passa aqui."""
    longer = [word for word in reading.words if len(word.text) >= 3]
    if len(longer) < 30 or _mean_conf(reading.words) < 70:
        return False
    return sum(word.box[2] > word.box[3] for word in longer) >= 0.85 * len(longer)


def _repair_paragraphs(image: Image.Image, reading: _Reading, run) -> _Reading:
    """Relê sozinho o bloco de texto em que o Tesseract juntou linhas e comeu a margem esquerda.

    Em foto com linhas de inclinação desigual, a segmentação da página inteira cola o começo
    de duas linhas numa "palavra" alta e ilegível; o mesmo bloco recortado é lido certo.
    """
    blocks: dict[int, list[_Word]] = {}
    for word in reading.words:
        blocks.setdefault(word.block, []).append(word)
    suspects = []
    for key, words in blocks.items():
        if not 8 <= len(words) <= 120 or statistics.median(word.conf for word in words) < 85:
            continue
        height = statistics.median(word.box[3] for word in words)
        # O sintoma é na margem: duas ou mais "palavras" altas e ilegíveis no começo das linhas.
        seen: dict[tuple[int, int], int] = {}
        merged = 0
        for word in words:
            position = seen.get((word.par, word.line), 0)
            seen[word.par, word.line] = position + 1
            merged += position < 2 and word.conf < 50 and word.box[3] > 1.6 * height
        if merged >= 2:
            suspects.append(key)
    if not suspects:
        return reading

    lines = reading.text.split("\n")
    filled = [index for index, line in enumerate(lines) if line.strip()]
    order = list(dict.fromkeys((word.block, word.par, word.line) for word in reading.words))
    if len(filled) != len(order):
        return reading
    for key in reversed(suspects):  # de trás para frente os índices anteriores continuam válidos
        words = blocks[key]
        left = max(0, min(word.box[0] for word in words) - 12)
        top = max(0, min(word.box[1] for word in words) - 8)
        right = min(image.width, max(word.box[0] + word.box[2] for word in words) + 12)
        bottom = min(image.height, max(word.box[1] + word.box[3] for word in words) + 8)
        try:
            alt = run(ImageOps.expand(image.crop((left, top, right, bottom)), border=30, fill="white"), 6)
        except RuntimeError as exc:
            if not _is_timeout_error(exc):
                raise
            continue
        if len(alt.words) < len(words) or _mean_conf(alt.words) < _mean_conf(tuple(words)) + 5:
            continue
        positions = [index for index, line in enumerate(order) if line[0] == key]
        lines[filled[positions[0]]:filled[positions[-1]] + 1] = [
            line for line in alt.text.split("\n") if line.strip()]
        first = next(index for index, word in enumerate(reading.words) if word.block == key)
        moved = tuple(replace(word, block=key) for word in alt.words)
        reading = replace(reading, words=reading.words[:first] + moved + reading.words[first + len(words):])
    return replace(reading, text="\n".join(lines))


def _detect_rotation(image, command, env, config, cancel) -> int:
    tessdata = env.get("TESSDATA_PREFIX")
    if tessdata and not (Path(tessdata) / "osd.traineddata").is_file():
        logger.info("OSD indisponível: osd.traineddata ausente.")
        return 0
    try:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile() as output:
            small = image.copy()
            small.thumbnail((2000, 2000))
            source = Path(directory) / "osd.png"
            small.save(source, dpi=(300, 300))
            code = run_process([command, str(source), "stdout", "--psm", "0", "-l", "osd"],
                               timeout=30, env=env, stdout=output, cancel=cancel)
            if code:
                logger.info("Tesseract não detectou a orientação (código %s).", code)
                return 0
            output.seek(0)
            details = output.read().decode("utf-8", errors="replace")
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        logger.info("Não foi possível detectar a orientação da página.", exc_info=True)
        return 0
    rotation = re.search(r"^Rotate:\s*(90|180|270)\s*$", details, re.M)
    confidence = re.search(r"^Orientation confidence:\s*(\d+(?:\.\d+)?)\s*$", details, re.M)
    if rotation and confidence and float(confidence[1]) >= config.ocr_osd_min_conf:
        return int(rotation[1])
    return 0


def _text_quality(text: str) -> float:
    tokens = text.split()
    if not tokens:
        return 0.0
    normalized = unicodedata.normalize("NFD", text.casefold())
    plain = "".join(char for char in normalized if not unicodedata.combining(char))
    words = re.findall(r"\b[^\W\d_]{2,20}\b", plain)
    return min(1.0, sum(any(char in "aeiou" for char in word) for word in words) / len(tokens))


def _normalize_background(image: Image.Image) -> Image.Image:
    try:
        import numpy as np
    except ImportError:
        return image
    gray = ImageOps.grayscale(image)
    small = gray.resize((max(1, gray.width // 8), max(1, gray.height // 8)))
    bg = small.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(6))
    p5, p95 = np.percentile(np.asarray(bg), (5, 95))
    if p5 >= 200 and p95 - p5 <= 40:
        return image
    bg_full = bg.resize(gray.size, Image.Resampling.BILINEAR)
    normalized = np.asarray(gray, np.float32) / np.maximum(np.asarray(bg_full, np.float32), 1) * 255
    return Image.fromarray(np.clip(normalized, 0, 255).astype(np.uint8))


def _ocr(
    command: str, source: Path, language: str, psm: int, env: dict[str, str], cancel: Event | None,
) -> _Reading:
    base = source.with_name("leitura")
    text_path, table_path = base.with_suffix(".txt"), base.with_suffix(".tsv")
    text_path.unlink(missing_ok=True)
    table_path.unlink(missing_ok=True)
    # Texto e confiança por palavra saem da mesma execução (sem depender de arquivos em configs/).
    args = [command, str(source), str(base), "-l", language, "--oem", "1", "--psm", str(psm),
            "-c", "tessedit_create_txt=1", "-c", "tessedit_create_tsv=1"]
    try:
        with tempfile.TemporaryFile() as errors:
            code = run_process(args, env=env, stderr=errors,
                               timeout=_OCR_TIMEOUT_SECONDS, cancel=cancel)
            if code:
                errors.seek(0)
                detail = errors.read().decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"Falha no OCR com Tesseract (código {code}): {detail}")
        text = text_path.read_bytes().decode("utf-8", errors="replace")
        table = table_path.read_bytes().decode("utf-8", errors="replace")
        return _Reading(text, _parse_tsv(table))
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Tesseract não encontrado. Instale o Tesseract OCR no Windows ou configure "
            "'tesseract_cmd' no config.json."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise _OcrTimeoutError(
            f"O Tesseract passou do limite de {_OCR_TIMEOUT_SECONDS} segundos por tentativa."
        ) from exc


def _parse_tsv(table: str) -> tuple[_Word, ...]:
    words = []
    for row in table.splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) == 12 and cells[0] == "5" and cells[11].strip():
            words.append(_Word(int(cells[2]), int(cells[3]), int(cells[4]),
                               tuple(int(cell) for cell in cells[6:10]), float(cells[10]), cells[11].strip()))
    return tuple(words)


def deskew(image: Image.Image, limit: float = 10.0, step: float = 0.25, *, cancel: Event | None = None) -> Image.Image:
    """Endireita página inclinada (até ±10°) pelo perfil de linhas de texto."""
    try:
        import numpy as np
    except ImportError:
        return image
    gray = ImageOps.grayscale(image)
    scale = 1000 / max(gray.size)
    small = gray.resize((max(1, int(gray.width * scale)), max(1, int(gray.height * scale))))
    ink = small.point(lambda v: 255 if v < 140 else 0)
    scores: dict[float, float] = {}

    def score(angle: float) -> float:
        if angle not in scores:
            check_cancel(cancel)
            rows = np.asarray(ink.rotate(angle, fillcolor=0), dtype=np.float32).sum(axis=1)
            scores[angle] = float(np.var(rows))
        return scores[angle]

    # Primeiro de 1° em 1°; depois de 0,25° em volta dos dois melhores.
    coarse = [-limit + index for index in range(int(2 * limit) + 1)]
    best = sorted(coarse, key=score, reverse=True)[:2]
    fine = [angle + step * offset for angle in best for offset in range(-3, 4)]
    best_angle = max(sorted({*coarse, *(angle for angle in fine if -limit <= angle <= limit)}), key=score)
    if abs(best_angle) < 0.3:
        return image
    fill = "white" if image.mode in ("RGB", "L") else None
    return image.rotate(best_angle, expand=True, fillcolor=fill, resample=Image.BICUBIC)


def _tessdata_with_configs(tessdata: Path, tesseract: Path | None) -> Path | None:
    if tesseract is None:
        return None
    installed = tesseract.parent / "tessdata"
    if not (installed / "configs" / "hocr").is_file():
        return None
    files = sorted(tessdata.glob("*.traineddata"))
    settings = [installed / name for name in ("configs", "tessconfigs") if (installed / name).is_dir()]
    sources = files + sorted(file for folder in settings for file in folder.rglob("*") if file.is_file())
    fingerprint = hashlib.sha256()
    for source in sources:
        stat = source.stat()
        fingerprint.update(f"{source.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "NoronhaMarkdown" / "tessdata"
    override = os.environ.get("NORONHA_TESSDATA_CACHE")
    if override:
        base = Path(override)
    target = base / fingerprint.hexdigest()[:24]
    if target.is_dir():
        return target
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as directory:
        staged = Path(directory) / "tessdata"
        staged.mkdir()
        for file in files:
            if override:
                shutil.copy2(file, staged / file.name)
                continue
            try:
                os.link(file, staged / file.name)
            except OSError:
                shutil.copy2(file, staged / file.name)
        for folder in settings:
            shutil.copytree(folder, staged / folder.name)
        try:
            staged.rename(target)
        except OSError:
            if not target.is_dir():
                raise
    return target


def _find_tesseract(config: AppConfig) -> Path | None:
    candidates: list[Path] = []
    if config.tesseract_cmd:
        candidates.append(_resolve_app_relative_path(config.tesseract_cmd))

    bundled = resource_path("resources", "tesseract", "tesseract")  # embutido no app do Mac
    if bundled.is_file():
        candidates.append(bundled)

    path_command = shutil.which("tesseract")
    if path_command:
        candidates.append(Path(path_command))

    candidates.extend(
        [
            Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
            Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
            Path(r"C:\Program Files\PDF24\tesseract\tesseract.exe"),
        ]
    )

    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _resolve_tessdata_dir(config: AppConfig) -> Path | None:
    candidates: list[Path] = []
    if config.tessdata_dir:
        candidates.append(_resolve_app_relative_path(config.tessdata_dir))
    if os.environ.get("TESSDATA_PREFIX"):  # tessdata_best instalada no sistema
        candidates.append(Path(os.environ["TESSDATA_PREFIX"]))
    candidates.extend((resource_path("resources", "tessdata"), app_dir() / "resources" / "tessdata"))

    languages = [language for language in config.ocr_language.split("+") if not language.startswith("~")]
    for candidate in candidates:
        if candidate.is_dir() and all((candidate / f"{language}.traineddata").is_file() for language in languages):
            return candidate
    return None


def _resolve_app_relative_path(value: str) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    return app_dir() / path
