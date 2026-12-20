"""Conferência dos números lidos por OCR.

Nenhum número é alterado: o que não fecha o dígito verificador, ou foi lido com
pouca confiança pelo Tesseract, ganha "[conferir]" ao lado.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

MARK = "[conferir]"
_MIN_DIGITS = 4  # números menores (nº de casa, dia, artigo) não são marcados por confiança

_CPF = re.compile(r"(?<![\w./-])\d{3}[.,] ?\d{3}[.,] ?\d{3} ?- ?\d{2}(?![\w])")
_CNPJ = re.compile(
    r"(?<![\w./-])[0-9A-Z]{2}[.,] ?[0-9A-Z]{3}[.,] ?[0-9A-Z]{3} ?/ ?[0-9A-Z]{4} ?- ?\d{2}(?!\w)"
)
# Depois do rótulo, qualquer número é candidato, mesmo com a pontuação estragada.
_CPF_LABEL = re.compile(
    r"\b(?:CPF(?:/MF)?|CNPJ(?:/MF)?)\b[^\d\n]{0,20}?"
    r"(\d+(?:(?:[.,/-] ?| (?=\d{2,4}[.,/-]))\d+)*)", re.I,
)
_RENAVAM_LABEL = re.compile(r"\bRENAVAM\b[^\d\n]{0,15}?(\d{8,13})(?!\w)", re.I)
_ELEVEN = re.compile(r"(?<![\w./-])\d{11}(?![\w./-])")
_CHASSI = re.compile(r"(?<!\w)9[A-Z0-9]{13,19}(?!\w)")  # chassi nacional começa com 9


def _digito(values: Iterable[int], weights: Iterable[int]) -> int:
    rest = sum(value * weight for value, weight in zip(values, weights)) % 11
    return 0 if rest < 2 else 11 - rest


def cpf_valido(number: str) -> bool:
    digits = [int(char) for char in number if char.isdigit()]
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    return (digits[9] == _digito(digits[:9], range(10, 1, -1))
            and digits[10] == _digito(digits[:10], range(11, 1, -1)))


def cnpj_valido(number: str) -> bool:
    """Vale também para o CNPJ alfanumérico (letra = código ASCII menos 48)."""
    chars = re.sub(r"[^0-9A-Z]", "", number.upper())
    if len(chars) != 14 or not chars[12:].isdigit() or len(set(chars)) == 1:
        return False
    values = [ord(char) - 48 for char in chars]
    weights = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    return values[12] == _digito(values[:12], weights[1:]) and values[13] == _digito(values[:13], weights)


def renavam_valido(number: str) -> bool:
    digits = [int(char) for char in number if char.isdigit()]
    if not 9 <= len(digits) <= 11:
        return False
    digits = [0] * (11 - len(digits)) + digits
    return digits[10] == _digito(digits[:10], (3, 2, 9, 8, 7, 6, 5, 4, 3, 2))


def _invalid_spans(text: str) -> list[tuple[int, int]]:
    """Trechos (início, fim) de documentos cujo formato ou dígito verificador não fecha."""
    spans = [match.span() for match in _CPF.finditer(text) if not cpf_valido(match[0])]
    spans += [match.span() for match in _CNPJ.finditer(text) if not cnpj_valido(match[0])]
    for match in _CPF_LABEL.finditer(text):
        if sum(char.isdigit() for char in match[1]) >= 9 and not (cpf_valido(match[1]) or cnpj_valido(match[1])):
            spans.append(match.span(1))
    spans += [match.span(1) for match in _RENAVAM_LABEL.finditer(text) if not renavam_valido(match[1])]
    upper = text.upper()
    vehicle = "RENAVAM" in upper or "CHASSI" in upper  # o OCR costuma perder um dos rótulos
    if vehicle:
        # No CRLV o rótulo e o valor saem em linhas separadas.
        spans += [match.span() for match in _ELEVEN.finditer(text)
                  if not (renavam_valido(match[0]) or cpf_valido(match[0]))]
    if vehicle:
        # Chassi tem 17 caracteres e não usa I, O nem Q.
        spans += [match.span() for match in _CHASSI.finditer(text)
                  if any(char.isdigit() for char in match[0]) and (len(match[0]) != 17 or set("IOQ") & set(match[0]))]
    return spans


def _doubtful_spans(text: str, words: Iterable[tuple[str, float]], min_conf: float) -> list[tuple[int, int]]:
    """Posição, no texto, dos números que o Tesseract leu com pouca confiança."""
    spans = []
    cursor = 0
    for word, conf in words:
        start = text.find(word, cursor)
        if start < 0:
            continue
        cursor = start + len(word)
        digits = sum(char.isdigit() for char in word)
        # Chassi, motor e afins: código longo que mistura letras maiúsculas e algarismos.
        code = digits and len(word) >= 8 and word.isupper() and any(char.isalpha() for char in word)
        if conf < min_conf and (digits >= _MIN_DIGITS or code):
            end = start + max(index for index, char in enumerate(word) if char.isalnum()) + 1
            spans.append((start, end))
    return spans


def marcar_numeros(text: str, words: Iterable[tuple[str, float]] = (), min_conf: float = 0.0) -> str:
    """Acrescenta "[conferir]" depois de cada número suspeito, sem alterar o texto lido.

    ``words`` são as palavras do TSV do Tesseract, na ordem, com a confiança de cada uma.
    """
    spans = sorted(_invalid_spans(text) + _doubtful_spans(text, words, min_conf))
    ends: list[int] = []
    covered = -1
    for start, end in spans:
        if start < covered and ends:
            ends[-1] = max(ends[-1], end)  # trechos sobrepostos: uma marca só
        else:
            ends.append(end)
        covered = max(covered, end)
    for end in reversed(ends):
        if not text[end:].lstrip(" .,;:)").startswith(MARK):
            text = f"{text[:end]} {MARK}{text[end:]}"
    return text


def aviso_conferencia(marks: dict[int, int]) -> str:
    """Aviso do resultado; ``marks`` = página -> quantidade (página 0: documento sem páginas)."""
    total = sum(marks.values())
    pages = [str(page) for page, count in sorted(marks.items()) if page and count]
    if len(pages) > 12:
        where = f" em {len(pages)} páginas"
    else:
        where = f" na(s) página(s) {', '.join(pages)}" if pages else ""
    return f"OCR: {total} número(s) marcado(s) com {MARK}{where}; confira no original"
