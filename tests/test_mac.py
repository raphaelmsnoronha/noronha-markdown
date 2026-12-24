"""Defeitos achados no primeiro uso a sério no macOS."""
import tempfile
import unicodedata
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import pymupdf

from config import AppConfig
from conversion import convert_text
from logger import _sanitize_text
from markdown_writer import write_unique_markdown
from partes import dividir_saida
from postprocess import mask_data
from processo import dividir

CONFIG = AppConfig()


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()


class Gravacao(Base):
    def test_nunca_sobrescreve_o_original_com_outra_caixa(self):
        original = self.tmp / "Peticao.MD"
        original.write_text("ORIGINAL")
        write_unique_markdown(original, "novo", replace(CONFIG, overwrite=True))
        self.assertEqual(original.read_text(), "ORIGINAL")

    def test_lote_nao_apaga_nome_que_so_muda_na_caixa(self):
        config, taken = replace(CONFIG, overwrite=True), set()
        um = write_unique_markdown(self.tmp / "Autos.pdf", "um", config, taken)
        dois = write_unique_markdown(self.tmp / "autos.docx", "dois", config, taken)
        self.assertEqual((um.read_text(), dois.read_text()), ("um\n", "dois\n"))

    def test_disco_sem_hard_link(self):
        with mock.patch("os.link", side_effect=OSError(45, "Operation not supported")):
            um = write_unique_markdown(self.tmp / "a.txt", "um", CONFIG)
            dois = write_unique_markdown(self.tmp / "a.txt", "dois", CONFIG)
        self.assertEqual((um.read_text(), dois.read_text()), ("um\n", "dois\n"))
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["a (1).md", "a.md"])


class Acentos(Base):
    def test_mascara_nome_decomposto(self):
        texto = unicodedata.normalize("NFD", "Autor: João da Silva")
        self.assertEqual(mask_data(texto, {"João da Silva": "AUTOR"}), ("Autor: AUTOR", 1))

    def test_divide_eproc_com_acento_decomposto(self):
        pagina = "[p. {n}]\nPÁGINA DE SEPARAÇÃO (Gerada automaticamente)\nSequência Evento: {n}\n\n"
        texto = unicodedata.normalize("NFD", pagina.format(n=1) + pagina.format(n=2))
        self.assertEqual([peca.evento for peca in dividir(texto)], [1, 2])


class Sigilo(Base):
    def test_partes_usam_o_nome_mascarado(self):
        saida = self.tmp / "Fulano.md"
        saida.write_text("x")
        dividir_saida(saida, "linha\n\n" * 200, 50, "AUTOR")
        self.assertNotIn("Fulano", saida.read_text())
        self.assertTrue((self.tmp / "AUTOR - partes" / "parte 001.md").is_file())

    def test_log_nao_guarda_pasta_com_espaco(self):
        limpo = _sanitize_text("erro em /Users/x/Meus Documentos/Cliente Sigiloso/Autos.pdf")
        self.assertNotIn("Sigiloso", limpo)


class Entradas(Base):
    def converter(self, nome, dados):
        arquivo = self.tmp / nome
        arquivo.write_bytes(dados)
        return convert_text(arquivo, config=replace(CONFIG, front_matter=False, split_events=False)).body

    def test_utf16_em_csv_e_html(self):
        self.assertIn("João", self.converter("a.csv", "nome;valor\nJoão;10\n".encode("utf-16")))
        self.assertIn("Citação", self.converter("a.html", "<body><p>Citação</p></body>".encode("utf-16")))

    def test_texto_latin1_e_texto_vazio(self):
        self.assertIn("ok", self.converter("a.txt", b"caf\xe9 \x81 ok"))
        with self.assertRaises(ValueError):
            self.converter("b.txt", b"\xef\xbb\xbf  \n")

    def test_office_com_senha(self):
        dados = b"\xd0\xcf\x11\xe0" + b"\0" * 600 + "EncryptedPackage".encode("utf-16-le")
        with self.assertRaisesRegex(ValueError, "senha"):
            self.converter("a.docx", dados)

    def test_imagem_sem_texto_em_pagina_digital_gera_aviso(self):
        documento = pymupdf.open()
        pagina = documento.new_page()
        pagina.insert_text((40, 60), "Despacho digitado pelo juizo determinando a juntada do comprovante.")
        imagem = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 400, 300), False)
        imagem.clear_with(128)
        pagina.insert_image((40, 300, 555, 700), pixmap=imagem)
        documento.save(self.tmp / "m.pdf")
        avisos = convert_text(self.tmp / "m.pdf", config=CONFIG).warnings
        self.assertTrue(any("Imagem não lida" in aviso for aviso in avisos), avisos)


if __name__ == "__main__":
    unittest.main()
