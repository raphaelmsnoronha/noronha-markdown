import unittest

from PIL import Image, ImageDraw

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


if __name__ == "__main__":
    unittest.main()
