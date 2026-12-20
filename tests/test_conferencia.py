"""Marcação de números suspeitos no OCR e atalhos de desempenho (só dados fictícios)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fitz  # noqa: E402
from PIL import Image  # noqa: E402

from config import AppConfig  # noqa: E402
from converters import ocr, pdf_converter  # noqa: E402
from converters.conferencia import (  # noqa: E402
    aviso_conferencia, cnpj_valido, cpf_valido, marcar_numeros, renavam_valido,
)


class DigitosTest(unittest.TestCase):
    def test_validadores(self):
        self.assertTrue(cpf_valido("111.444.777-35"))
        self.assertFalse(cpf_valido("111.444.777-36"))
        self.assertFalse(cpf_valido("111.111.111-11"))
        self.assertTrue(cnpj_valido("11.222.333/0001-81"))
        self.assertTrue(cnpj_valido("12.ABC.345/01DE-35"))
        self.assertFalse(cnpj_valido("11.222.333/0001-80"))
        self.assertTrue(renavam_valido("12345678900"))
        self.assertFalse(renavam_valido("12345678901"))


class MarcaTest(unittest.TestCase):
    def test_validos_ficam_como_estao(self):
        text = "CPF: 111.444.777-35, CNPJ 11.222.333/0001-81, CPF/CNPJ: 11.222.333/0001-81"
        self.assertEqual(marcar_numeros(text), text)

    def test_invalido_marcado_sem_alterar_o_numero(self):
        self.assertEqual(marcar_numeros("portador do CPF 111.444.777-36, residente"),
                         "portador do CPF 111.444.777-36 [conferir], residente")
        self.assertEqual(marcar_numeros("CNPJ: 11.222.333/0001-80."), "CNPJ: 11.222.333/0001-80 [conferir].")

    def test_pontuacao_estragada_depois_do_rotulo(self):
        self.assertEqual(marcar_numeros("CPF: 111.444. 7775-35"), "CPF: 111.444. 7775-35 [conferir]")

    def test_crlv_sem_o_rotulo_do_renavam(self):
        text = "CHASSI:\n9ABIRKB8TCCC4885\n12345678901"
        self.assertEqual(marcar_numeros(text), "CHASSI:\n9ABIRKB8TCCC4885 [conferir]\n12345678901 [conferir]")

    def test_baixa_confianca_so_em_numeros_e_codigos(self):
        text = "RG 12.345.678 casa 12 placa ABC1D234"
        words = [("RG", 10.0), ("12.345.678", 40.0), ("casa", 10.0), ("12", 10.0),
                 ("placa", 10.0), ("ABC1D234", 30.0)]
        self.assertEqual(marcar_numeros(text, words, 75),
                         "RG 12.345.678 [conferir] casa 12 placa ABC1D234 [conferir]")

    def test_uma_marca_so_e_sem_repetir(self):
        marked = marcar_numeros("CPF 111.444.777-36", [("111.444.777-36", 5.0)], 75)
        self.assertEqual(marked, "CPF 111.444.777-36 [conferir]")
        self.assertEqual(marcar_numeros(marked), marked)

    def test_aviso(self):
        self.assertIn("3 número(s)", aviso_conferencia({1: 2, 2: 0, 5: 1}))
        self.assertIn("página(s) 1, 5", aviso_conferencia({1: 2, 2: 0, 5: 1}))
        self.assertNotIn("página", aviso_conferencia({0: 1}))


def _word(text, conf, left, top, width=100, height=30, block=1, line=1):
    return ocr._Word(block, 1, line, (left, top, width, height), conf, text)


class LeituraTest(unittest.TestCase):
    def test_tsv(self):
        table = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                 "4\t1\t1\t1\t1\t0\t0\t0\t9\t9\t-1\t\n5\t1\t1\t1\t1\t1\t2\t3\t40\t10\t91.5\tabc\n")
        self.assertEqual(ocr._parse_tsv(table), (ocr._Word(1, 1, 1, (2, 3, 40, 10), 91.5, "abc"),))

    def test_pagina_de_lado_ou_ruim_ainda_passa_pelo_osd(self):
        def reading(conf, width, height):
            return ocr._Reading("", tuple(_word("palavra", conf, 0, 0, width, height) for _ in range(40)))

        self.assertTrue(ocr._clearly_upright(reading(90, 100, 30)))
        self.assertFalse(ocr._clearly_upright(reading(90, 30, 100)))
        self.assertFalse(ocr._clearly_upright(reading(40, 100, 30)))

    def test_bloco_com_margem_comida_e_relido(self):
        words = [_word("XX", 10, 0, 0, height=70), _word("=", 10, 100, 0, height=70)]
        words += [_word(f"p{i}", 95, 100 * i, 0) for i in range(2, 8)]
        reading = ocr._Reading(" ".join(word.text for word in words) + "\n\nfim",
                               (*words, _word("fim", 95, 0, 900, block=2)))
        good = ocr._Reading("Nome p1 p2 p3 p4 p5 p6 p7\n", tuple(_word(f"p{i}", 96, 100 * i, 0) for i in range(8)))
        image = Image.new("RGB", (1000, 1000), "white")
        repaired = ocr._repair_paragraphs(image, reading, lambda crop, psm: good)
        self.assertEqual(repaired.text, "Nome p1 p2 p3 p4 p5 p6 p7\n\nfim")
        self.assertEqual(len(repaired.words), 9)
        worse = ocr._Reading("lixo", (_word("lixo", 20, 0, 0),))
        self.assertEqual(ocr._repair_paragraphs(image, reading, lambda crop, psm: worse), reading)


class PaginaRepetidaTest(unittest.TestCase):
    def test_imagem_identica_e_lida_uma_vez(self):
        with fitz.open() as document:
            for _ in range(3):
                document.new_page(width=100, height=100).draw_rect((10, 10, 60, 60), fill=(0, 0, 0))
            with mock.patch.object(pdf_converter, "recognize_image", return_value=("texto", 0)) as read:
                texts = pdf_converter._internal_ocr(
                    document, {0: "ocr", 1: "ocr", 2: "ocr"}, AppConfig(ocr_workers=2), None, None, None)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(texts, {0: ("texto", 0), 1: ("texto", 0), 2: ("texto", 0)})


if __name__ == "__main__":
    unittest.main()
