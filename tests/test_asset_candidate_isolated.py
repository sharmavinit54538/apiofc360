"""Source-body diagnostics only; run directly with Python, not a DB gate."""
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name):
    tree = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    scope = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), path, 'exec'), scope)
    return scope[name]


class ImageSignatureTests(unittest.TestCase):
    def setUp(self):
        self.detect = load_function('app/api/assets.py', '_detect_asset_image_type')

    def test_jpeg(self):
        self.assertEqual(self.detect(b'\xff\xd8\xff\x00'), 'image/jpeg')

    def test_png(self):
        self.assertEqual(self.detect(b'\x89PNG\r\n\x1a\n'), 'image/png')

    def test_gif(self):
        self.assertEqual(self.detect(b'GIF89a'), 'image/gif')
        self.assertEqual(self.detect(b'GIF87a'), 'image/gif')

    def test_webp(self):
        self.assertEqual(self.detect(b'RIFF\x00\x00\x00\x00WEBP'), 'image/webp')

    def test_riff_wav_rejected(self):
        self.assertIsNone(self.detect(b'RIFF\x00\x00\x00\x00WAVE'))

    def test_truncated_and_unsupported_rejected(self):
        for content in (b'', b'\x89PNG', b'GIF8', b'RIFF', b'<svg/>'):
            self.assertIsNone(self.detect(content))


if __name__ == '__main__':
    unittest.main(verbosity=2)
