import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

import fitz

from converters import pdf_converter as pc
from converters.common import ConversionCancelled


class ParaleloTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = str(Path(self.folder.name) / "doc.pdf")
        with fitz.open() as document:
            for number in range(24):
                document.new_page().insert_text((72, 72), f"Página {number} valor R$ {number},00 em 01/02/2020")
            document.save(self.path)
        self.blocks = [list(range(start, start + 8)) for start in range(0, 24, 8)]

    def tearDown(self):
        self.folder.cleanup()

    def test_mesmo_texto_que_em_fila(self):
        with fitz.open(self.path) as document:
            serial = {}
            for block in self.blocks:
                serial.update(pc._extract_block(document, block, False))
        parallel = pc._parallel_blocks(self.path, self.blocks, False, 2, 24, None, None)
        self.assertEqual(serial, parallel)

    def test_cancelar_interrompe(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ConversionCancelled):
            pc._parallel_blocks(self.path, self.blocks, False, 2, 24, cancel, None)

    def test_travamento_vira_erro_tratado(self):
        with mock.patch.object(pc, "_STALL_SECONDS", -1), self.assertRaises(pc.BrokenProcessPool):
            pc._parallel_blocks(self.path, self.blocks, False, 2, 24, None, None)


if __name__ == "__main__":
    unittest.main()
