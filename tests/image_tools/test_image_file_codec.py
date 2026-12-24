import io
import os
import tempfile
import unittest
from unittest.mock import patch
import warnings

import numpy as np
from PIL import Image, PngImagePlugin

from labelimg.image_tools.infrastructure.image_codec import (
    ImageFileCodec,
    UnsupportedImageFile,
)


class ImageFileCodecTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.codec = ImageFileCodec()

    def tearDown(self):
        self.temporary.cleanup()

    def path(self, name):
        return os.path.join(self.temporary.name, name)

    def test_all_entry_points_reject_color_16_bit_and_multiframe_png(self):
        import cv2
        path = self.path("source.png")
        for channels in (3, 4, None):
            if channels:
                data = np.full((8, 12, channels), 30567, dtype=np.uint16)
                with open(path, "wb") as stream:
                    stream.write(cv2.imencode(".png", data)[1].tobytes())
            else:
                Image.new("RGB", (12, 8), "red").save(
                    path, save_all=True, append_images=[Image.new("RGB", (12, 8), "blue")]
                )
            for operation in (self.codec.inspect, self.codec.load, self.codec.load_preview,
                              lambda p: self.codec.transform(p, "rotate-clockwise")):
                with self.subTest(channels=channels, operation=operation):
                    with self.assertRaises(UnsupportedImageFile):
                        operation(path)

    def test_jpeg_round_trip_preserves_dimensions_exif_icc_and_dpi(self):
        path = self.path("source.jpg")
        image = Image.new("RGB", (64, 48), (100, 110, 120))
        exif = Image.Exif()
        exif[271] = "LabelImg Camera"
        exif[274] = 1
        icc = b"test-icc-profile"
        image.save(
            path,
            quality=87,
            subsampling=1,
            exif=exif,
            icc_profile=icc,
            dpi=(144, 144),
        )

        loaded = self.codec.load(path)
        changed = loaded.pixels.copy()
        changed[10:20, 10:20] = (12, 34, 56)
        encoded = self.codec.encode(loaded, changed)
        output = Image.open(io.BytesIO(encoded))

        self.assertEqual(output.format, "JPEG")
        self.assertEqual(output.size, (64, 48))
        self.assertEqual(output.getexif().get(271), "LabelImg Camera")
        self.assertEqual(output.getexif().get(274), 1)
        self.assertEqual(output.info.get("icc_profile"), icc)
        self.assertEqual(tuple(round(value) for value in output.info["dpi"]), (144, 144))

    def test_png_round_trip_preserves_alpha_and_text_metadata(self):
        path = self.path("source.png")
        pixels = np.zeros((32, 40, 4), dtype=np.uint8)
        pixels[:, :, :3] = (10, 20, 30)
        pixels[:, :, 3] = np.arange(40, dtype=np.uint8)
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("dataset", "acceptance")
        Image.fromarray(pixels, "RGBA").save(path, pnginfo=metadata, dpi=(96, 96))

        loaded = self.codec.load(path)
        encoded = self.codec.encode(loaded, loaded.pixels)
        output = Image.open(io.BytesIO(encoded))

        self.assertEqual(output.format, "PNG")
        self.assertEqual(output.mode, "RGBA")
        self.assertEqual(output.info.get("dataset"), "acceptance")
        self.assertTrue(np.array_equal(np.asarray(output)[:, :, 3], pixels[:, :, 3]))

    def test_exif_orientation_is_baked_into_pixels_and_normalized(self):
        path = self.path("oriented.jpg")
        pixels = np.zeros((20, 30, 3), dtype=np.uint8)
        pixels[:5, :5] = (255, 0, 0)
        exif = Image.Exif()
        exif[274] = 6
        Image.fromarray(pixels, "RGB").save(path, exif=exif)

        loaded = self.codec.load(path)
        encoded = self.codec.encode(loaded, loaded.pixels)

        self.assertEqual(loaded.size, (20, 30))
        with Image.open(io.BytesIO(encoded)) as output:
            self.assertEqual(output.size, (20, 30))
            self.assertEqual(output.getexif().get(274), 1)

    def test_preview_is_bounded_but_reports_oriented_source_dimensions(self):
        path = self.path("large-oriented.jpg")
        pixels = np.zeros((300, 400, 3), dtype=np.uint8)
        exif = Image.Exif()
        exif[274] = 6
        Image.fromarray(pixels, "RGB").save(path, exif=exif)

        preview = self.codec.load_preview(path, max_pixels=10_000)

        self.assertEqual(preview.size, (300, 400))
        self.assertLessEqual(
            preview.preview_size[0] * preview.preview_size[1],
            10_000,
        )
        self.assertEqual(preview.mode, "RGB")

    def test_decompression_bomb_warning_does_not_abort_bounded_preview(self):
        path = self.path("warning.png")
        Image.new("RGB", (20, 20), "white").save(path)

        with patch.object(Image, "MAX_IMAGE_PIXELS", 300), warnings.catch_warnings(
            record=True
        ) as caught:
            warnings.simplefilter("always")
            preview = self.codec.load_preview(path, max_pixels=100)

        self.assertEqual(preview.preview_size, (10, 10))
        self.assertTrue(any(
            isinstance(item.message, Image.DecompressionBombWarning)
            for item in caught
        ))

    def test_inspection_reads_dimensions_without_decoding_pixels(self):
        path = self.path("inspect.png")
        Image.new("RGBA", (40, 30), (10, 20, 30, 40)).save(path)

        with patch.object(
            Image.Image,
            "load",
            side_effect=AssertionError("pixel decode is not allowed"),
        ):
            info = self.codec.inspect(path)

        self.assertEqual(info.size, (40, 30))
        self.assertEqual(info.mode, "RGBA")

    def test_native_rotation_preserves_jpeg_metadata_and_channel_mode(self):
        path = self.path("native.jpg")
        exif = Image.Exif()
        exif[271] = "LabelImg Camera"
        exif[274] = 1
        Image.new("L", (64, 48), 90).save(
            path,
            exif=exif,
            dpi=(144, 144),
        )

        transformed = self.codec.transform(path, "rotate-clockwise")

        self.assertEqual(transformed.source_size, (64, 48))
        self.assertEqual(transformed.output_size, (48, 64))
        with Image.open(io.BytesIO(transformed.content)) as output:
            self.assertEqual(output.format, "JPEG")
            self.assertEqual(output.mode, "L")
            self.assertEqual(output.size, (48, 64))
            self.assertEqual(output.getexif().get(271), "LabelImg Camera")
            self.assertEqual(output.getexif().get(274), 1)

    def test_bmp_round_trip_keeps_bmp_format_and_dimensions(self):
        path = self.path("source.bmp")
        Image.new("RGB", (31, 27), "white").save(path)

        loaded = self.codec.load(path)
        output = Image.open(io.BytesIO(self.codec.encode(loaded, loaded.pixels)))

        self.assertEqual(output.format, "BMP")
        self.assertEqual(output.size, (31, 27))

    def test_resized_round_trip_preserves_every_supported_channel_mode(self):
        cases = (
            ("gray.jpg", "L", 80),
            ("rgb.jpg", "RGB", (40, 80, 120)),
            ("gray.png", "L", 80),
            ("rgb.png", "RGB", (40, 80, 120)),
            ("alpha.png", "RGBA", (40, 80, 120, 160)),
            ("gray.bmp", "L", 80),
            ("rgb.bmp", "RGB", (40, 80, 120)),
        )

        for name, mode, color in cases:
            with self.subTest(name=name, mode=mode):
                path = self.path(name)
                Image.new(mode, (8, 6), color).save(path)
                loaded = self.codec.load(path)
                resized = np.ascontiguousarray(loaded.pixels[:3, :4])

                encoded = self.codec.encode(
                    loaded,
                    resized,
                    output_size=(4, 3),
                )

                with Image.open(io.BytesIO(encoded)) as output:
                    self.assertEqual(output.mode, mode)
                    self.assertEqual(output.size, (4, 3))

    def test_rejects_unsupported_extension_and_sixteen_bit_png(self):
        gif = self.path("source.gif")
        Image.new("RGB", (10, 10), "white").save(gif)
        with self.assertRaises(UnsupportedImageFile):
            self.codec.load(gif)

        sixteen_bit = self.path("source.png")
        Image.fromarray(
            np.full((10, 10), 1024, dtype=np.uint16),
        ).save(sixteen_bit)
        with self.assertRaises(UnsupportedImageFile):
            self.codec.load(sixteen_bit)
        with self.assertRaises(UnsupportedImageFile):
            self.codec.load_preview(sixteen_bit)


if __name__ == "__main__":
    unittest.main()
