from __future__ import annotations

import csv
import io
import logging
import subprocess
import tempfile
from datetime import datetime, time
from itertools import zip_longest
from pathlib import Path
from threading import Event
from typing import Any

from converters.common import ConversionResult, check_cancel
from converters.processes import run_process


logger = logging.getLogger("markdown_converter")
OPENPYXL_SUFFIXES = {".xlsx", ".xlsm", ".xltx", ".xltm"}
XLRD_SUFFIXES = {".xls"}
CSV_SUFFIXES = {".csv", ".tsv"}


def convert_excel(path: Path, *, cancel: Event | None = None) -> ConversionResult:
    suffix = path.suffix.lower()
    warnings = ()
    if suffix in OPENPYXL_SUFFIXES:
        markdown, warnings = _convert_openpyxl_workbook(path, cancel)
        method = "excel-openpyxl"
    elif suffix in XLRD_SUFFIXES:
        markdown = _convert_xls_workbook(path)
        method = "excel-xlrd"
    elif suffix in CSV_SUFFIXES:
        markdown = _convert_delimited_file(path)
        method = "excel-csv"
    else:
        raise ValueError(f"Formato de planilha não suportado: {path.suffix}")

    if not markdown.strip():
        raise RuntimeError("Planilha sem conteúdo legível para Markdown.")
    return ConversionResult(markdown=markdown, method=method, warnings=warnings)


def _convert_openpyxl_workbook(path: Path, cancel: Event | None = None) -> tuple[str, tuple[str, ...]]:
    from openpyxl import load_workbook

    missing: dict[str, dict[tuple[int, int], str]] = {}
    sheets: dict[str, list[list[str]]] = {}
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        formulas = load_workbook(path, read_only=True, data_only=False)
        try:
            for worksheet in workbook.worksheets:
                rows = []
                for row_index, (values, definitions) in enumerate(zip_longest(
                    worksheet.values, formulas[worksheet.title].iter_rows(), fillvalue=(),
                )):
                    check_cancel(cancel)
                    row = []
                    for column, (value, cell) in enumerate(zip_longest(values, definitions)):
                        if value is None and getattr(cell, "data_type", None) == "f":
                            formula = cell.value if isinstance(cell.value, str) else getattr(cell.value, "text", None)
                            value = formula or "[Fórmula sem valor calculado]"
                            missing.setdefault(worksheet.title, {})[row_index, column] = value
                        row.append(_cell_to_text(value))
                    rows.append(row)
                sheets[worksheet.title] = rows
        finally:
            formulas.close()
    finally:
        workbook.close()

    unresolved = _fill_formula_caches(path, sheets, missing, cancel) if missing else 0
    parts = [f"## {title}\n\n{_table_to_markdown(rows)}"
             for title, sheet in sheets.items() if (rows := _trim_table(sheet))]
    warnings = (f"{unresolved} fórmula(s) sem valor calculado",) if unresolved else ()
    return ("\n\n".join([f"# {path.stem}", *parts]) if parts else ""), warnings


def _fill_formula_caches(
    path: Path, sheets: dict[str, list[list[str]]], missing: dict[str, dict[tuple[int, int], str]],
    cancel: Event | None,
) -> int:
    from openpyxl import load_workbook

    from converters.office_converter import _soffice

    remaining = sum(len(cells) for cells in missing.values())
    check_cancel(cancel)
    try:
        soffice = _soffice()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            out = Path(directory).resolve()
            profile = (out / "perfil").as_uri()
            command = [soffice, f"-env:UserInstallation={profile}", "--headless", "--convert-to",
                       "xlsx:Calc MS Excel 2007 XML", "--outdir", str(out), str(path.resolve())]
            code = run_process(command, timeout=120, cancel=cancel)
            recalculated = out / f"{path.stem}.xlsx"
            if code or not recalculated.is_file():
                logger.warning("LibreOffice não recalculou %s (código %s).", path.name, code)
                return remaining
            workbook = load_workbook(recalculated, read_only=True, data_only=True)
            try:
                for title, cells in missing.items():
                    if title not in workbook:
                        continue
                    for row_index, values in enumerate(workbook[title].values):
                        check_cancel(cancel)
                        for column, value in enumerate(values):
                            if (row_index, column) in cells and value is not None:
                                sheets[title][row_index][column] = _cell_to_text(value)
                                remaining -= 1
            finally:
                workbook.close()
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        logger.warning("Não foi possível recalcular %s.", path.name, exc_info=True)
    return remaining


def _convert_xls_workbook(path: Path) -> str:
    import xlrd

    workbook = xlrd.open_workbook(path)
    parts = []
    try:
        for sheet in workbook.sheets():
            rows = []
            for row_index in range(sheet.nrows):
                row = []
                for cell in sheet.row(row_index):
                    value = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            value = xlrd.xldate_as_datetime(value, workbook.datemode)
                        except (xlrd.xldate.XLDateError, OverflowError, ValueError):
                            pass  # fica o número gravado
                    elif cell.ctype == xlrd.XL_CELL_ERROR:
                        value = xlrd.error_text_from_code.get(value, "#ERRO")
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        value = bool(value)
                    row.append(_cell_to_text(value))
                rows.append(row)
            if rows := _trim_table(rows):
                parts.append(f"## {sheet.name}\n\n{_table_to_markdown(rows)}")
    finally:
        workbook.release_resources()
    return "\n\n".join([f"# {path.stem}", *parts]) if parts else ""


def _convert_delimited_file(path: Path) -> str:
    text = _decode_text(path.read_bytes())
    delimiter = "\t" if path.suffix.lower() == ".tsv" else sniff_csv_delimiter(text)
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    rows = _trim_table(rows)
    return f"# {path.stem}\n\n{_table_to_markdown(rows)}" if rows else ""


def sniff_csv_delimiter(text: str) -> str:
    sample = text[:8192]
    try:
        return csv.Sniffer().sniff(sample, delimiters=";,\t|").delimiter
    except csv.Error:
        # Cada leitor conta apenas separadores fora de campos entre aspas.
        sizes = {
            delimiter: len(next(csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter), []))
            for delimiter in (",", ";", "\t", "|")
        }
        return max(sizes, key=sizes.__getitem__)


def _decode_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):  # "Texto Unicode" do Excel
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _trim_table(rows: list[list[str]]) -> list[list[str]]:
    rows = [[cell.strip() for cell in row] for row in rows]
    while rows and not any(rows[-1]):
        rows.pop()
    if not rows:
        return []

    max_cols = max((len(row) for row in rows), default=0)
    normalized = [row + [""] * (max_cols - len(row)) for row in rows]

    while normalized and normalized[0] and not any(row[-1] for row in normalized):
        for row in normalized:
            row.pop()
    return normalized


def _table_to_markdown(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    header = rows[0]
    body = rows[1:]
    separator = ["---"] * len(header)
    lines = [_markdown_row(header), _markdown_row(separator)]
    lines.extend(_markdown_row(row) for row in body)
    return "\n".join(lines)


def _markdown_row(row: list[str]) -> str:
    return "| " + " | ".join(_escape_markdown_cell(cell) for cell in row) + " |"


def _escape_markdown_cell(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")


def _cell_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime) and value.time() == time():
        return value.date().isoformat()
    return str(value)
