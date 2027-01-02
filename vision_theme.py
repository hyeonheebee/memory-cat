#!/usr/bin/env python3
"""Generate a Memory Cat theme from one pet photo with GPT Image."""

from __future__ import annotations

import argparse
import base64
import contextlib
import os
import shutil
import sys
import tempfile
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path

from openai import OpenAI
from PIL import Image

import apppaths
from brain import load_dotenv_candidates
from import_theme import (
    cut_background,
    fit_square,
    save_theme_frames,
    segments,
    transparent_stages,
)


MODEL = "gpt-image-2.6-sunburst"
IMAGE_SIZE = "1536x1024"
# 정하지 않으면(auto) 모델이 흰색과 투명을 섞어 보낸다. 흰 배경은 크림색 털과
# 구별이 안 돼 몸에 구멍이 나므로 투명으로 고정한다. 투명은 PNG 나 WebP 만 된다.
BACKGROUND = "transparent"
OUTPUT_FORMAT = "png"
DEFAULT_QUALITY = "medium"
QUALITY_CHOICES = ("low", "medium", "high")
# 새로 만든 테마는 언제나 사용자 폴더에 쌓인다. 설치된 앱 번들 안은 건드리지
# 않는다(다시 설치하면 지워지고, 나중에 코드서명을 하면 쓸 수도 없다).
FRAMES_DIR = apppaths.user_frames_dir()
# 이미지 API 가 직접 받는 포맷. HEIC 는 여기 없어서 변환이 필요하다.
API_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})
MIN_DETECTED_STAGES = 6
MAX_DETECTED_STAGES = 6

SHEET_PROMPT = """\
Use the attached photo as the identity reference and create a horizontal sprite sheet.
Preserve the distinctive fur color, markings, face, and ear shape of THIS exact pet.
Depict the same pet six times from left to right as a soft 3D toy figurine: smooth matte
vinyl surface, large simplified rounded forms, NO individual fur strands and no fine line
hatching, soft studio lighting with gentle rim light and soft shading on the body itself.
Chibi proportions: oversized round head, very large glossy dark eyes with two white
catchlights, tiny rounded paws, short stubby legs, small soft blush on the cheeks.
Keep the same character identity and art style in all six. Characters 1, 2 and 3 sit facing
straight toward the viewer; characters 4, 5 and 6 are seen from a three-quarter front angle.
Make the body grow fatter AND the pose grow lazier from left to right:
1 slim, sitting upright and tall, bright wide open eyes;
2 slightly plump, sitting, soft closed smile;
3 chubby, sitting low with legs tucked in, relaxed eyes;
4 very chubby, crouching down, half-closed sleepy eyes;
5 round, lying down as a flat loaf with front paws tucked, eyes nearly shut;
6 extremely round, melting flat and wide on the ground like a pancake, eyes fully closed in
a happy curve.
Each character must be clearly bigger and lower to the ground than the previous one, so the
silhouette changes from tall and narrow to short and wide.
Give every character a soft contour slightly darker than its fur so the silhouette
stays readable even for white or cream fur.
Characters 1, 2 and 3 have their tail completely hidden behind the body: draw no tail on them.
Characters 4, 5 and 6 have at most one tail, attached at the rump; never draw a second tail.
Draw the characters large so they fill most of the image height.
Use a fully transparent background. Leave a wide empty gap between neighboring
characters, at least half a character wide, so that no two characters ever touch or overlap.
Show exactly one horizontal row of exactly six characters, evenly spaced. no text, no labels, no watermark, no borders, no cast
shadow on the ground, nothing connecting two characters.
"""

RETRY_PROMPT = """\
exactly 6 clearly separated characters in one horizontal row, with wide empty gaps
between them. Keep every character fully separate: no touching, no overlap, no props, no
ground shadow, no reflection, no extra figures, no partial characters cropped at the left or
right edge. The background must be fully transparent with no glow, no gradient, no texture,
and no tint anywhere.
"""

def _expected_stages() -> str:
    """기대 단계 수를 상수에서 만들어 낸다. 메시지에 숫자를 따로 적으면 상수와 어긋난다."""
    if MIN_DETECTED_STAGES == MAX_DETECTED_STAGES:
        return f"exactly {MIN_DETECTED_STAGES}"
    return f"{MIN_DETECTED_STAGES} to {MAX_DETECTED_STAGES}"


_GENERATION_QUALITY = ContextVar(
    "vision_theme_generation_quality", default=DEFAULT_QUALITY
)


class ThemeGenerationError(RuntimeError):
    """A user-facing failure while generating or processing a pet theme."""


def _one_line(value: object) -> str:
    return " ".join(str(value).split())


#: ISO BMFF(HEIF/HEIC 계열) 브랜드. 주 브랜드나 호환 브랜드 목록에 이 중
#: 하나라도 있으면 HEIC/HEIF 로 본다.
_HEIF_BRANDS = frozenset({
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs",
    b"mif1", b"msf1",
})


def looks_like_heic(path) -> bool:
    """파일 앞부분만 보고 HEIC/HEIF(ISO BMFF) 컨테이너인지 확인한다.

    Pillow 로 못 여는 파일이 전부 HEIC 는 아니다 — 깨진 파일에도 "HEIC 라서
    안 된다"고 안내하면 오해를 준다. ``ftyp`` 상자(바이트 4~8)가 있고, 주
    브랜드(8~12)나 호환 브랜드 목록(16 바이트부터 4 바이트씩, 상자 크기 안)
    에 HEIF 계열 브랜드가 있으면 True. 읽지 못하거나(없는 파일 등) 형식이
    안 맞으면 예외 없이 False.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read(4096)
    except OSError:
        return False
    if len(data) < 12 or data[4:8] != b"ftyp":
        return False
    box_size = int.from_bytes(data[0:4], "big")
    if box_size <= 0 or box_size > len(data):
        box_size = len(data)  # 상자 크기가 이상하면 읽은 만큼으로 제한한다
    if data[8:12] in _HEIF_BRANDS:
        return True
    offset = 16
    while offset + 4 <= box_size:
        if data[offset:offset + 4] in _HEIF_BRANDS:
            return True
        offset += 4
    return False


def _is_api_ready(photo: Path) -> bool:
    """이미지 API 가 그대로 받아주는 포맷인지 내용으로 확인한다.

    확장자가 아니라 실제 포맷을 본다. 아이폰에서 내보낸 사진은 이름만
    ``.jpg`` 이고 내용은 HEIC 인 경우가 있다.
    """
    try:
        with Image.open(photo) as image:
            return image.format in API_IMAGE_FORMATS
    except Exception:
        return False


def _rewrite_as_jpeg(photo: Path, destination: Path) -> None:
    """macOS 이미지 디코더를 빌려 HEIC 등을 JPEG 로 옮긴다.

    Pillow 는 HEIC 를 열지 못하는데 아이폰 사진은 기본이 HEIC 다. macOS 는
    ImageIO 로 이미 읽을 수 있으므로, 새 의존성을 더하지 않고 AppKit 을
    가져다 쓴다. ``brain._trash_via_foundation`` 과 같은 지연 import 방식.
    """
    if sys.platform != "darwin":
        # 윈도우엔 HEIC 를 풀어 줄 OS 해독기가 없다. 진짜 HEIC 인지 그냥 깨진
        # 파일인지에 따라 다른 안내를 낸다 — 둘 다 macOS 는 언급하지 않는다.
        if looks_like_heic(photo):
            raise ThemeGenerationError(
                "HEIC photos can't be used here. Save the photo as JPEG "
                "and try again."
            )
        raise ThemeGenerationError(
            f"Could not read the photo: {photo.name}. "
            "Use a PNG, JPEG, or WebP file."
        )

    from AppKit import (
        NSBitmapImageFileTypeJPEG,
        NSBitmapImageRep,
        NSImage,
        NSImageCompressionFactor,
    )

    image = NSImage.alloc().initWithContentsOfFile_(str(photo))
    if image is None:
        raise ThemeGenerationError(
            f"Could not read the photo: {photo.name}. "
            "Try a PNG, JPEG, or WebP file."
        )
    representation = NSBitmapImageRep.imageRepWithData_(image.TIFFRepresentation())
    data = None
    if representation is not None:
        data = representation.representationUsingType_properties_(
            NSBitmapImageFileTypeJPEG, {NSImageCompressionFactor: 0.9}
        )
    if not data:
        raise ThemeGenerationError(
            f"Could not convert the photo: {photo.name}. "
            "Try a PNG, JPEG, or WebP file."
        )
    destination.write_bytes(bytes(data))


@contextlib.contextmanager
def api_ready_photo(photo: Path):
    """업로드에 쓸 경로를 넘긴다. 필요할 때만 변환본을 만든다.

    이미 지원 포맷이면 원본을 그대로 올려 재인코딩 손실을 피한다.
    """
    if _is_api_ready(photo):
        yield photo
        return

    with tempfile.TemporaryDirectory(prefix="memory-cat-photo-") as temp_dir:
        converted = Path(temp_dir) / f"{photo.stem or 'photo'}.jpg"
        _rewrite_as_jpeg(photo, converted)
        yield converted


def generate_sheet(photo_path, retry_prompt=False) -> Image.Image:
    """Generate one horizontal pet sprite sheet from ``photo_path``."""
    photo = Path(photo_path).expanduser()
    if not photo.is_file():
        raise ThemeGenerationError(f"Pet photo not found: {photo}")

    # 메모장이 BOM·UTF-16 으로 저장한 .env 도 읽는 공용 루프. brain._load_api_key
    # 와 중복을 없애려고 brain 쪽에 하나만 둔다(순환 import 없음).
    load_dotenv_candidates()
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ThemeGenerationError(
            "OPENAI_API_KEY is missing; add it to "
            f"{apppaths.user_data_dir() / '.env'}."
        )

    prompt = SHEET_PROMPT
    if retry_prompt:
        prompt = f"{prompt}\n{RETRY_PROMPT}"

    try:
        client = OpenAI(api_key=api_key, timeout=180.0, max_retries=1)
        with api_ready_photo(photo) as upload, upload.open("rb") as photo_file:
            response = client.images.edit(
                model=MODEL,
                image=photo_file,
                prompt=prompt,
                size=IMAGE_SIZE,
                quality=_GENERATION_QUALITY.get(),
                background=BACKGROUND,
                output_format=OUTPUT_FORMAT,
            )
        data = response.data or []
        encoded = data[0].b64_json if data else None
        if not encoded:
            raise ValueError("the API returned no image data")
        image_bytes = base64.b64decode(encoded, validate=True)
        with Image.open(BytesIO(image_bytes)) as image:
            return image.copy()
    except ThemeGenerationError:
        raise
    except Exception as exc:
        raise ThemeGenerationError(
            f"OpenAI image generation failed: {_one_line(exc)}"
        ) from exc


def _theme_target(theme_name: str) -> Path:
    name = str(theme_name).strip()
    if not name or name in {".", ".."} or Path(name).name != name:
        raise ThemeGenerationError(
            "Theme name must be one folder name without path separators."
        )
    target = FRAMES_DIR / name
    if target.is_symlink():
        raise ThemeGenerationError(
            f"Theme folder cannot be a symbolic link: {target}"
        )
    if target.exists():
        unexpected = [
            item
            for item in target.iterdir()
            if not (
                item.is_file()
                and item.name.startswith("_raw")
                and item.suffix.lower() == ".png"
            )
        ]
        if unexpected:
            raise ThemeGenerationError(
                f"Theme already exists and will not be overwritten: {target}"
            )
    return target


def _prepare_stages(sheet: Image.Image):
    shapes = transparent_stages(sheet)
    if shapes is not None:
        return (
            [columns for columns, _ in shapes],
            [fit_square(crop) for _, crop in shapes],
        )

    # 투명으로 요청해도 흰 배경 그림이 오면 전처럼 흰색을 지워 나눈다.
    with tempfile.TemporaryDirectory(prefix="memory-cat-sheet-") as temp_dir:
        sheet_path = Path(temp_dir) / "sheet.png"
        sheet.save(sheet_path, format="PNG")
        full, alpha = cut_background(sheet_path)
        detected = segments(alpha)

    stages = []
    for x0, x1 in detected:
        bounds = Image.fromarray(alpha[:, x0:x1]).getbbox()
        if bounds is None:
            continue
        _, y0, _, y1 = bounds
        stages.append(fit_square(full.crop((x0, y0, x1, y1))))
    return detected, stages


def _publish_theme(target: Path, sheet: Image.Image, stages) -> None:
    FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    staging_root = FRAMES_DIR / ".building"
    staging_root.mkdir(exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f"{target.name}-", dir=staging_root)
    )
    try:
        save_theme_frames(stages, staging)
        sheet.save(staging / "_raw.png", format="PNG")

        if target.exists():
            for previous in target.iterdir():
                destination = staging / previous.name
                if destination.exists():
                    destination = staging / f"_previous_{previous.name.lstrip('_')}"
                os.replace(previous, destination)
            target.rmdir()
        os.replace(staging, target)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
        try:
            staging_root.rmdir()
        except OSError:
            pass


def _save_failed_raws(target: Path, attempts) -> None:
    target.mkdir(parents=True, exist_ok=True)
    if len(attempts) > 1:
        attempts[0].save(target / "_raw_attempt1.png", format="PNG")
    attempts[-1].save(target / "_raw.png", format="PNG")


def build_theme(photo_path, theme_name, quality=DEFAULT_QUALITY) -> dict:
    """Generate, validate, and publish one complete custom pet theme."""
    if quality not in QUALITY_CHOICES:
        raise ThemeGenerationError(
            f"Invalid quality '{quality}'; choose low, medium, or high."
        )
    target = _theme_target(theme_name)
    attempts = []
    detected_counts = []
    quality_token = _GENERATION_QUALITY.set(quality)
    try:
        for retry_prompt in (False, True):
            sheet = generate_sheet(photo_path, retry_prompt=retry_prompt)
            attempts.append(sheet)
            detected, stages = _prepare_stages(sheet)
            detected_count = len(detected)
            detected_counts.append(detected_count)
            if MIN_DETECTED_STAGES <= detected_count <= MAX_DETECTED_STAGES:
                _publish_theme(target, sheet, stages)
                return {
                    "detected_stages": detected_count,
                    "output_path": str(target),
                }
    finally:
        _GENERATION_QUALITY.reset(quality_token)

    _save_failed_raws(target, attempts)
    counts = ", ".join(str(count) for count in detected_counts)
    raise ThemeGenerationError(
        "Sprite segmentation failed after one retry: "
        f"detected {counts} stage(s), expected {_expected_stages()}. "
        f"Raw image(s) were saved in {target}."
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate a 40-frame Memory Cat theme from one pet photo."
    )
    parser.add_argument("photo_path", help="Path to one cat or dog photo")
    parser.add_argument("theme_name", help="New theme folder name")
    parser.add_argument(
        "--quality",
        choices=QUALITY_CHOICES,
        default=DEFAULT_QUALITY,
        help="GPT Image quality (default: medium)",
    )
    args = parser.parse_args(argv)

    try:
        result = build_theme(args.photo_path, args.theme_name, args.quality)
    except (ThemeGenerationError, OSError, ValueError) as exc:
        print(f"Error: {_one_line(exc)}", file=sys.stderr)
        return 1

    print(
        f"Created theme '{args.theme_name}' with "
        f"{result['detected_stages']} detected stages: {result['output_path']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
