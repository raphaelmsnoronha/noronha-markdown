"""Banco local de textos convertidos, com busca por trecho.

Escreve só em adicionados.db. O indice.db (se existir na mesma pasta) é apenas lido.
Uso na linha de comando: python banco.py "termos" [--pasta PASTA] [--n 8]
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

from processo import dividir, numero_processo

_NEW = "adicionados.db"


def adicionar(pasta: Path, origem: Path, saida: Path, markdown: str) -> int:
    """Indexa o documento (uma linha por peça, se for processo). Reconverter substitui."""
    pasta.mkdir(parents=True, exist_ok=True)
    pieces = dividir(markdown)
    rows = [(p.evento, f"{p.descricao} {p.data}".strip(), p.pag_ini, p.texto) for p in pieces] \
        or [(0, "", 1, markdown)]
    process = numero_processo(markdown)
    with closing(sqlite3.connect(pasta / _NEW, timeout=15)) as db, db:
        db.execute("create table if not exists docs (id integer primary key, origem text, saida text, nome text,"
                   " processo text, evento integer, descricao text, pagina integer, incluido text)")
        db.execute("create virtual table if not exists busca using fts5(nome, texto,"
                   " tokenize = 'unicode61 remove_diacritics 2')")
        old = [row[0] for row in db.execute("select id from docs where origem = ?", (str(origem),))]
        db.executemany("delete from busca where rowid = ?", [(i,) for i in old])
        db.executemany("delete from docs where id = ?", [(i,) for i in old])
        for event, description, page, text in rows:
            cursor = db.execute(
                "insert into docs (origem, saida, nome, processo, evento, descricao, pagina, incluido)"
                " values (?,?,?,?,?,?,?,?)",
                (str(origem), str(saida), origem.name, process, event, description, page, date.today().isoformat()))
            db.execute("insert into busca (rowid, nome, texto) values (?,?,?)",
                       (cursor.lastrowid, f"{origem.name} {process}", text))
    return len(rows)


def _query(terms: str) -> str:
    """Cada palavra (ou "frase entre aspas") vira um termo literal; todos precisam aparecer."""
    parts = re.findall(r'"([^"]+)"|(\S+)', terms)
    return " ".join('"' + (phrase or word).replace('"', "") + '"' for phrase, word in parts)


def buscar(pasta: Path, termos: str, limite: int = 8) -> list[dict]:
    query = _query(termos)
    if not query:
        return []
    results: list[dict] = []
    sources = (
        (_NEW, 1, "select d.nome, d.saida, d.processo, d.evento, d.descricao, d.pagina,"
                  " snippet(busca, 1, '»', '«', ' … ', 28) from busca join docs d on d.id = busca.rowid"
                  " where busca match ? order by rank limit ?"),
        ("indice.db", 2, "select d.a, d.c, '', 0, '', 0, snippet(busca, 2, '»', '«', ' … ', 28)"
                         " from busca join docs d on d.id = busca.rowid where busca match ? order by rank limit ?"),
    )
    keys = ("nome", "arquivo", "processo", "evento", "descricao", "pagina", "trecho")
    for name, _, sql in sources:
        path = pasta / name
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
            for row in db.execute(sql, (query, limite)):
                item = dict(zip(keys, row))
                item["trecho"] = " ".join(item["trecho"].split())
                item["base"] = "novo" if name == _NEW else "antigo"
                results.append(item)
    return results


def pasta_configurada() -> str:
    """Lê a pasta do banco no config.json do programa instalado."""
    here = Path(__file__).resolve().parent
    mac = Path.home() / "Library" / "Application Support" / "NoronhaMarkdown" / "config.json"
    for config in (here / "dist" / "config.json", here / "config.json", mac):
        try:
            folder = json.loads(config.read_text(encoding="utf-8")).get("banco_pasta", "")
        except (OSError, ValueError):
            continue
        if folder:
            return folder
    return ""


def main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Busca trechos no banco de documentos.")
    parser.add_argument("termos", nargs="+")
    parser.add_argument("--pasta", default=pasta_configurada())
    parser.add_argument("--n", type=int, default=8, help="resultados por base")
    args = parser.parse_args(argv)
    if not args.pasta:
        print("Pasta do banco não configurada (banco_pasta no config.json).")
        return 2
    found = buscar(Path(args.pasta), " ".join(args.termos), args.n)
    for item in found:
        where = f" | {'id' if item['evento'] > 99999 else 'evento'} {item['evento']} {item['descricao']} | p. {item['pagina']}" if item["evento"] else ""
        print(f"- [{item['base']}] {item['nome']}{where}\n  {item['arquivo']}\n  {item['trecho']}")
    print(f"{len(found)} resultado(s).")
    return 0 if found else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))
