"""Degravação de áudio e vídeo: comando configurável (padrão: ferr) ou faster_whisper."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from config import AppConfig
from converters.common import ConversionResult, ProgressFn, achar_programa, check_cancel, report
from converters.processes import run_process
from file_detector import MEDIA_EXTENSIONS

AVISO = "degravação automática, a conferir com o áudio"
_NOTE = "> Degravação automática: pode ter erros. Confira com o áudio antes de citar."
_TIMEOUT = 6 * 60 * 60
_MISSING = (
    "Não há como degravar neste computador. Instale o ferr (no PATH) ou o faster-whisper "
    "(pip install faster-whisper), ou informe \"degravar_cmd\" no config.json."
)


def _command(config: AppConfig) -> list[str] | None:
    configured = config.degravar_cmd.strip()
    if not configured:
        ferr = achar_programa("ferr")
        return [ferr, "degravar"] if ferr else None
    windows = os.name == "nt"
    parts = shlex.split(configured, posix=not windows)
    if windows:  # fora do modo posix as aspas ficam no texto
        parts = [part[1:-1] if len(part) > 1 and part[0] == part[-1] == '"' else part for part in parts]
    program = achar_programa(parts[0])
    if not program:
        raise RuntimeError("O programa informado em \"degravar_cmd\" no config.json não foi encontrado.")
    return [program, *parts[1:]]


def _read(path: Path) -> str:
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _run_command(source: Path, command: list[str], cancel: threading.Event | None) -> str:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        # No Windows, um .cmd passa pelo cmd.exe, que interpretaria &, % ou ^ do nome do
        # arquivo. Por isso o programa só recebe nomes fixos, relativos à pasta temporária.
        suffix = source.suffix.lower()
        name = "audio" + (suffix if suffix in MEDIA_EXTENSIONS else ".bin")
        try:
            os.link(source, work / name)  # evita copiar um vídeo grande
        except OSError:
            shutil.copyfile(source, work / name)
        (work / "saida").mkdir()
        if any("{arquivo}" in part for part in command):
            command = [part.replace("{arquivo}", name).replace("{pasta}", "saida") for part in command]
        else:
            command = [*command, name, "-o", "saida"]
        log = work / "comando.log"
        try:
            with log.open("wb") as file:
                code = run_process(command, timeout=_TIMEOUT, cancel=cancel, stdout=file, stderr=file,
                                   cwd=str(work))
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("A degravação excedeu o tempo limite.") from exc
        except OSError as exc:
            raise RuntimeError("Não foi possível executar o programa de degravação.") from exc
        found = sorted((work / "saida").glob("*.txt")) or sorted(work.glob("*.txt"))
        if code != 0 or not found:
            lines = _read(log).strip().splitlines()
            detail = lines[-1][:200] if lines else ""
            raise RuntimeError(f"A degravação falhou (código {code}). {detail}".strip())
        return _read(found[0])


def _timestamp(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _run_whisper(source: Path, progress: ProgressFn | None, cancel: threading.Event | None) -> str:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise RuntimeError(_MISSING) from None
    report(progress, "Degravando (na primeira vez o modelo é baixado)…")
    model = WhisperModel("medium", device="auto", compute_type="int8")
    segments, _ = model.transcribe(str(source), language="pt", vad_filter=True)
    lines = []
    for segment in segments:
        check_cancel(cancel)
        lines.append(f"[{_timestamp(segment.start)}] {segment.text.strip()}")
        report(progress, f"Degravando: {_timestamp(segment.end)}")
    return "\n".join(lines)


def convert_media(
    source: Path, config: AppConfig, *, progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
) -> ConversionResult:
    command = _command(config)
    if command:
        report(progress, "Degravando o áudio…")
        text, method = _run_command(source, command, cancel), "degravacao"
    else:
        text, method = _run_whisper(source, progress, cancel), "degravacao+faster_whisper"
    if not text.strip():
        raise RuntimeError("A degravação não encontrou nenhuma fala no arquivo.")
    return ConversionResult(
        markdown=f"# {source.stem}\n\n{_NOTE}\n\n{text.strip()}", method=method, warnings=(AVISO,),
    )
