"""Divide um Markdown grande demais em índice + partes, sem perder conteúdo."""
from __future__ import annotations

import os
import re
from pathlib import Path

from atomic_files import staged_text
from logger import setup_logger
from postprocess import estimate_tokens, format_tokens

# Onde cortar, do melhor para o pior lugar.
_CUTS = (
    r"^(?=# Documento \d+|## Arquivo \d+)",
    r"^(?=\[p\. \d+\]|## Página \d+)",
    r"^(?=#{1,6} )",
    r"(?<=\n\n)(?=[^\n])",
    r"(?<=\n)",
)
_DOCUMENT = re.compile(r"^(?:# Documento|## Arquivo) \d+ — (.+)$", re.M)
_PAGE = re.compile(r"^(?:\[p\. (\d+)\]|## Página (\d+))", re.M)


def cortar(text: str, max_chars: int) -> list[str]:
    """Pedaços de até `max_chars`; juntos, são exatamente o texto recebido."""
    if len(text) <= max_chars:
        return [text]
    for pattern in _CUTS:
        pieces = [piece for piece in re.split(pattern, text, flags=re.M) if piece]
        if len(pieces) > 1:
            break
    else:  # uma linha enorme: corta onde der
        return [text[start:start + max_chars] for start in range(0, len(text), max_chars)]
    parts: list[str] = []
    for piece in pieces:
        for chunk in cortar(piece, max_chars):
            if parts and len(parts[-1]) + len(chunk) <= max_chars:
                parts[-1] += chunk
            else:
                parts.append(chunk)
    return parts


def _describe(part: str) -> str:
    found = _DOCUMENT.findall(part)
    pages = [int(a or b) for a, b in _PAGE.findall(part)]
    notes = []
    if found:
        notes.append("; ".join(found[:5]) + (f" e mais {len(found) - 5}" if len(found) > 5 else ""))
    if pages:
        notes.append(f"p. {pages[0]} a {pages[-1]}")
    if not notes:
        line = next((line.strip("#>* -") for line in part.splitlines() if line.strip("#>* -")), "")
        notes.append(line[:80])
    return " · ".join(notes).replace("|", "/")


def _new_folder(output: Path) -> Path:
    """Sempre uma pasta nova: nunca mistura com partes de uma conversão anterior."""
    number = 1
    while True:
        suffix = "" if number == 1 else f" ({number})"
        folder = output.with_name(f"{output.stem} - partes{suffix}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            number += 1


def dividir_saida(output: Path, content: str, limite_tokens: int, nome: str | None = None) -> int:
    """Se `content` passar do limite, grava as partes e troca `output` pelo índice.

    `nome` troca o nome do arquivo no índice e nas partes (dados mascarados).
    Devolve o número de partes (0 = não dividiu). Se algo falhar, o .md inteiro continua lá.
    """
    content = content.strip() + "\n"
    if limite_tokens <= 0 or estimate_tokens(content) <= limite_tokens:
        return 0
    try:
        parts = cortar(content, max(1, int(limite_tokens * 3.5)))
        stem = output.stem
        if nome is not None:  # apelido do usuário: não pode virar caminho, nem voltar ao nome real
            stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", nome).strip(" .")[:100] or "documento"
        folder = _new_folder(output.with_name(f"{stem}{output.suffix}"))
        rows = []
        for number, part in enumerate(parts, 1):
            name = f"parte {number:03d}.md"
            header = f"<!-- Parte {number} de {len(parts)} de {stem}{output.suffix} -->\n\n"
            (folder / name).write_text(header + part, encoding="utf-8")
            rows.append(f"| [{name}](<{folder.name}/{name}>) | {format_tokens(estimate_tokens(part))} "
                        f"| {_describe(part)} |")
        front = re.match(r"---\n.*?\n---\n", content, re.S)
        index = "\n".join([
            *([front[0]] if front else []),
            f"# {stem} — índice", "",
            f"Documento grande ({format_tokens(estimate_tokens(content))} tokens), dividido em "
            f"{len(parts)} partes na pasta \"{folder.name}\". Leia só as partes necessárias.", "",
            "| Arquivo | Tokens | Conteúdo |", "|---|---|---|", *rows,
        ]) + "\n"
        with staged_text(output, index) as temporary:
            os.replace(temporary, output)
    except OSError:
        setup_logger().warning("Não foi possível dividir o Markdown; ele ficou inteiro.", exc_info=True)
        return 0
    return len(parts)
