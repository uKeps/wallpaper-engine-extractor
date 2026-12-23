import random
import unittest
import zlib

from builders import ETC2_ALPHA, ETC2_COLOR_BLOCKS, etc2_block_rgba
from wallpaper_engine_extractor.etc2 import decode_etc2_rgba


def rows(rgba: bytes, width: int) -> list[bytes]:
    return [rgba[at:at + width * 4] for at in range(0, len(rgba), width * 4)]


class Etc2Test(unittest.TestCase):
    def test_every_mode(self):
        for mode, (color, _) in ETC2_COLOR_BLOCKS.items():
            with self.subTest(mode):
                rgba = decode_etc2_rgba(ETC2_ALPHA + color, 4, 4)
                pixels = [tuple(rgba[i:i + 4]) for i in range(0, 64, 4)]
                self.assertEqual(pixels, etc2_block_rgba(mode))

    def test_alpha_saturates(self):
        color = ETC2_COLOR_BLOCKS["T"][0]
        for base, expected in ((250, [235, 220, 205, 100, 250, 255, 255, 255]), (5, [0, 0, 0, 0, 5, 20, 35, 140])):
            block = bytes([base, 0xFD]) + ETC2_ALPHA[2:] + color  # multiplier 15
            column = rows(decode_etc2_rgba(block, 4, 4), 4)
            self.assertEqual([row[x * 4 + 3] for x in (0, 1) for row in column], expected)

    def test_blocks_go_left_to_right_and_the_padding_is_cropped(self):
        names = list(ETC2_COLOR_BLOCKS)
        data = b"".join(ETC2_ALPHA + ETC2_COLOR_BLOCKS[name][0] for name in names)
        blocks = [etc2_block_rgba(name) for name in names]
        for width, height in ((12, 8), (9, 5), (10, 7)):  # 3 x 2 blocks
            with self.subTest(size=(width, height)):
                expected = b"".join(
                    bytes(blocks[y // 4 * 3 + x // 4][y % 4 * 4 + x % 4]) for y in range(height) for x in range(width)
                )
                self.assertEqual(decode_etc2_rgba(data, width, height), expected)
        self.assertEqual(decode_etc2_rgba(data[:16], 1, 1), bytes(blocks[0][0]))

    def test_random_blocks_match_the_reference_decoder(self):
        # The checksum was taken where this output equals that of the texture2ddecoder package.
        data = random.Random(5).randbytes(16 * 256)
        self.assertEqual(zlib.crc32(decode_etc2_rgba(data, 64, 64)), 0x39E98261)

    def test_short_data(self):
        for size in (0, 15, 63):
            with self.subTest(size), self.assertRaises(ValueError):
                decode_etc2_rgba(bytes(size), 8, 8)


if __name__ == "__main__":
    unittest.main()
