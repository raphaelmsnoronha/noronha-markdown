"""Assinados (.p7s), cópias, divisão de arquivos grandes, compactados e degravação."""
import base64
import contextlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest import mock

from config import AppConfig
from conversion import convert_text, merge_documents, save_markdown
from converters import archive_converter, media_converter
from converters.p7s_converter import extrair_conteudo
from lote import repetidos
from partes import cortar, dividir_saida

CONFIG = AppConfig(split_events=False)
SIGNED = bytes.fromhex("06092a864886f70d010702")
DATA = bytes.fromhex("06092a864886f70d010701")


def der(tag, *items):
    body = b"".join(items)
    if len(body) < 128:
        return bytes([tag, len(body)]) + body
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + body


def ber(tag, *items):
    return bytes([tag, 0x80]) + b"".join(items) + b"\0\0"


def p7s(content, seq=der, detached=False):
    if seq is der:
        octets = der(0x04, content)
    else:  # BER: OCTET STRING em pedaços, tamanhos indefinidos
        octets = ber(0x24, *(der(0x04, content[i:i + 7]) for i in range(0, len(content), 7)))
    encap = [DATA] + ([] if detached else [seq(0xA0, octets)])
    signed = seq(0x30, der(0x02, b"\1"), seq(0x31), seq(0x30, *encap), seq(0x31))
    return seq(0x30, SIGNED, seq(0xA0, signed))


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)

    def arquivo(self, name, content):
        path = self.tmp / name
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return path

    def zip(self, name, members):
        path = self.tmp / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
            for member, content in members:
                package.writestr(member, content)
        return path


class AssinadoTests(Base):
    def test_der_ber_e_base64(self):
        content = b"Contrato ficticio de teste " * 20
        for data in (p7s(content), p7s(content, ber), base64.encodebytes(p7s(content))):
            self.assertEqual(extrair_conteudo(data), content)

    def test_converte_avisa_e_nomeia(self):
        source = self.arquivo("peticao.txt.p7s", p7s("Ação fictícia".encode(), ber))
        result = convert_text(source, config=CONFIG)
        self.assertIn("Ação fictícia", result.body)
        self.assertIn("NÃO foi verificada", result.body)
        self.assertIn("assinatura digital não verificada", result.warnings)
        self.assertEqual(save_markdown(result.source, result.markdown, config=CONFIG).name, "peticao.md")

    def test_pdf_sem_extensao_interna(self):
        import fitz

        with fitz.open() as document:
            document.new_page().insert_text((50, 50), "Texto digital suficiente de um documento ficticio")
            content = document.tobytes()
        result = convert_text(self.arquivo("doc.p7s", p7s(content)), config=CONFIG)
        self.assertIn("documento ficticio", result.body)
        self.assertEqual(result.pages, 1)

    def test_destacada_e_lixo(self):
        for data, message in ((p7s(b"x", detached=True), "só a assinatura"), (b"nada", "corrompido")):
            with self.assertRaisesRegex(Exception, message):
                convert_text(self.arquivo("a.pdf.p7s", data), config=CONFIG)
        with self.assertRaises(ValueError):
            extrair_conteudo(p7s(b"abc")[:30])


class CopiasTests(Base):
    def test_acha_so_iguais(self):
        paths = [self.arquivo(n, c) for n, c in (("a.txt", "um"), ("b.txt", "um"), ("c.txt", "xx"))]
        self.assertEqual(repetidos(paths), {1: 0})

    def test_linha_de_comando_converte_uma_vez(self):
        import app

        paths = [str(self.arquivo(n, "mesmo conteúdo fictício")) for n in ("a.txt", "b.txt")]
        output = io.StringIO()
        fake = lambda path, mode, taken: Path(path).with_suffix(".md")
        with mock.patch.object(app, "convert_file", side_effect=fake) as convert, \
                contextlib.redirect_stdout(output):
            outputs, errors, copies = app._convert_batch(paths, "auto")
        self.assertEqual((convert.call_count, len(outputs), errors, copies), (1, 1, [], 1))
        self.assertIn("Cópia idêntica", output.getvalue())

    def test_reunido_lista_repetidas(self):
        item = convert_text(self.arquivo("a.txt", "x"), config=CONFIG)
        text = merge_documents([item], "lote", False, repeated=[("b.txt", "a.txt")])
        self.assertIn("b.txt é cópia idêntica de a.txt", text)


class DivisaoTests(Base):
    def test_cortar_nao_perde_nada(self):
        text = "# t\n\n" + "".join(f"[p. {i}]\n\n" + "palavra " * 50 + "\n\n" for i in range(30)) + "z" * 2000
        parts = cortar(text, 900)
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(len(part) <= 900 for part in parts))

    def test_grava_indice_e_partes(self):
        body = "".join(f"[p. {i}]\n\nCláusula fictícia número {i}. " + "abc " * 100 + "\n\n" for i in range(20))
        source = self.arquivo("grande.txt", body)
        config = replace(CONFIG, limite_tokens_md=300)
        result = convert_text(source, config=config)
        output = save_markdown(result.source, result.markdown, config=config)
        index = output.read_text(encoding="utf-8")
        parts = sorted((self.tmp / "grande - partes").glob("*.md"))
        self.assertGreater(len(parts), 1)
        self.assertIn("parte 001.md", index)
        joined = "".join(p.read_text(encoding="utf-8").split("\n\n", 1)[1] for p in parts)
        self.assertEqual(joined, result.markdown.strip() + "\n")
        self.assertEqual(dividir_saida(output, "curto", 300), 0)
        self.assertEqual(dividir_saida(output, "x" * 9000, 0), 0)


class CompactadoTests(Base):
    def test_converte_lista_copias_e_recusa_zip_slip(self):
        source = self.zip("lote.zip", [
            ("pasta/a.txt", "Documento fictício A"), ("b.txt", "Documento fictício A"),
            ("../fora.txt", "invasor"), ("programa.exe", "MZ"), ("assinado.txt.p7s", p7s(b"Documento B")),
        ])
        result = convert_text(source, config=CONFIG)
        for expected in ("Documento fictício A", "Documento B", "b.txt é cópia idêntica de pasta/a.txt",
                         "../fora.txt: caminho suspeito", "programa.exe: formato não suportado"):
            self.assertIn(expected, result.body)
        self.assertNotIn("invasor", result.body)
        self.assertFalse((self.tmp.parent / "fora.txt").exists())
        self.assertTrue(any("não convertido" in warning for warning in result.warnings))

    def test_bomba_e_limites(self):
        bomb = self.zip("bomba.zip", [("zeros.txt", b"0" * 5_000_000)])
        nested = self.zip("fora.zip", [("dentro.zip", bomb.read_bytes()), ("ok.txt", "ok")])
        many = self.zip("muitos.zip", [(f"{i}.txt", str(i)) for i in range(6)])
        for source, limits, message in (
            (bomb, {"folga": 1000, "taxa": 10}, "armadilha"),
            (nested, {"folga": 1000, "taxa": 10}, "armadilha"),
            (bomb, {"total": 1000}, "armadilha"),
            (many, {"arquivos": 3}, "demais"),
        ):
            with self.subTest(source=source.name, limits=limits), self.assertRaisesRegex(Exception, message):
                convert_text(source, config=CONFIG, orcamento=archive_converter.Orcamento(**limits))

    def test_recursao_limitada(self):
        data = self.zip("0.zip", [("fundo.txt", "no fundo")]).read_bytes()
        for level in range(1, 5):
            source = self.zip(f"{level}.zip", [("dentro.zip", data), (f"n{level}.txt", f"nivel {level}")])
            data = source.read_bytes()
        result = convert_text(source, config=CONFIG)
        self.assertIn("aninhados demais", result.body)
        self.assertNotIn("no fundo", result.body)

    def test_rar_sem_programa(self):
        with mock.patch.object(archive_converter, "_find_rar_tool", return_value=None):
            with self.assertRaisesRegex(Exception, "7-Zip"):
                convert_text(self.arquivo("a.rar", b"Rar!x"), config=CONFIG)

    @unittest.skipUnless((archive_converter._find_rar_tool() or ("",))[0] == "7z", "sem 7-Zip")
    def test_rar_pelo_7z(self):
        # O 7z reconhece o formato pelo conteúdo: um zip renomeado exercita o mesmo caminho.
        source = self.zip("a.zip", [("pasta/ação.txt", "Documento fictício no rar")])
        result = convert_text(source.rename(self.tmp / "a.rar"), config=CONFIG)
        self.assertIn("Documento fictício no rar", result.body)
        self.assertIn("pasta/ação.txt", result.body)
        slip = self.zip("s.zip", [("../x.txt", "invasor")]).rename(self.tmp / "s.rar")
        with self.assertRaisesRegex(Exception, "suspeitos"):
            convert_text(slip, config=CONFIG)


class DegravacaoTests(Base):
    def config(self, command):
        return replace(CONFIG, degravar_cmd=command)

    def test_comando_configurado(self):
        script = self.arquivo("falso.py", (
            "import sys, pathlib\n"
            "assert sys.argv[1] == 'audio.mp3' and sys.argv[2] == '-o'\n"
            "pathlib.Path(sys.argv[3], 'audio.txt').write_text('[00:00:01] fala ficticia', encoding='utf-8')\n"
        ))
        source = self.arquivo("reuniao & teste %PATH%.mp3", b"x")
        result = convert_text(source, config=self.config(f'"{sys.executable}" "{script}"'))
        self.assertIn("[00:00:01] fala ficticia", result.body)
        self.assertIn("Degravação automática", result.body)

    @unittest.skipUnless(os.name == "nt", "só no Windows")
    def test_cmd_com_nome_malicioso(self):
        script = self.arquivo("falso ferr.cmd", "@echo off\r\necho [00:00:02] ok> %4\\a.txt\r\n")
        source = self.arquivo("x&echo invadido&y.mp3", b"x")
        result = convert_text(source, config=self.config(f'"{script}" degravar'))
        self.assertIn("[00:00:02] ok", result.body)
        self.assertNotIn("invadido", result.body.partition("\n")[2])  # o título é o nome do arquivo

    def test_sem_nada_avisa(self):
        with mock.patch.object(media_converter, "achar_programa", return_value=None), \
                mock.patch.dict(sys.modules, {"faster_whisper": None}):
            with self.assertRaisesRegex(Exception, "Não há como degravar"):
                convert_text(self.arquivo("a.ogg", b"x"), config=CONFIG)


if __name__ == "__main__":
    unittest.main()
