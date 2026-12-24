"""Limpeza do Markdown para uso em IA: funções puras (texto entra, texto sai)."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime

CNJ_PATTERN = re.compile(r"(?<![0-9])[0-9]{7}-[0-9]{2}\.[0-9]{4}\.[0-9]\.[0-9]{2}\.[0-9]{4}(?![0-9])")

_PAGINATION = re.compile(r"p(?:[áa]g(?:ina)?\.?|\.)\s*[0-9]+(?:\s*(?:de|/)\s*[0-9]+)?", re.IGNORECASE)
_PJE_ID = re.compile(r"num\.\s*[0-9]+", re.IGNORECASE)
_PJE_PAGINATION = re.compile(
    r"\s*[-–—]\s*p[áa]g\.\s*[0-9]+(?=[*_]*\s*$|\s+assinado eletronicamente por\b)",
    re.IGNORECASE,
)
_FURNITURE = re.compile(
    r"^(?:tribunal (?:de justiça|regional|superior)|supremo tribunal federal|poder judiciário|"
    r"justiça (?:federal|do trabalho|eleitoral)|processo judicial eletrônico|"
    r"assinado eletronicamente por[\s:]|documento assinado digitalmente[\s.]|"
    r"num\.\s*[0-9]+(?:\s+assinado eletronicamente por[\s:]|\s*$)|"
    r"https?://pje[.\w-]*/\S+$)",
    re.IGNORECASE,
)

_EDGE_LINES = 3  # quantas linhas do topo e do fim de cada página são examinadas
_MIN_PAGES = 3  # em três páginas, exigimos repetição em todas
_MIN_SHARE = 0.6  # a linha precisa aparecer em 60% das páginas


def estimate_tokens(text: str) -> int:
    """Estimativa grosseira para português (cerca de 3,5 caracteres por token)."""
    return round(len(text) / 3.5)


def format_tokens(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"≈ {tokens / 1_000_000:.1f} mi".replace(".", ",")
    if tokens >= 10_000:
        return f"≈ {round(tokens / 1000)} mil"
    if tokens >= 1000:
        return f"≈ {tokens / 1000:.1f} mil".replace(".", ",")
    return f"≈ {tokens}"


def page_heading(number: int, compact: bool) -> str:
    return f"[p. {number}]" if compact else f"## Página {number}"


def detect_cnj(text: str) -> str:
    """Número de processo (padrão CNJ) mais citado no começo do texto."""
    found = CNJ_PATTERN.findall(text[:20000])
    return Counter(found).most_common(1)[0][0] if found else ""


# ---------------------------------------------------------------- cabeçalho/rodapé

def _plain(line: str) -> str:
    return re.sub(r"^(?:#{1,6}|>)\s+", "", line.strip()).strip("*_ ").strip()


def _edge_indexes(lines: list[str]) -> list[tuple[str, int]]:
    """Linhas do topo e do fim da página; em página curta a borda encolhe (ou some)."""
    filled = [index for index, line in enumerate(lines) if line.strip()]
    size = min(_EDGE_LINES, len(filled) // 4) or (1 if len(filled) >= 3 else 0)
    if not size:
        return []
    return [("topo", index) for index in filled[:size]] + [("fim", index) for index in filled[-size:]]


def clean_page_furniture(pages: list[str]) -> tuple[list[str], list[str]]:
    """Tira cabeçalhos e rodapés repetidos (tribunal, paginação, carimbo de assinatura).

    Compara linhas reconhecíveis na mesma borda, incluindo seus dígitos.
    Mantém a primeira ocorrência e retira a numeração de página inequívoca.
    Devolve as páginas limpas e exemplos do que saiu.
    """
    split = [page.split("\n") for page in pages]
    filled_pages = sum(1 for page in pages if page.strip())

    counts: Counter[tuple[str, str]] = Counter()
    variants: dict[tuple[str, str], set[str]] = defaultdict(set)
    removed: dict[str, str] = {}
    edges: list[list[tuple[str, int, str]]] = []
    for lines in split:
        page_edges = []
        for side, index in _edge_indexes(lines):
            plain = _plain(lines[index])
            if _PAGINATION.fullmatch(plain):
                page_edges.append((side, index, ""))
                continue
            suffix = _PJE_PAGINATION.search(lines[index])
            if suffix and _PJE_ID.fullmatch(_plain(lines[index][:suffix.start()])):
                removed.setdefault("paginação PJe", suffix[0].lstrip(" -–—"))
                lines[index] = lines[index][:suffix.start()] + lines[index][suffix.end():]
                plain = _plain(lines[index])
            if _PJE_ID.fullmatch(plain) or _FURNITURE.match(plain):
                key = re.sub(r"\s+", " ", plain).casefold()
                variants[side, re.sub(r"[0-9]+", "#", key)].add(key)
                page_edges.append((side, index, key))
        edges.append(page_edges)
        counts.update({(side, key) for side, _, key in page_edges if key})

    repeated: set[tuple[str, str]] = set()
    if filled_pages >= _MIN_PAGES:
        threshold = filled_pages if filled_pages < 4 else max(3, filled_pages * _MIN_SHARE)
        repeated = {
            (side, key) for (side, key), count in counts.items()
            if count >= threshold and len(variants[side, re.sub(r"[0-9]+", "#", key)]) == 1
        }

    seen: set[tuple[str, str]] = set()
    cleaned: list[str] = []
    for lines, page_edges in zip(split, edges):
        drop: set[int] = set()
        for side, index, key in page_edges:
            occurrence = (side, key)
            if not key or occurrence in seen:
                drop.add(index)
                removed.setdefault(key, _plain(lines[index]))
            elif occurrence in repeated:
                seen.add(occurrence)
        kept = [line for index, line in enumerate(lines) if index not in drop]
        cleaned.append(re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip())
    return cleaned, list(removed.values())


# ---------------------------------------------------------------- mascarar dados

_DATA_PATTERN = re.compile(
    r"(?P<EMAIL>[\w.%+-]+@[\w-]+(?:\.[\w-]+)+)"
    r"|(?P<CNPJ>(?<![^\W_])(?ai:[A-Z0-9]{2}\.[A-Z0-9]{3}\.[A-Z0-9]{3}/[A-Z0-9]{4}-[0-9]{2})(?![^\W_]))"
    r"|(?P<CPF>(?<![0-9])[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}(?![0-9]))"
    r"|(?P<TELEFONE>(?<![\d.])(?:\([0-9]{2}\)[ \t]*[0-9]{4,5}-?[0-9]{4}"
    r"|[0-9]{2}[ \t]+[0-9]{4,5}-[0-9]{4})(?!\d))"
)
_LABEL = re.compile(
    r"\b(CPF|CNPJ|protocolo|referência|identificador|registro|processo)\b"
    r"(?:[ \t:.*_\-–—#]|n\.?[º°])*$", re.IGNORECASE,
)


def _valid_document(value: str, kind: str) -> bool:
    digits = [ord(char) - 48 for char in re.sub(r"[./-]", "", value.upper())]
    if len(set(digits)) == 1:
        return False
    body, check = digits[:-2], digits[-2:]
    for expected in check:
        if kind == "CPF":
            weights = range(2, len(body) + 2)
        else:
            weights = (2 + index % 8 for index in range(len(body)))
        remainder = sum(digit * weight for digit, weight in zip(reversed(body), weights)) % 11
        actual = 0 if remainder < 2 else 11 - remainder
        if actual != expected:
            return False
        body.append(actual)
    return True


def mask_data(text: str, names: dict[str, str] | None = None) -> tuple[str, int]:
    """Mascara CPF, CNPJ, e-mail e telefone formatados, e troca os nomes informados.

    Não encontra nomes sozinho, nem RG, endereço ou documento sem pontuação: o
    resultado precisa de conferência antes de sair do escritório.
    """
    originals = sorted((unicodedata.normalize("NFC", name.strip()), alias) for name, alias in (names or {}).items() if name.strip())
    originals.sort(key=lambda item: -len(item[0]))
    aliases = {f"NOME{i}": alias for i, (_, alias) in enumerate(originals)}
    pattern = _DATA_PATTERN
    if aliases:
        alternatives = [
            rf"(?P<NOME{i}>(?<!\w)(?i:{re.escape(name)})(?!\w))"
            for i, (name, _) in enumerate(originals)
        ]
        pattern = re.compile("|".join([pattern.pattern, *alternatives]))

    def mask_segment(segment: str) -> str:
        def replace(match: re.Match[str]) -> str:
            nonlocal total
            value, kind = match.group(), match.lastgroup
            prefix = segment[max(segment.rfind("\n", 0, match.start()) + 1, match.start() - 64):match.start()]
            label_match = _LABEL.search(prefix)
            label = label_match[1].upper() if label_match else ""
            if kind in ("CPF", "CNPJ") and label != kind and not _valid_document(value, kind):
                return value
            if kind == "TELEFONE" and label:
                return value
            total += 1
            if kind in aliases:
                return aliases[kind]
            return "[E-MAIL]" if kind == "EMAIL" else f"[{kind}]"

        return pattern.sub(replace, segment)

    total = 0
    if aliases:  # acentos decompostos (nomes de arquivo do Mac, alguns PDFs) não casariam
        text = unicodedata.normalize("NFC", text)
    parts = re.split(f"({CNJ_PATTERN.pattern})", text)
    return "".join(part if index % 2 else mask_segment(part) for index, part in enumerate(parts)), total


# ---------------------------------------------------------------- cabeçalho YAML

def _yaml_text(value: str) -> str:
    value = " ".join(value.splitlines())  # nome de arquivo no Mac pode ter quebra de linha
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def front_matter(fields: dict[str, object]) -> str:
    lines = ["---"]
    for key, value in fields.items():
        if value is None or value == "" or value == 0 and not isinstance(value, bool):
            continue
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, int):
            rendered = str(value)
        else:
            rendered = _yaml_text(str(value))
        lines.append(f"{key}: {rendered}")
    lines.append("---")
    return "\n".join(lines)


def document_front_matter(
    name: str, method: str, used_ocr: bool, pages: int, text: str, masked: bool,
    warnings: tuple[str, ...] = (),
) -> str:
    return front_matter(
        {
            "origem": name,
            "convertido_em": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "metodo": method,
            "ocr": used_ocr,
            "paginas": pages,
            "processo": detect_cnj(text),
            "tokens_aprox": estimate_tokens(text),
            "dados_mascarados": True if masked else None,
            "avisos": "; ".join(warnings),
        }
    )
