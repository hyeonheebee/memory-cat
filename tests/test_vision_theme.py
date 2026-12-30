import base64
import tempfile
import unittest
from io import BytesIO
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from PIL import Image, ImageDraw

import apppaths
import desktop_cat
import vision_theme


def _png_b64(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _synthetic_sheet(stage_count=6):
    sheet = Image.new("RGB", (1200, 400), "white")
    draw = ImageDraw.Draw(sheet)
    spacing = 1200 // stage_count
    for index in range(stage_count):
        radius = 42 + index * 7
        center_x = spacing // 2 + index * spacing
        bottom = 350
        draw.ellipse(
            (
                center_x - radius,
                bottom - radius * 2,
                center_x + radius,
                bottom,
            ),
            fill=(85, 55, 35),
        )
    return sheet


def _transparent_sheet(fill, glow_alpha=0):
    """투명 배경 시트. 투명한 곳의 숨은 색은 실제로 받은 그림처럼 검정이다."""
    sheet = Image.new("RGBA", (1200, 400), (0, 0, 0, 0))
    draw = ImageDraw.Draw(sheet)
    if glow_alpha:
        draw.rectangle((0, 150, 1200, 380), fill=(255, 240, 230, glow_alpha))
    for index in range(6):
        radius = 42 + index * 7
        center_x = 100 + index * 200
        draw.ellipse(
            (center_x - radius, 350 - radius * 2, center_x + radius, 350),
            fill=fill,
        )
    return sheet


class VisionThemeTests(unittest.TestCase):
    def test_generate_sheet_edits_the_attached_photo_with_required_settings(self):
        generated = Image.new("RGB", (1536, 1024), "white")
        response = SimpleNamespace(
            data=[SimpleNamespace(b64_json=_png_b64(generated))]
        )
        client = Mock()
        client.images.edit.return_value = response

        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
                # 진짜 .env 로 가는 길을 막는다.
                patch.object(vision_theme, "load_dotenv_candidates"),
                patch.object(vision_theme, "OpenAI", return_value=client) as ctor,
            ):
                result = vision_theme.generate_sheet(photo)

        self.assertEqual(result.size, (1536, 1024))
        ctor.assert_called_once_with(
            api_key="test-key", timeout=180.0, max_retries=1
        )
        kwargs = client.images.edit.call_args.kwargs
        # 문구나 모델명을 여기에 다시 적으면 소스만 바꿨을 때 조용히 깨진다.
        # 확인하려는 것은 "설정한 값이 그대로 전달되는가" 이지 값 자체가 아니다.
        self.assertEqual(kwargs["model"], vision_theme.MODEL)
        self.assertEqual(kwargs["size"], vision_theme.IMAGE_SIZE)
        self.assertEqual(kwargs["quality"], vision_theme.DEFAULT_QUALITY)
        # 배경을 정하지 않으면(auto) 모델이 그때그때 흰색과 투명을 섞어 보낸다.
        self.assertEqual(kwargs["background"], "transparent")
        self.assertEqual(kwargs["output_format"], "png")
        self.assertNotIn("response_format", kwargs)
        self.assertEqual(Path(kwargs["image"].name), photo)
        self.assertEqual(kwargs["prompt"], vision_theme.SHEET_PROMPT)

    def test_generate_sheet_without_api_key_fails_without_a_local_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.dict("os.environ", {}, clear=True),
                patch.object(vision_theme, "load_dotenv_candidates"),
                patch.object(vision_theme, "OpenAI") as client_class,
            ):
                with self.assertRaisesRegex(
                    vision_theme.ThemeGenerationError,
                    "OPENAI_API_KEY is missing",
                ):
                    vision_theme.generate_sheet(photo)

        client_class.assert_not_called()

    def test_generate_sheet_surfaces_api_errors_as_one_line(self):
        client = Mock()
        client.images.edit.side_effect = RuntimeError("network\nunavailable")
        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
                # 진짜 .env 로 가는 길을 막는다.
                patch.object(vision_theme, "load_dotenv_candidates"),
                patch.object(vision_theme, "OpenAI", return_value=client),
            ):
                with self.assertRaisesRegex(
                    vision_theme.ThemeGenerationError,
                    "OpenAI image generation failed: network unavailable",
                ):
                    vision_theme.generate_sheet(photo)


    def test_build_theme_turns_six_detected_stages_into_a_complete_theme(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            frames_dir = root / "frames"
            photo = root / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.object(vision_theme, "FRAMES_DIR", frames_dir),
                patch.object(
                    vision_theme,
                    "generate_sheet",
                    return_value=_synthetic_sheet(),
                ) as generate,
            ):
                result = vision_theme.build_theme(photo, "mypet", "high")

            output = frames_dir / "mypet"
            self.assertEqual(
                result,
                {"detected_stages": 6, "output_path": str(output)},
            )
            generate.assert_called_once_with(photo, retry_prompt=False)
            self.assertEqual(len(list(output.glob("cat_*.png"))), 40)
            self.assertTrue((output / "cat_00.png").is_file())
            self.assertTrue((output / "cat_39.png").is_file())
            self.assertTrue((output / "_preview.png").is_file())
            self.assertTrue((output / "_raw.png").is_file())
            with patch.object(desktop_cat, "FRAMES_BASE", str(frames_dir)):
                self.assertIn("mypet", desktop_cat.discover_themes())

    def test_a_transparent_sheet_is_cut_by_its_own_alpha(self):
        """투명한 곳의 숨은 색이 검정이어도 여섯 마리로 나뉘어야 한다.

        실제로 gpt-image-2.6-sunburst 가 이런 그림을 보냈고, 투명도를 버리고
        RGB 로만 보면 온통 검은 한 덩어리로 보여 단계가 1개로 잡혔다.
        """
        detected, stages = vision_theme._prepare_stages(
            _transparent_sheet(fill=(85, 55, 35, 255))
        )
        self.assertEqual(len(detected), 6)
        self.assertEqual(len(stages), 6)

    def test_white_fur_survives_on_a_transparent_sheet(self):
        """흰 털은 배경이 아니다. 흰색을 지우는 방식이면 몸에 구멍이 난다."""
        _, stages = vision_theme._prepare_stages(
            _transparent_sheet(fill=(255, 255, 255, 255))
        )
        self.assertEqual(len(stages), 6)
        for stage in stages:
            center = (stage.width // 2, stage.height // 2)
            self.assertEqual(stage.getpixel(center), (255, 255, 255, 255))

    def test_a_glow_around_the_pets_is_not_part_of_them(self):
        """크림색 강아지에서 실제로 받은 그림처럼, 빛 번짐이 여섯을 잇는 경우."""
        for glow_alpha in (8, 100, 200):
            with self.subTest(glow_alpha=glow_alpha):
                detected, stages = vision_theme._prepare_stages(
                    _transparent_sheet(
                        fill=(85, 55, 35, 255), glow_alpha=glow_alpha
                    )
                )
                self.assertEqual(len(detected), 6)
                self.assertEqual(stages[0].getpixel((12, 12))[3], 0)

    def test_stages_that_only_overlap_in_columns_are_separated(self):
        """꼬리 위로 옆 강아지의 귀가 와도, 닿지 않았으면 서로 다른 단계다."""
        sheet = _transparent_sheet(fill=(85, 55, 35, 255))
        draw = ImageDraw.Draw(sheet)
        # 첫째의 꼬리(아래)는 오른쪽으로, 둘째의 귀(위)는 왼쪽으로 뻗는다.
        draw.rectangle((100, 330, 210, 345), fill=(200, 0, 0, 255))
        draw.rectangle((190, 262, 300, 275), fill=(0, 0, 200, 255))
        detected, stages = vision_theme._prepare_stages(sheet)
        self.assertEqual(len(detected), 6)
        self.assertGreater(detected[0][1], detected[1][0])
        # 첫 단계 그림에 옆 강아지의 파란 귀가 섞여 들어오면 안 된다.
        colours = [c for _, c in stages[0].getcolors(maxcolors=240 * 240)]
        self.assertFalse([c for c in colours if c[2] > 150 and c[3] > 0])

    def test_an_opaque_rgba_sheet_still_uses_the_white_background(self):
        detected, stages = vision_theme._prepare_stages(
            _synthetic_sheet().convert("RGBA")
        )
        self.assertEqual(len(detected), 6)
        self.assertEqual(stages[0].getpixel((0, 0))[3], 0)

    def test_build_theme_retries_once_with_a_stronger_separation_prompt(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            frames_dir = root / "frames"
            photo = root / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.object(vision_theme, "FRAMES_DIR", frames_dir),
                patch.object(
                    vision_theme,
                    "generate_sheet",
                    side_effect=[_synthetic_sheet(3), _synthetic_sheet(6)],
                ) as generate,
            ):
                result = vision_theme.build_theme(photo, "retry-pet", "low")

            self.assertEqual(result["detected_stages"], 6)
            self.assertEqual(
                generate.call_args_list,
                [
                    call(photo, retry_prompt=False),
                    call(photo, retry_prompt=True),
                ],
            )
            self.assertEqual(
                len(list((frames_dir / "retry-pet").glob("cat_*.png"))),
                40,
            )

    def test_failed_retry_keeps_raw_images_without_partial_theme_frames(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            frames_dir = root / "frames"
            photo = root / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.object(vision_theme, "FRAMES_DIR", frames_dir),
                patch.object(
                    vision_theme,
                    "generate_sheet",
                    side_effect=[_synthetic_sheet(3), _synthetic_sheet(3)],
                ),
            ):
                with self.assertRaisesRegex(
                    vision_theme.ThemeGenerationError,
                    "detected 3, 3 stage",
                ):
                    vision_theme.build_theme(photo, "failed-pet", "medium")

            output = frames_dir / "failed-pet"
            self.assertTrue((output / "_raw.png").is_file())
            self.assertTrue((output / "_raw_attempt1.png").is_file())
            self.assertFalse((output / "_preview.png").exists())
            self.assertEqual(list(output.glob("cat_*.png")), [])

    def test_sheets_outside_the_expected_stage_count_are_rejected(self):
        """6단계 시트만 통과시킨다. 5개면 두 마리가 붙은 것이고, 7개면 한 마리가 쪼개진 것이다."""
        for stages in (vision_theme.MIN_DETECTED_STAGES - 1,
                       vision_theme.MAX_DETECTED_STAGES + 1):
            with self.subTest(stages=stages), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                photo = root / "pet.jpg"
                Image.new("RGB", (64, 64), "brown").save(photo)
                with (
                    patch.object(vision_theme, "FRAMES_DIR", root / "frames"),
                    patch.object(
                        vision_theme,
                        "generate_sheet",
                        side_effect=[_synthetic_sheet(stages), _synthetic_sheet(stages)],
                    ),
                ):
                    with self.assertRaises(vision_theme.ThemeGenerationError):
                        vision_theme.build_theme(photo, f"stages-{stages}", "medium")

    def test_failure_message_reports_the_configured_stage_count(self):
        """기대 단계 수를 문장에 따로 적으면 상수와 어긋난다. 메시지가 상수에서 나오는지 본다."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            photo = root / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.object(vision_theme, "FRAMES_DIR", root / "frames"),
                patch.object(
                    vision_theme,
                    "generate_sheet",
                    side_effect=[_synthetic_sheet(3), _synthetic_sheet(3)],
                ),
            ):
                with self.assertRaises(vision_theme.ThemeGenerationError) as ctx:
                    vision_theme.build_theme(photo, "message-check", "medium")

        message = str(ctx.exception)
        self.assertIn(str(vision_theme.MIN_DETECTED_STAGES), message)
        self.assertIn(str(vision_theme.MAX_DETECTED_STAGES), message)

    def test_retry_reaches_openai_with_stronger_prompt_and_selected_quality(self):
        responses = [
            SimpleNamespace(
                data=[SimpleNamespace(b64_json=_png_b64(_synthetic_sheet(3)))]
            ),
            SimpleNamespace(
                data=[SimpleNamespace(b64_json=_png_b64(_synthetic_sheet(6)))]
            ),
        ]
        client = Mock()
        client.images.edit.side_effect = responses

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            frames_dir = root / "frames"
            photo = root / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            with (
                patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
                # 진짜 .env 로 가는 길을 막는다.
                patch.object(vision_theme, "load_dotenv_candidates"),
                patch.object(vision_theme, "FRAMES_DIR", frames_dir),
                patch.object(vision_theme, "OpenAI", return_value=client),
            ):
                result = vision_theme.build_theme(photo, "api-retry", "high")

        self.assertEqual(result["detected_stages"], 6)
        self.assertEqual(client.images.edit.call_count, 2)
        first, second = client.images.edit.call_args_list
        self.assertEqual(first.kwargs["quality"], "high")
        # 프롬프트 문구를 손봐도 깨지지 않도록 상수를 직접 참조한다.
        # 검증하려는 것은 "재시도할 때만 강화 프롬프트가 덧붙는다" 이지 문구 자체가 아니다.
        retry_text = vision_theme.RETRY_PROMPT.strip()
        self.assertNotIn(retry_text, first.kwargs["prompt"])
        self.assertIn(retry_text, second.kwargs["prompt"])

    def test_cli_reports_generation_errors_as_one_readable_line(self):
        stderr = StringIO()
        with (
            patch.object(
                vision_theme,
                "build_theme",
                side_effect=vision_theme.ThemeGenerationError(
                    "OpenAI request failed:\nnetwork unavailable"
                ),
            ),
            patch("sys.stderr", stderr),
        ):
            exit_code = vision_theme.main(
                ["pet.jpg", "mypet", "--quality", "low"]
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(
            stderr.getvalue(),
            "Error: OpenAI request failed: network unavailable\n",
        )


class GenerateSheetDotenvEncodingTests(unittest.TestCase):
    """메모장이 UTF-16("유니코드")으로 저장한 ``.env`` 도 읽어야 한다.

    ⛔ 값은 절대 출력하지 않는다 — assertTrue(x == FAKE, ...) 만 쓴다.
    ``apppaths.dotenv_candidates`` 를 임시 파일로 패치해 진짜 ``.env`` 로는
    넘어가지 않는다.
    """

    FAKE = "sk-test-fake-encoding"

    def test_utf16_env_key_reaches_the_openai_client(self):
        generated = Image.new("RGB", (1536, 1024), "white")
        response = SimpleNamespace(
            data=[SimpleNamespace(b64_json=_png_b64(generated))]
        )
        client = Mock()
        client.images.edit.return_value = response

        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "pet.jpg"
            Image.new("RGB", (64, 64), "brown").save(photo)
            env_path = Path(temp_dir) / ".env"
            env_path.write_text(f"OPENAI_API_KEY={self.FAKE}\n", encoding="utf-16")
            missing = Path(temp_dir) / "missing" / ".env"
            with (
                patch.dict("os.environ", {}, clear=True),
                patch.object(apppaths, "dotenv_candidates",
                             return_value=(env_path, missing)),
                patch.object(vision_theme, "OpenAI", return_value=client) as ctor,
            ):
                # UnicodeDecodeError 가 나면 여기서 예외로 테스트가 실패한다.
                vision_theme.generate_sheet(photo)

        self.assertTrue(
            ctor.call_args.kwargs["api_key"] == self.FAKE,
            "UTF-16 .env 에서 읽은 키가 OpenAI 클라이언트로 전달되지 않음",
        )


FIXTURES = Path(__file__).with_name("fixtures")


class PhotoFormatTests(unittest.TestCase):
    """아이폰 기본 포맷인 HEIC 는 이미지 API 가 받지 않으므로 변환해야 한다."""

    def test_heic_photo_is_uploaded_as_jpeg(self):
        heic = FIXTURES / "pet.heic"
        self.assertEqual(heic.read_bytes()[4:12], b"ftypheic")

        with vision_theme.api_ready_photo(heic) as upload:
            self.assertNotEqual(upload, heic)
            with Image.open(upload) as converted:
                self.assertEqual(converted.format, "JPEG")
                self.assertEqual(converted.size, (400, 300))
            temporary = upload

        # 변환본은 업로드가 끝나면 남지 않는다.
        self.assertFalse(temporary.exists())

    def test_supported_photo_is_uploaded_without_reencoding(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            png = Path(temp_dir) / "pet.png"
            Image.new("RGB", (40, 30), "orange").save(png)
            before = png.read_bytes()

            with vision_theme.api_ready_photo(png) as upload:
                self.assertEqual(upload, png)
                self.assertEqual(upload.read_bytes(), before)

    def test_a_heic_photo_named_jpg_is_still_converted(self):
        # 아이폰에서 내보낸 사진은 이름만 .jpg 이고 내용은 HEIC 인 경우가 있다.
        with tempfile.TemporaryDirectory() as temp_dir:
            disguised = Path(temp_dir) / "pet.jpg"
            disguised.write_bytes((FIXTURES / "pet.heic").read_bytes())

            with vision_theme.api_ready_photo(disguised) as upload:
                with Image.open(upload) as converted:
                    self.assertEqual(converted.format, "JPEG")

    def test_generate_sheet_sends_a_decodable_image_for_a_heic_photo(self):
        uploaded = {}

        def capture(**kwargs):
            # 업로드가 끝나면 변환본은 지워지므로 호출 시점에 읽어 둔다.
            uploaded["bytes"] = kwargs["image"].read()
            return SimpleNamespace(
                data=[SimpleNamespace(b64_json=_png_b64(_synthetic_sheet()))]
            )

        client = Mock()
        client.images.edit.side_effect = capture

        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
            # 진짜 .env 로 가는 길을 막는다.
            patch.object(vision_theme, "load_dotenv_candidates"),
            patch.object(vision_theme, "OpenAI", return_value=client),
        ):
            vision_theme.generate_sheet(FIXTURES / "pet.heic")

        with Image.open(BytesIO(uploaded["bytes"])) as sent:
            self.assertEqual(sent.format, "JPEG")
            self.assertEqual(sent.size, (400, 300))

    def test_the_photo_picker_only_offers_formats_the_app_can_handle(self):
        self.assertIn("heic", desktop_cat.PET_PHOTO_TYPES)
        self.assertIn("webp", desktop_cat.PET_PHOTO_TYPES)


class LooksLikeHeicTests(unittest.TestCase):
    """I-1: 못 여는 파일을 전부 HEIC 취급하면 안 된다 — 내용을 직접 본다."""

    def test_a_real_heic_fixture_is_detected(self):
        self.assertTrue(vision_theme.looks_like_heic(FIXTURES / "pet.heic"))

    def test_major_brand_heic_is_detected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "synthetic.heic"
            path.write_bytes(
                b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
                + b"\x00" * 20
            )
            self.assertTrue(vision_theme.looks_like_heic(path))

    def test_heic_only_in_the_compatible_brand_list_is_detected(self):
        """주 브랜드는 heic 계열이 아니고 호환 브랜드 목록에만 있는 경우."""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "synthetic2.heic"
            # size=20, ftyp, major=mp41(비-HEIF), minor version, compat=heic
            path.write_bytes(
                b"\x00\x00\x00\x14ftypmp41\x00\x00\x00\x00heic"
            )
            self.assertTrue(vision_theme.looks_like_heic(path))

    def test_a_short_text_file_is_not_heic(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "note.txt"
            path.write_bytes(b"just an image!")  # 14 바이트, ftyp 없음
            self.assertFalse(vision_theme.looks_like_heic(path))

    def test_a_real_png_is_not_heic(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pet.png"
            Image.new("RGB", (4, 4), "white").save(path)
            self.assertFalse(vision_theme.looks_like_heic(path))

    def test_a_missing_file_is_not_heic(self):
        self.assertFalse(
            vision_theme.looks_like_heic(Path("/no/such/file.heic"))
        )


class RewriteAsJpegNonDarwinMessageTests(unittest.TestCase):
    """I-1: 비-darwin 분기는 원인별로 다른 안내를 내고, macOS 는 언급하지 않는다.

    ``generate_sheet``·``build_theme`` 등 로더는 부르지 않는다 — API 키·
    ``.env`` 에 닿지 않는다.
    """

    def test_heic_content_gets_a_heic_specific_message_without_macos(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "pet.jpg"
            photo.write_bytes((FIXTURES / "pet.heic").read_bytes())
            destination = Path(temp_dir) / "out.jpg"
            with patch.object(vision_theme.sys, "platform", "win32"):
                with self.assertRaises(
                    vision_theme.ThemeGenerationError
                ) as ctx:
                    vision_theme._rewrite_as_jpeg(photo, destination)
        message = str(ctx.exception)
        self.assertNotIn("macOS", message)
        self.assertIn("HEIC", message)

    def test_unreadable_content_gets_a_different_message_without_macos(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "broken.jpg"
            photo.write_bytes(b"not an image!!")
            destination = Path(temp_dir) / "out.jpg"
            with patch.object(vision_theme.sys, "platform", "win32"):
                with self.assertRaises(
                    vision_theme.ThemeGenerationError
                ) as ctx:
                    vision_theme._rewrite_as_jpeg(photo, destination)
        message = str(ctx.exception)
        self.assertNotIn("macOS", message)
        self.assertNotIn("HEIC", message)

    def test_the_two_non_darwin_messages_differ(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            heic_photo = Path(temp_dir) / "pet.jpg"
            heic_photo.write_bytes((FIXTURES / "pet.heic").read_bytes())
            text_photo = Path(temp_dir) / "broken.jpg"
            text_photo.write_bytes(b"not an image!!")
            destination = Path(temp_dir) / "out.jpg"
            with patch.object(vision_theme.sys, "platform", "win32"):
                with self.assertRaises(vision_theme.ThemeGenerationError) as heic_ctx:
                    vision_theme._rewrite_as_jpeg(heic_photo, destination)
                with self.assertRaises(vision_theme.ThemeGenerationError) as text_ctx:
                    vision_theme._rewrite_as_jpeg(text_photo, destination)
        self.assertNotEqual(str(heic_ctx.exception), str(text_ctx.exception))


if __name__ == "__main__":
    unittest.main()
