import random
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from config import AppConfig
from converters import ocr
from converters.ocr import _denoise


class RuidoTest(unittest.TestCase):
    def _pagina(self) -> Image.Image:
        image = Image.new("L", (600, 400), 215)
        ImageDraw.Draw(image).rectangle((50, 50, 300, 90), fill=20)
        return image

    def test_pagina_limpa_fica_como_esta(self):
        image = self._pagina()
        self.assertIs(_denoise(image), image)

    def test_grao_e_filtrado(self):
        noisy = Image.blend(self._pagina(), Image.effect_noise((600, 400), 70), 0.35)
        clean = _denoise(noisy)
        self.assertIsNot(clean, noisy)
        self.assertGreater(sum(clean.crop((350, 150, 550, 350)).histogram()[180:]), 0.9 * 200 * 200)

    def test_grao_esparso_sai_e_os_tracos_ficam(self):
        page = self._pagina()
        draw = ImageDraw.Draw(page)
        draw.rectangle((100, 200, 102, 240), fill=20)  # traço fino
        draw.rectangle((120, 236, 125, 246), fill=20)  # vírgula
        noisy = page.copy()
        rnd = random.Random(1)
        for _ in range(int(600 * 400 * 0.01)):
            noisy.putpixel((rnd.randrange(600), rnd.randrange(150, 400)), 0)
        clean = _denoise(noisy)
        dark = lambda img, box: sum(img.crop(box).histogram()[:150])
        self.assertEqual(dark(clean, (100, 200, 103, 241)), 3 * 41)
        self.assertGreaterEqual(dark(clean, (120, 236, 126, 247)), 60)
        self.assertLess(dark(clean, (300, 150, 600, 400)), 30)

    def test_releitura_com_mais_lixo_nao_substitui_a_boa(self):
        def reading(text, conf):
            words = tuple(ocr._Word(1, 1, 1, (0, 0, 40, 10), conf, w) for w in text.split())
            return ocr._Reading(text, words)

        boa = "valor do contrato " * 15
        leituras = {3: reading(boa, 90), 6: reading("| o . " * 30, 40)}
        config = AppConfig(ocr_osd=False, ocr_preprocess=False, deskew=False, ocr_legal_fix=False)
        with patch.object(ocr, "_ocr", lambda command, source, language, psm, env, cancel: leituras[psm]):
            texto, _ = ocr.recognize_image(self._pagina(), config)
        self.assertNotIn("|", texto)


if __name__ == "__main__":
    unittest.main()
