#!/usr/bin/env python3
"""Phase 3: 並列画像生成エージェント（マルチプロバイダ対応）

asyncio + Semaphore で同時 N 枚を並列生成する。
プロバイダは 2 種類から選択可:
  - "nanobanana": Google Gemini Flash Image（高速・安価・16:9 自然）
  - "gpt-image":  OpenAI gpt-image-2.5 Flare（既定。高品質・テキスト精度高）
種類が「地図」で map_spec がある項目は、画像AIを使わず map_renderer で実データから描く。

両 SDK は同期 API なので loop.run_in_executor で thread pool に委譲する。
"""

import asyncio
import base64
import functools
import logging
import os
import re
import tempfile
import time
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional

# Gemini SDK
from google import genai
from google.genai import types

# Pillow（クロップ用）
from PIL import Image
import image_errors
from job_control import JobCancelled, check_cancel, wait_or_cancel
from image_resources import IMAGE_TASK_LIMIT, SaveFailed, limited_image_task, edit_pixels, release_unused_memory
from safe_images import open_image
from photo_frame import frame_box
import photo_mark


# ===== モデル設定 =====
# 2026-12-09 社長指示: Google の画像生成は Nano Banana 3（12/8 公開の最新）を使う（10/7〜12/8 は 2.1）。
DEFAULT_GEMINI_MODEL = "gemini-nano-banana-3"
# 以前の既定・終了予定のモデル。Render の GEMINI_IMAGE_MODEL に残っていても既定へ読み替える。
LEGACY_GEMINI_IMAGE_MODELS = {
    "gemini-3.1-flash-image-preview", "gemini-3.1-flash-image", "gemini-2.5-flash-image",
    "gemini-3-pro-image-preview", "gemini-3-pro-image",
    "gemini-nano-banana-2.1",  # 10/7〜12/8 の既定
}
# 2026-11-05: 通常生成は2.6 Flare、手直しは2.6 Sunburst。
DEFAULT_OPENAI_MODEL = "gpt-image-2.6-flare"
# UI で選べる OpenAI 画像モデル（順序=表示順）。
OPENAI_IMAGE_MODEL_CHOICES = [
    ("gpt-image-2.6-flare", "GPT Image 2.6 Flare（標準・速度重視）"),
    ("gpt-image-2.6-sunburst", "GPT Image 2.6 Sunburst（細かな編集重視）"),
    ("gpt-image-2.5-flare", "GPT Image 2.5 Flare（従来・比較用）"),
    ("gpt-image-2.5-sunburst", "GPT Image 2.5 Sunburst（従来・比較用）"),
    ("gpt-image-2", "gpt-image-2（従来）"),
]
VALID_OPENAI_IMAGE_MODELS = {m for m, _ in OPENAI_IMAGE_MODEL_CHOICES}
# 1枚ずつの手直し（文字消し・指示直し）は、編集の精度を重視した Sunburst を既定にする。
DEFAULT_EDIT_MODEL = "gpt-image-2.6-sunburst"
# 背景は必ず不透明で描かせる（2026-12-22）。指定しないと画像AIが選び、透明で返った画像の透明を外した所が
# 黒くなることがある（素材スタジオのカラクリの図解で起きた）。
OPENAI_BACKGROUND = "opaque"
CONFIGURED_OPENAI_MODEL_UPGRADES = {
    "gpt-image-2": DEFAULT_OPENAI_MODEL,
    "gpt-image-2.5-flare": DEFAULT_OPENAI_MODEL,
    "gpt-image-2.5-sunburst": DEFAULT_EDIT_MODEL,
}


def resolve_edit_model() -> str:
    env = os.environ.get("ZUKAI_EDIT_MODEL", "").strip()
    env = CONFIGURED_OPENAI_MODEL_UPGRADES.get(env, env)
    return env if env in VALID_OPENAI_IMAGE_MODELS else DEFAULT_EDIT_MODEL


def resolve_gemini_image_model(model: str | None) -> str:
    """空・旧モデル名なら既定（Nano Banana 3）を返す。"""
    model = (model or "").strip()
    return DEFAULT_GEMINI_MODEL if not model or model in LEGACY_GEMINI_IMAGE_MODELS else model


def resolve_openai_image_model(*candidates) -> str:
    """候補から最初の有効なモデルIDを返す。無ければ環境変数 OPENAI_IMAGE_MODEL → 既定。"""
    for c in candidates:
        c = (c or "").strip() if isinstance(c, str) else ""
        if c in VALID_OPENAI_IMAGE_MODELS:
            return c
    env = os.environ.get("OPENAI_IMAGE_MODEL", "").strip()
    env = CONFIGURED_OPENAI_MODEL_UPGRADES.get(env, env)
    return env if env in VALID_OPENAI_IMAGE_MODELS else DEFAULT_OPENAI_MODEL


DEFAULT_CONCURRENCY = IMAGE_TASK_LIMIT
MAX_RETRIES = 3
REDO_WAIT = 20   # 秒。最後の描き直しの前に、混み合いが引くのを待つ
REDO_FLOOR = 6   # この枚数か全体の4分の1を超えて失敗していたら、画像AI側の不調とみて描き直さない


def _gave_up(err: str, model_name: str) -> str:
    """待っても直らない失敗なら、記録に残す文（呼び出し側は頼み直さない）。一時的な失敗なら空。

    混雑（429）を先に見る。以前は文の中に「rate」「limit」があるだけで混雑とみなし、料金の上限や
    「failed to generate image」でも30秒ずつ待っていた（2026-12-24）。
    """
    if image_errors.quota(err):
        return f"insufficient_quota: {err[:120]}"
    if image_errors.busy(err):
        return ""
    if re.search(r"safety|policy|moderation|prohibited_content|blocked", err, re.I):
        return f"content policy blocked: {err[:120]}"
    if re.search(r"\b404\b|not.?found|does not exist", err, re.I):
        return f"model not available: {model_name} ({err[:80]})"
    if re.search(r"\b401\b|invalid api key|incorrect api key|api key not valid", err, re.I):
        return f"invalid API key: {err[:80]}"
    return ""


def _retry_delay(err: str, attempt: int, attempts: int, busy_seconds: int = 30) -> int:
    """次に頼むまでの秒数。最後の試行の後は待たない（頼み直さないのに、画像の枠を最長90秒ふさいでいた）。"""
    if attempt + 1 >= attempts:
        return 0
    return busy_seconds * (attempt + 1) if image_errors.busy(err) else 3 + 2 * attempt

# 出力アスペクト比（16:9 に統一）
TARGET_RATIO = 16 / 9
PHOTO_SIZE = "1536x864"
# prompter.BRIEF_MARK と同じ印。この印で始まる指示は完成形で、実写風でなくても 16:9 のまま描く（左右に余白を足さない）
BRIEF_MARK = "FINAL PICTURE BRIEF"


def _detect_background_color(img: "Image.Image") -> tuple:
    """画像の四隅から背景色を推定する（最頻色）。図解の余白色になじませる用。"""
    w, h = img.size
    points = [
        (1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2),
        (w // 2, 1), (w // 2, h - 2), (1, h // 2), (w - 2, h // 2),
    ]
    samples = []
    px = img.load()
    for x, y in points:
        try:
            c = px[x, y]
            if isinstance(c, int):
                c = (c, c, c)
            samples.append(c[:3])
        except Exception:
            pass
    if not samples:
        return (255, 255, 255)
    from collections import Counter
    return Counter(samples).most_common(1)[0][0]


def _save_png(image: "Image.Image", output_path: Path, *, photo: bool = False) -> None:
    """書き込み中の画像が途中ZIPやプレビューに入らないよう、完成後に公開する。実写風（photo）には「イメージ」の印を入れる。"""
    image.load()  # 途中で切れた絵の読み取りの失敗を、保存の失敗（SaveFailed）と取り違えない
    temp_path = marked = None
    try:
        if photo:  # 印を入れられない時も、保存の失敗と同じに扱う（頼み直しても直らない）
            image = marked = photo_mark.stamp(image)
        with tempfile.NamedTemporaryFile(dir=output_path.parent, prefix=f".{output_path.name}.",
                                         suffix=".tmp", delete=False) as temp:
            temp_path = Path(temp.name)
        image.save(temp_path, format="PNG")
        os.replace(temp_path, output_path)
    except OSError as exc:
        raise SaveFailed.of(exc) from exc
    finally:
        if marked is not None:
            marked.close()
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _save_as_16_9(image_bytes: bytes, output_path: Path, full_photo: bool = False) -> None:
    """実写風は中央の16:9を使い、「イメージ」の印を入れる。ほかはラベル等が欠けないよう従来どおり余白で合わせる。"""
    # Close native pixel buffers immediately, including on save failures.
    with BytesIO(image_bytes) as buffer, closing(open_image(buffer)) as source:
        converted = source.convert("RGB") if source.mode not in ("RGB", "RGBA") else None
        img = converted if converted is not None else source
        try:
            w, h = img.size
            if full_photo:
                with closing(img.crop(frame_box(w, h))) as photo:
                    _save_png(photo, output_path, photo=True)
                return
            current = w / h if h else 1.0
            if abs(current - TARGET_RATIO) < 0.01:
                _save_png(img, output_path)
                return
            bg = _detect_background_color(img)
            if current > TARGET_RATIO:
                canvas_w, canvas_h = w, int(round(w / TARGET_RATIO))
            else:
                canvas_w, canvas_h = int(round(h * TARGET_RATIO)), h
            with closing(Image.new("RGB", (canvas_w, canvas_h), bg)) as canvas:
                offset = ((canvas_w - w) // 2, (canvas_h - h) // 2)
                canvas.paste(img, offset, img if img.mode == "RGBA" else None)
                _save_png(canvas, output_path)
        finally:
            if converted is not None:
                converted.close()

# プロバイダ識別子
PROVIDER_NANOBANANA = "nanobanana"
PROVIDER_GPT_IMAGE = "gpt-image"
VALID_PROVIDERS = (PROVIDER_NANOBANANA, PROVIDER_GPT_IMAGE)


def _build_full_prompt(
    user_prompt: str,
    prompt_type: str = "illustration",
    allowed_terms: Optional[list] = None,
    no_text: bool = False,
) -> str:
    """画像生成用のシステム接頭辞を付与

    allowed_terms には「画像内に入れて良い日本語の語句」のホワイトリストを渡す。
    リストに無い文字・ラベル・数値はすべて画像から除外するよう AI に厳格指示する。
    設計の段で組み立て終えた指示（prompter.BRIEF_MARK で始まる文）は、決まりの文を足さずにそのまま渡す。
    """
    if user_prompt.startswith("FINAL PICTURE BRIEF"):
        return user_prompt
    style_hints = {
        "illustration": (
            "Style: choose the most fitting illustration style for the content "
            "(watercolor, flat, line art, paper-cut, 3D rendered, comic, or minimal). "
        ),
        "realphoto": (
            "Style: PHOTOREALISTIC photograph, documentary / photojournalism quality. "
            "Looks like a real photo taken with a professional camera: natural lighting, "
            "realistic textures, depth of field, true-to-life colors. "
            "Cinematic composition suitable for a documentary video. "
            "Depict the actual physical scene (city, building, facility, infrastructure, "
            "event, war scene, or people's daily life) realistically. "
            "NOT an illustration, NOT a cartoon, NOT a flat graphic — a real photograph. "
        ),
        "map": (
            "Style: aerial photograph / satellite imagery style map. "
            "Show geographical features clearly. "
        ),
        "diagram": (
            "Style: clean conceptual diagram with arrows and 3-5 boxes. "
            "Minimal lines, clear structure, easy to understand at a glance. "
            "BACKGROUND (CRITICAL): plain solid light background (white or a single very light color). "
            "NO scenery, NO cityscape, NO landscape, NO photos or illustrated backdrops behind the diagram. "
        ),
        "chart": (
            "Style: clean chart (bar / pie / line graph) with 3-5 data elements. "
            "BACKGROUND (CRITICAL): plain solid light background (white or a single very light color). "
            "NO scenery, NO cityscape, NO landscape, NO photos or illustrated backdrops behind the chart. "
        ),
    }
    style = style_hints.get(prompt_type, style_hints["illustration"])

    # 画像内テキストのホワイトリスト指示（最重要）
    terms = [t for t in (allowed_terms or []) if isinstance(t, str) and t.strip()]
    if no_text:
        # 文字なし版（テロップ用）: allowed_terms や実写風の看板ルールより優先して全文字を禁止
        text_policy = (
            "*** TEXT POLICY (CRITICAL — TELOP MODE: ABSOLUTELY NO TEXT) ***\n"
            "- This image must contain NO readable text of ANY kind, in ANY language:\n"
            "  no labels, numbers, captions, titles, annotations, or watermarks.\n"
            "- Do NOT render the allowed terms either — text is fully disabled for this job.\n"
            "- For realistic photos: avoid signage-heavy compositions; any incidental signage,\n"
            "  billboards, or street signs must be too small, angled, or blurred to read (illegible).\n"
        )
    elif prompt_type == "realphoto":
        # 実写写真は「現地のリアルな看板・標識」が映える。日本語ラベルは載せない。
        text_policy = (
            "*** TEXT POLICY for a REALISTIC PHOTO (CRITICAL) ***\n"
            "- Do NOT add Japanese text, informational labels, captions, titles, or annotations.\n"
            "- Any signage, shop signs, street signs, billboards, or text that naturally appears "
            "in the scene MUST be in the LOCAL LANGUAGE of the depicted real-world location "
            "(e.g., Russian / Cyrillic for a scene in Russia or the USSR; the local language "
            "for other countries). NEVER use Japanese on signs in a foreign scene.\n"
            "- Keep such incidental text minimal and natural, like in a real documentary photo.\n"
        )
    elif terms:
        terms_str = ", ".join(terms)
        text_policy = (
            "*** TEXT POLICY (CRITICAL — VIOLATION IS UNACCEPTABLE) ***\n"
            f"- The ONLY Japanese text/labels/numbers allowed in this image are EXACTLY these: {terms_str}\n"
            "- DO NOT invent or add ANY other text, labels, place names, numbers, captions, or annotations.\n"
            "- DO NOT translate or paraphrase the allowed terms; render them character-for-character.\n"
            "- DO NOT include English text of any kind.\n"
            "- If unsure whether a piece of text is in the allowed list, OMIT it.\n"
            "- DO NOT add any title text or heading at the top of the image.\n"
        )
    else:
        text_policy = (
            "*** TEXT POLICY (CRITICAL) ***\n"
            "- NO text in this image. Purely visual representation only.\n"
            "- DO NOT add any labels, numbers, place names, captions, or annotations.\n"
            "- DO NOT include any Japanese or English text.\n"
            "- DO NOT add any title text or heading.\n"
        )

    composition = (
        "- COMPOSITION: Fill the entire 16:9 frame edge to edge with one continuous photograph. "
        "Extend the actual scenery to all four edges. No side bars, letterboxing, frames or blank margins.\n"
        "  Keep faces, hands and key objects within the central 80% of the picture.\n"
    ) if prompt_type == "realphoto" else (
        "- COMPOSITION (CRITICAL): The ENTIRE subject/diagram/figure MUST be fully visible inside the frame.\n"
        "  Keep a generous safe margin (at least 10% padding) around all edges, especially top and bottom.\n"
        "  Do NOT let any part of the figure, text, icon, or chart touch or extend beyond the edges.\n"
        "  Zoom out / use a wider view so nothing is cropped or cut off.\n"
        "- Center the main content with comfortable empty space around it.\n"
    )
    common = (
        "OTHER REQUIREMENTS:\n"
        "- 16:9 landscape aspect ratio for video presentation (WIDE, not square, not tall).\n"
        f"{composition}"
        "- Simple, clear, professional. Avoid clutter.\n"
    )
    return f"{style}\n{text_policy}{common}\nContent to visualize:\n{user_prompt}"


# ===== Gemini (nanobanana) =====
@limited_image_task
def _sync_generate_image_gemini(
    client: genai.Client,
    full_prompt: str,
    output_path: Path,
    model_name: str = DEFAULT_GEMINI_MODEL,
    cancel_check=None,
    full_photo: bool = False,
    attempts: int = MAX_RETRIES,
) -> tuple:
    """1 枚の画像を同期生成（Gemini）"""
    last_error = ""
    for attempt in range(attempts):
        check_cancel(cancel_check)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=full_prompt,
                config=types.GenerateContentConfig(
                    response_modalities=["TEXT", "IMAGE"],
                    image_config=(types.ImageConfig(aspect_ratio="16:9")
                                  if full_photo or full_prompt.startswith(BRIEF_MARK) else None),
                ),
            )

            parts_iter = []
            if hasattr(response, "parts") and response.parts:
                parts_iter = response.parts
            elif hasattr(response, "candidates") and response.candidates:
                cand = response.candidates[0]
                if cand.content and cand.content.parts:
                    parts_iter = cand.content.parts

            for part in parts_iter:
                inline = getattr(part, "inline_data", None)
                if inline and inline.mime_type and inline.mime_type.startswith("image/"):
                    img_data = inline.data
                    if isinstance(img_data, str):
                        img_data = base64.b64decode(img_data)
                    _save_as_16_9(img_data, output_path, full_photo)
                    return True, ""

            last_error = "no image in response"
            for part in parts_iter:
                txt = getattr(part, "text", None)
                if txt:
                    last_error = f"text only: {txt[:120]}"
                    break

        except SaveFailed:
            raise  # 届いた絵を保存できない。頼み直しても同じ
        except Exception as e:
            err = str(e)
            last_error = err[:200]
            lasting = _gave_up(err, model_name)
            if lasting:
                return False, lasting
            wait_or_cancel(_retry_delay(err, attempt, attempts), cancel_check)

    return False, last_error or "max retries exceeded"


# ===== OpenAI (gpt-image-2) =====
@limited_image_task
def _sync_generate_image_openai(
    client,  # openai.OpenAI
    full_prompt: str,
    output_path: Path,
    model_name: str = DEFAULT_OPENAI_MODEL,
    size: str = "1536x1024",
    quality: str = "medium",  # low / medium / high
    cancel_check=None,
    full_photo: bool = False,
    attempts: int = MAX_RETRIES,
) -> tuple:
    """1 枚の画像を同期生成（OpenAI gpt-image-2）"""
    last_error = ""
    for attempt in range(attempts):
        check_cancel(cancel_check)
        try:
            response = client.images.generate(
                model=model_name,
                prompt=full_prompt,
                n=1,
                size=size,
                quality=quality,
                background=OPENAI_BACKGROUND,
            )

            if not response or not response.data:
                last_error = "no data in response"
                continue

            datum = response.data[0]
            # 新 API: b64_json で base64 が返る
            b64 = getattr(datum, "b64_json", None)
            url = getattr(datum, "url", None)

            if b64:
                img_data = base64.b64decode(b64)
                _save_as_16_9(img_data, output_path, full_photo)
                return True, ""
            elif url:
                # URL なら fetch
                import urllib.request
                with urllib.request.urlopen(url, timeout=60) as r:
                    _save_as_16_9(r.read(), output_path, full_photo)
                return True, ""
            else:
                last_error = "neither b64_json nor url in response"

        except SaveFailed:
            raise  # 届いた絵を保存できない。頼み直しても同じ
        except Exception as e:
            err = str(e)
            last_error = err[:200]
            err_lower = err.lower()
            lasting = _gave_up(err, model_name)
            if lasting:
                return False, lasting
            # サイズを拒否された時だけ、同じモデルの従来サイズで再試行。画像処理枠は取り直さない。
            if (size == PHOTO_SIZE and "size" in err_lower
                    and any(s in err_lower for s in ("invalid", "unsupported", "not supported", "must be"))):
                size = "1536x1024"
                continue
            wait_or_cancel(_retry_delay(err, attempt, attempts), cancel_check)

    return False, last_error or "max retries exceeded"


# ===== OpenAI 画像編集（1枚ずつの手直し） =====
EDIT_SIZE = (1536, 1024)  # gpt-image の横長サイズ（3:2）


def _pad_to_ratio(img: "Image.Image", ratio: float) -> tuple:
    """16:9 の画像を上下（または左右）の余白で ratio に広げる。戻り値は (canvas, box)。

    box は元画像が置かれた範囲で、編集結果をこの範囲に切り戻すと元の構図に揃う。
    """
    w, h = img.size
    with closing(img.convert("RGB")) as rgb:
        bg = _detect_background_color(rgb)
        if w / h > ratio:
            canvas_w, canvas_h = w, int(round(w / ratio))
        else:
            canvas_w, canvas_h = int(round(h * ratio)), h
        canvas = Image.new("RGB", (canvas_w, canvas_h), bg)
        left, top = (canvas_w - w) // 2, (canvas_h - h) // 2
        try:
            canvas.paste(rgb, (left, top))
        except BaseException:
            canvas.close()
            raise
    return canvas, (left, top, left + w, top + h)


@edit_pixels
def _prepare_edit_image(source_path):
    """Close the native pixel buffers before waiting for the remote API.

    「イメージ」の印は外して渡す（画像AIに描き写させない）。戻り値の最後は、印が入っていたか。
    """
    with closing(open_image(source_path)) as src, photo_mark.unmarked(src) as plain:
        canvas, box = _pad_to_ratio(plain, EDIT_SIZE[0] / EDIT_SIZE[1])
        marked = plain is not src
    with closing(canvas):
        canvas_size = canvas.size
        with closing(canvas.resize(EDIT_SIZE, Image.LANCZOS)) as sent, BytesIO() as buffer:
            sent.save(buffer, format="PNG")
            upload = buffer.getvalue()
    return upload, canvas_size, box, marked


@edit_pixels
def _save_edit_response(response, canvas_size, box, output_path, photo):
    """Read one response only after a pixel slot is available."""
    result = response.parse()
    datum = result.data[0] if result and result.data else None
    b64 = getattr(datum, "b64_json", None) if datum else None
    if not b64:
        return False
    with BytesIO(base64.b64decode(b64)) as decoded, closing(open_image(decoded)) as source:
        with closing(source.convert("RGB")) as rgb, closing(rgb.resize(canvas_size, Image.LANCZOS)) as resized:
            with closing(resized.crop(box)) as edited:
                _save_png(edited, output_path, photo=photo)
    return True


@limited_image_task
def _sync_edit_image_openai(client, source_path: Path, instruction: str, output_path: Path,
                            model_name: str = DEFAULT_EDIT_MODEL, quality: str = "medium", on_start=None,
                            photo: bool = False) -> tuple:
    """元画像を OpenAI の画像編集で直し、元と同じ範囲・大きさで別ファイルに保存する。photo は実写風か。"""
    if on_start:
        on_start()  # The shared image slot has been acquired by the decorator.
    upload, canvas_size, box, marked = _prepare_edit_image(source_path)
    last_error = ""
    for attempt in range(MAX_RETRIES):
        response = None
        delay = _retry_delay("", attempt, MAX_RETRIES)
        try:
            with client.images.with_streaming_response.edit(
                model=model_name,
                image=("image.png", upload, "image/png"),
                prompt=instruction,
                size=f"{EDIT_SIZE[0]}x{EDIT_SIZE[1]}",
                quality=quality,
                n=1,
                background=OPENAI_BACKGROUND,
            ) as response:
                if not _save_edit_response(response, canvas_size, box, output_path, photo or marked):
                    last_error = "no image in response"
                    continue
            return True, ""
        except SaveFailed as e:
            return False, str(e)  # 届いた絵を保存できない。頼み直しても同じ
        except Exception as e:
            err = str(e)
            last_error = err[:200]
            lasting = _gave_up(err, model_name)
            if lasting:
                return False, lasting
            delay = _retry_delay(err, attempt, MAX_RETRIES, busy_seconds=20)
        finally:
            response = None
            release_unused_memory()
        # Leave the exception scope before sleeping: a traceback can itself
        # retain a failed response and its image buffers during retry waits.
        time.sleep(delay)
    return False, last_error or "max retries exceeded"


FALLBACK_NOTE = "AIの設計が返らなかったため、抜粋だけの簡単な指示で描いた絵です。内容を確かめ、合わない時は作り直してください。"


def image_filename(index: int, variant: str = "") -> str:
    """1案なら従来の diagram_004.png、複数案なら diagram_004_a.png。"""
    return f"diagram_{index:03d}_{variant}.png" if variant else f"diagram_{index:03d}.png"


# ===== 並列ジェネレータ =====
class ParallelImageGenerator:
    """asyncio + Semaphore による並列画像生成器（マルチプロバイダ）"""

    def __init__(
        self,
        provider: str,
        gemini_api_key: Optional[str] = None,
        openai_api_key: Optional[str] = None,
        gemini_model: Optional[str] = None,
        openai_model: Optional[str] = None,
        openai_quality: str = "medium",
        openai_size: str = "1536x1024",
        concurrency: int = DEFAULT_CONCURRENCY,
        progress_callback: Optional[Callable[[dict], None]] = None,
        cancel_check=None,
        skip_existing=False,
        initialize_ai=True,
        attempts=MAX_RETRIES,
    ):
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"unknown provider: {provider} (valid: {VALID_PROVIDERS})")
        self.provider = provider
        self.openai_quality = openai_quality
        self.openai_size = openai_size
        self.cancel_check = cancel_check
        self.skip_existing = skip_existing
        self.attempts = attempts
        self._save_failed = None  # 保存先に書けなくなったら、残りは頼まない

        # クライアント初期化（必要な分だけ）
        self.gemini_client = None
        self.openai_client = None
        self.gemini_model = resolve_gemini_image_model(gemini_model)
        self.openai_model = openai_model or DEFAULT_OPENAI_MODEL

        if initialize_ai and provider == PROVIDER_NANOBANANA:
            if not gemini_api_key:
                raise RuntimeError("nanobanana を使うには GEMINI_API_KEY が必要です")
            self.gemini_client = genai.Client(api_key=gemini_api_key, http_options=types.HttpOptions(
                timeout=180000, retry_options=types.HttpRetryOptions(attempts=1)))
        elif initialize_ai and provider == PROVIDER_GPT_IMAGE:
            if not openai_api_key:
                raise RuntimeError("gpt-image を使うには OPENAI_API_KEY が必要です")
            import openai  # 遅延 import
            # Our retry loop checks cancellation; disable hidden SDK retries.
            self.openai_client = openai.OpenAI(api_key=openai_api_key, timeout=180, max_retries=0)

        self.concurrency = max(1, min(concurrency, IMAGE_TASK_LIMIT))
        self.progress_callback = progress_callback or (lambda info: None)
        # Lock は async 関数内で生成する（Python 3.9 対策）
        self._counter_lock: Optional[asyncio.Lock] = None
        self._completed = 0
        self._failed = 0
        self._total = 0

    def _dispatch_sync_generate(self, full_prompt: str, output_path: Path, *, full_photo=False) -> tuple:
        """provider に応じた同期生成関数を呼び分ける"""
        if self.provider == PROVIDER_NANOBANANA:
            return _sync_generate_image_gemini(
                self.gemini_client, full_prompt, output_path, self.gemini_model, self.cancel_check,
                full_photo=full_photo,
                attempts=self.attempts,
            )
        else:  # gpt-image
            return _sync_generate_image_openai(
                self.openai_client, full_prompt, output_path,
                model_name=self.openai_model,
                size=PHOTO_SIZE if full_photo or full_prompt.startswith(BRIEF_MARK) else self.openai_size,
                quality=self.openai_quality,
                cancel_check=self.cancel_check,
                full_photo=full_photo,
                attempts=self.attempts,
            )

    async def _generate_one(
        self,
        prompt_entry: dict,
        output_dir: Path,
        semaphore: asyncio.Semaphore,
    ) -> dict:
        """1 枚を生成（semaphore で並列度制御）"""
        idx = prompt_entry.get("index", 0)
        prompt_text = prompt_entry.get("prompt", "")
        prompt_type = prompt_entry.get("type", "illustration")
        section = prompt_entry.get("section", "")
        excerpt = prompt_entry.get("excerpt", "")
        keypoint = prompt_entry.get("keypoint", "")
        allowed_terms = prompt_entry.get("allowed_terms", [])
        no_text = bool(prompt_entry.get("no_text"))
        filename = prompt_entry.get("filename") or image_filename(idx)
        output_path = output_dir / filename
        # 候補（複数案）の情報は画面でまとめて並べるために、そのまま結果へ引き継ぐ。
        extra = {k: prompt_entry[k] for k in ("group", "variant", "variant_label", "render", "fallback")
                 if prompt_entry.get(k) not in (None, "")}
        is_map = prompt_entry.get("render") == "map"
        provider = "map-data" if is_map else self.provider
        # 設計が返らず、抜粋だけの簡単な指示で描く絵。見た目では分からないので、画面に断り書きを出す
        notes: list = [FALLBACK_NOTE] if prompt_entry.get("fallback") else []

        def left(status, error=""):
            """描かずに残した1枚。"""
            result = dict(prompt_entry, status=status, success=False, filename=None, error=error)
            self.progress_callback(result)
            return result

        async with semaphore:
            try:
                check_cancel(self.cancel_check)
            except JobCancelled:
                return left("cancelled")
            if self._save_failed:
                return left("interrupted")
            if self.skip_existing and (output_path.exists() or output_path.is_symlink()):
                if output_path.is_symlink() or not output_path.is_file():
                    raise ValueError("画像の保存先を確認できません")
                if output_path.stat().st_size > 0:
                    result = dict(prompt_entry, status="ok", success=True, filename=filename, skipped=True)
                    self.progress_callback(result)
                    return result
            self.progress_callback({
                "index": idx,
                "status": "generating",
                "section": section,
                "keypoint": keypoint,
                "excerpt": excerpt,
                "provider": provider,
                **extra,
            })

            loop = asyncio.get_running_loop()
            try:
                if is_map:
                    # 地図は画像AIを使わず、国境データから描く（形・位置を誤らない・画像代なし）。
                    import map_renderer
                    success, error, map_notes = await loop.run_in_executor(
                        None,
                        functools.partial(map_renderer.render_map_file, prompt_entry.get("map_spec") or {},
                                          output_path, excerpt=excerpt, allowed_terms=allowed_terms,
                                          no_text=no_text, cancel_check=self.cancel_check),
                    )
                    notes += map_notes
                else:
                    full_prompt = _build_full_prompt(prompt_text, prompt_type, allowed_terms=allowed_terms,
                                                     no_text=no_text)
                    dispatch = self._dispatch_sync_generate
                    if prompt_type == "realphoto":
                        dispatch = functools.partial(dispatch, full_photo=True)
                        extra["photo_frame"] = "full"
                    success, error = await loop.run_in_executor(None, dispatch, full_prompt, output_path)
            except JobCancelled:
                return left("cancelled")
            except SaveFailed as exc:
                self._save_failed = self._save_failed or exc
                return left("interrupted", str(exc)[:200])
            except Exception as e:
                success, error = False, str(e)[:200]

            async with self._counter_lock:
                if success:
                    self._completed += 1
                else:
                    self._failed += 1
                completed_now = self._completed
                failed_now = self._failed

            result = {
                "index": idx,
                "filename": filename if success else None,
                "section": section,
                "excerpt": excerpt,
                "keypoint": keypoint,
                "allowed_terms": allowed_terms,
                "type": prompt_type,
                "prompt": prompt_text,
                "provider": provider,
                "success": success,
                "error": error if not success else "",
                **extra,
            }
            if is_map:
                result["map_spec"] = prompt_entry.get("map_spec") or {}
            if notes:
                result["notes"] = notes

            self.progress_callback({
                "index": idx,
                "status": "ok" if success else "failed",
                "section": section,
                "keypoint": keypoint,
                "excerpt": excerpt,
                "filename": filename if success else None,
                "error": error if not success else "",
                "provider": provider,
                "completed_total": completed_now,
                "failed_total": failed_now,
                "grand_total": self._total,
                **extra,
                **({"notes": notes} if notes else {}),
            })

            return result

    async def generate_all(self, prompts: list, output_dir: Path) -> list:
        """全プロンプトを並列生成"""
        output_dir.mkdir(parents=True, exist_ok=True)
        self._completed = 0
        self._failed = 0
        self._total = len(prompts)

        # asyncio オブジェクトは running loop の中で生成する
        self._counter_lock = asyncio.Lock()
        semaphore = asyncio.Semaphore(self.concurrency)
        tasks = [
            self._generate_one(p, output_dir, semaphore)
            for p in prompts
        ]
        results = await asyncio.gather(*tasks, return_exceptions=False)
        if self._save_failed:
            raise SaveFailed(f"{self._save_failed} できた絵は残っています。直った後に「未生成分だけ再生成」で続きから作れます。"
                             ) from self._save_failed
        return results


def redo_brief_failures(results, prompts, draw, notice=None, cancel_check=None):
    """混雑・時間切れ・通信切れで描けなかった絵だけを、ほかが終わった後にもう1回だけ描く（2026-12-24）。

    draw(項目の一覧) は1枚1回だけ頼んで結果を返す関数。以前は一時的な失敗でも「失敗」のまま終わり、
    人が気づいて「未生成分だけ再生成」を押していた。安全の決まりで断られた絵・鍵や料金の上限は、
    描き直しても同じなので対象にしない。地図はデータから描くので、これも対象にしない。
    """
    notice = notice or (lambda text: None)
    by_no = {p.get("index"): p for p in prompts if p.get("render") != "map"}
    again = [by_no[r.get("index")] for r in results
             if not r.get("success") and r.get("index") in by_no and image_errors.brief(r.get("error"))]
    if not again:
        return results
    if len(again) > max(REDO_FLOOR, len(results) // 4):
        notice(f"描けなかった画像が {len(again)}枚と多いため、自動の描き直しは行いません（画像AI側の不調かもしれません）")
        return results
    notice(f"一時的な失敗で描けなかった {len(again)}枚を、もう1回だけ描き直します")
    try:
        wait_or_cancel(REDO_WAIT, cancel_check)
    except JobCancelled:
        return results
    redone = {r.get("index"): r for r in draw(again)}
    return [redone.get(r.get("index"), r) for r in results]


def run_parallel_generation(
    prompts: list,
    output_dir: Path,
    provider: str = PROVIDER_NANOBANANA,
    gemini_api_key: Optional[str] = None,
    openai_api_key: Optional[str] = None,
    gemini_model: Optional[str] = None,
    openai_model: Optional[str] = None,
    openai_quality: str = "medium",
    openai_size: str = "1536x1024",
    concurrency: int = DEFAULT_CONCURRENCY,
    progress_callback: Optional[Callable[[dict], None]] = None,
    cancel_check=None,
    skip_existing=False,
    attempts=MAX_RETRIES,
) -> list:
    """同期エントリポイント: pipeline から呼び出す"""
    # 環境変数からデフォルト補完
    if gemini_api_key is None:
        gemini_api_key = os.environ.get("GEMINI_API_KEY", "")
    if openai_api_key is None:
        openai_api_key = os.environ.get("OPENAI_API_KEY", "")
    if gemini_model is None:
        gemini_model = resolve_gemini_image_model(os.environ.get("GEMINI_IMAGE_MODEL"))
    if openai_model is None:
        openai_model = resolve_openai_image_model()

    generator = ParallelImageGenerator(
        provider=provider,
        gemini_api_key=gemini_api_key,
        openai_api_key=openai_api_key,
        gemini_model=gemini_model,
        openai_model=openai_model,
        openai_quality=openai_quality,
        openai_size=openai_size,
        concurrency=concurrency,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
        skip_existing=skip_existing,
        initialize_ai=any(p.get("render") != "map" for p in prompts),
        attempts=attempts,
    )
    try:
        return asyncio.run(generator.generate_all(prompts, output_dir))
    finally:
        # A job must not leave SDK connection pools waiting for garbage collection.
        for client in (generator.gemini_client, generator.openai_client):
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logging.warning("Image client cleanup failed")
