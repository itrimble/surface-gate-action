#!/usr/bin/env python3
"""Render a product trailer from a TOML spec with ffmpeg and Pillow.

One spec produces the same story at several aspect ratios, a poster for each,
and a manifest with hashes and captions. Text is drawn with Pillow because the
stock ffmpeg build here has no drawtext filter; the video work stays in ffmpeg.

    python3 scripts/render_trailer.py --spec trailer.toml
    python3 scripts/render_trailer.py --spec trailer.toml --dry-run
    python3 scripts/render_trailer.py --spec trailer.toml --format portrait
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path


LIFECYCLES = ("development", "staging", "live", "archived")
PRELAUNCH = ("development", "staging")
STORE_LINK = ("apps.apple.com", "testflight.apple.com", "gumroad.com/l/")
AVAILABILITY = ("out now", "available now", "buy now", "download now")
PRELAUNCH_COPY = re.compile(
    r"in development|coming soon|not yet available|not on the App Store|not released|work in progress", re.I
)
FORMATS = {
    "landscape": (1920, 1080),
    "portrait": (1080, 1920),
    "square": (1080, 1080),
}
FONT_CANDIDATES = (
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Futura.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
XFADE = 0.6


class TrailerError(RuntimeError):
    pass


def _pil():
    """Pillow is only needed to render; validation and planning stay stdlib."""
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageFont
    except ImportError as error:
        raise TrailerError("Pillow is required to render trailers; pip install pillow") from error
    return Image, ImageDraw, ImageFilter, ImageFont


def _text(value) -> str:
    return str(value or "").strip()


def _rgb(value: str, fallback: str) -> tuple[int, int, int]:
    raw = _text(value) or fallback
    raw = raw.lstrip("#")
    if len(raw) == 3:
        raw = "".join(char * 2 for char in raw)
    try:
        return tuple(int(raw[index:index + 2], 16) for index in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return _rgb(fallback, "#000000")


def load_spec(path: Path) -> dict:
    try:
        with path.open("rb") as handle:
            spec = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise TrailerError(f"cannot read {path}: {error}") from error
    spec["_root"] = str(path.resolve().parent)
    return spec


def _format_table(spec: dict) -> dict[str, tuple[int, int]]:
    declared = spec.get("formats") or {}
    if not declared:
        return dict(FORMATS)
    formats = {}
    for name, table in declared.items():
        width = int(table.get("width", 0))
        height = int(table.get("height", 0))
        if width <= 0 or height <= 0:
            raise TrailerError(f"format {name!r} needs positive width and height")
        formats[str(name)] = (width, height)
    return formats


def trailer_text(spec: dict) -> list[str]:
    texts = [_text(spec.get("title")), _text(spec.get("tagline"))]
    for scene in spec.get("scenes") or []:
        for key in ("title", "subtitle", "caption"):
            value = _text(scene.get(key))
            if value:
                texts.append(value)
    return [text for text in texts if text]


def validate(spec: dict) -> list[str]:
    """Return the reasons the spec cannot be rendered or published."""
    reasons = []
    project = _text(spec.get("project"))
    title = _text(spec.get("title"))
    lifecycle = _text(spec.get("lifecycle", "live")).lower()
    if not project:
        reasons.append("project is missing")
    if not title:
        reasons.append("title is missing")
    if lifecycle not in LIFECYCLES:
        reasons.append(f"unknown lifecycle {lifecycle!r}")
    scenes = spec.get("scenes") or []
    if len(scenes) < 2:
        reasons.append("a trailer needs at least two scenes")
    for index, scene in enumerate(scenes, start=1):
        kind = _text(scene.get("kind", "card"))
        duration = float(scene.get("duration", 0))
        if kind not in ("card", "clip"):
            reasons.append(f"scene {index}: unknown kind {kind!r}")
        if duration <= XFADE:
            reasons.append(f"scene {index}: duration must be longer than {XFADE}s")
        if kind == "clip" and not _text(scene.get("source")):
            reasons.append(f"scene {index}: clip needs a source")
    formats = spec.get("formats") or {}
    for name, table in formats.items():
        if name not in FORMATS and not (table.get("width") and table.get("height")):
            reasons.append(f"format {name!r}: declare width and height")
    if lifecycle in PRELAUNCH:
        texts = trailer_text(spec)
        for text in texts:
            low = text.lower()
            if any(host in low for host in STORE_LINK):
                reasons.append(f"pre-launch copy links a store: {text!r}")
            if any(claim in low for claim in AVAILABILITY):
                reasons.append(f"pre-launch copy claims availability: {text!r}")
        if not any(PRELAUNCH_COPY.search(text) for text in texts):
            reasons.append("pre-launch trailer must say the product is in development or not yet available")
    return reasons


def plan(spec: dict) -> dict:
    scenes = spec.get("scenes") or []
    durations = [float(scene.get("duration", 0)) for scene in scenes]
    total = sum(durations) - max(0, len(durations) - 1) * XFADE
    return {
        "project": _text(spec.get("project")),
        "title": _text(spec.get("title")),
        "lifecycle": _text(spec.get("lifecycle", "live")).lower(),
        "scenes": len(scenes),
        "seconds": round(total, 2),
        "formats": {name: {"width": size[0], "height": size[1]} for name, size in _format_table(spec).items()},
        "captions": list(dict.fromkeys(trailer_text(spec))),
        "problems": validate(spec),
    }


def _font_path(spec: dict) -> str:
    requested = _text(spec.get("font"))
    candidates = ([requested] if requested else []) + list(FONT_CANDIDATES)
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    raise TrailerError("no usable font found; set font in the spec")


def _load_font(path: str, size: int, bold: bool) -> ImageFont.FreeTypeFont:
    Image, ImageDraw, ImageFilter, ImageFont = _pil()
    indexes = (1, 0) if bold else (0, 1)
    for index in indexes:
        try:
            return ImageFont.truetype(path, size, index=index)
        except (OSError, ValueError):
            continue
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    Image, ImageDraw, ImageFilter, ImageFont = _pil()
    words = text.split()
    lines, current = [], ""
    for word in words:
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or [""]


def _gradient(width: int, height: int, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    Image, ImageDraw, ImageFilter, ImageFont = _pil()
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for y in range(height):
        ratio = y / max(1, height - 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * ratio) for i in range(3))
        draw.line([(0, y), (width, y)], fill=color)
    return image


def _card_image(scene: dict, spec: dict, width: int, height: int, workdir: Path, tag: str) -> Path:
    Image, ImageDraw, ImageFilter, ImageFont = _pil()
    background = _rgb(spec.get("background"), "#120E0A")
    base = _gradient(width, height, background, tuple(min(255, c + 14) for c in background))
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    accent = _rgb(spec.get("accent"), "#E9811C")
    glow_draw.ellipse(
        [int(width * 0.12), int(height * 0.18), int(width * 0.88), int(height * 0.82)],
        fill=(*accent, 38),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(24, width // 18)))
    base = Image.alpha_composite(base.convert("RGBA"), glow)

    draw = ImageDraw.Draw(base)
    font_path = _font_path(spec)
    title = _text(scene.get("title", spec.get("title")))
    subtitle = _text(scene.get("subtitle"))
    title_size = max(30, int(width * 0.062))
    title_font = _load_font(font_path, title_size, bold=True)
    title_lines = _wrap(draw, title, title_font, int(width * 0.82))
    line_height = int(title_size * 1.16)
    block_height = len(title_lines) * line_height
    top = int(height * 0.44) - block_height // 2

    draw.rectangle(
        [width // 2 - int(width * 0.045), top - int(height * 0.06),
         width // 2 + int(width * 0.045), top - int(height * 0.06) + max(3, height // 260)],
        fill=accent,
    )
    ink = _rgb(spec.get("text"), "#F5EFE6")
    for index, line in enumerate(title_lines):
        line_width = draw.textlength(line, font=title_font)
        draw.text(((width - line_width) / 2, top + index * line_height), line, font=title_font, fill=ink)

    if subtitle:
        subtitle_size = max(18, int(width * 0.024))
        subtitle_font = _load_font(font_path, subtitle_size, bold=False)
        sub_lines = _wrap(draw, subtitle, subtitle_font, int(width * 0.74))
        sub_top = top + block_height + int(title_size * 0.42)
        for index, line in enumerate(sub_lines):
            line_width = draw.textlength(line, font=subtitle_font)
            draw.text(
                ((width - line_width) / 2, sub_top + index * int(subtitle_size * 1.4)),
                line, font=subtitle_font, fill=ink,
            )

    path = workdir / f"{tag}-card.png"
    base.convert("RGB").save(path)
    return path


def _caption_image(caption: str, spec: dict, width: int, height: int, workdir: Path, tag: str) -> Path:
    Image, ImageDraw, ImageFilter, ImageFont = _pil()
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font_path = _font_path(spec)
    size = max(20, int(width * 0.029))
    font = _load_font(font_path, size, bold=False)
    lines = _wrap(draw, caption, font, int(width * 0.78))
    line_height = int(size * 1.34)
    block_height = len(lines) * line_height
    padding_x, padding_y = int(size * 0.85), int(size * 0.55)
    box_width = max(draw.textlength(line, font=font) for line in lines) + padding_x * 2
    box_height = block_height + padding_y * 2
    left = (width - box_width) / 2
    # Vertical video keeps captions above the Reels/Shorts/TikTok bottom UI.
    bottom_fraction = 0.22 if height > width * 1.5 else 0.10
    top = height - block_height - int(height * bottom_fraction) - padding_y * 2
    draw.rounded_rectangle(
        [left, top, left + box_width, top + box_height],
        radius=int(size * 0.5), fill=(8, 8, 10, 175),
    )
    ink = _rgb(spec.get("text"), "#F5EFE6")
    for index, line in enumerate(lines):
        line_width = draw.textlength(line, font=font)
        draw.text(
            ((width - line_width) / 2, top + padding_y + index * line_height),
            line, font=font, fill=(*ink, 255),
        )
    path = workdir / f"{tag}-caption.png"
    overlay.save(path)
    return path


def _framed_image(source: Path, height: int, workdir: Path, tag: str) -> Path:
    """Round the corners and add a hairline border so a capture reads as a screen."""
    Image, ImageDraw, ImageFilter, ImageFont = _pil()
    image = Image.open(source).convert("RGBA")
    width = max(2, round(image.width * height / image.height))
    image = image.resize((width, height), Image.LANCZOS)
    radius = max(10, int(width * 0.055))
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width - 1, height - 1], radius=radius, fill=255)
    image.putalpha(mask)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        [1, 1, width - 2, height - 2], radius=radius, outline=(255, 255, 255, 54), width=2,
    )
    path = workdir / f"{tag}-framed.png"
    image.save(path)
    return path


def _run(command: list[str], what: str) -> None:
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout).strip().splitlines()[-8:]
        raise TrailerError(f"{what} failed:\n" + "\n".join(tail))


def _probe(path: Path) -> dict:
    completed = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height", "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    if completed.returncode != 0:
        raise TrailerError(f"ffprobe failed for {path}")
    return json.loads(completed.stdout)


def _image_scene_graph(width: int, height: int, duration: float, fps: int,
                       has_caption: bool) -> str:
    frames = max(2, int(duration * fps))
    if has_caption:
        # Leave the bottom third for the caption instead of covering the screen.
        fraction = 0.58 if height > width * 1.5 else 0.70
        y_position = str(int(height * 0.06))
    else:
        fraction = 0.82
        y_position = "(H-h)/2"
    graph = [
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},gblur=sigma=30,eq=brightness=-0.26:saturation=0.9[bg]",
        "[1:v]format=rgba[fg]",
        f"[bg][fg]overlay=(W-w)/2:{y_position},"
        f"zoompan=z='min(zoom+0.00055,1.06)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d={frames}:s={width}x{height}:fps={fps},setsar=1[base]",
    ]
    if has_caption:
        graph.append("[2:v]format=rgba[cap]")
        graph.append("[base][cap]overlay=0:0:format=auto[vout]")
    else:
        graph.append("[base]null[vout]")
    return ";".join(graph)


def _video_scene_graph(width: int, height: int, duration: float, fps: int,
                       has_caption: bool, fill: bool) -> str:
    fg_width, fg_height = int(width * 0.94), int(height * 0.94)
    if fill:
        graph = [
            f"[0:v]fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,"
            f"trim=0:{duration},setpts=PTS-STARTPTS[base]",
        ]
    else:
        graph = [
            f"[0:v]fps={fps},split=2[bgsrc][fgsrc]",
            f"[bgsrc]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},gblur=sigma=28,eq=brightness=-0.26:saturation=0.85[bg]",
            f"[fgsrc]scale={fg_width}:{fg_height}:force_original_aspect_ratio=decrease[fg]",
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,"
            f"trim=0:{duration},setpts=PTS-STARTPTS[base]",
        ]
    if has_caption:
        graph.append("[1:v]format=rgba[cap]")
        graph.append("[base][cap]overlay=0:0:format=auto[vout]")
    else:
        graph.append("[base]null[vout]")
    return ";".join(graph)


def render_format(spec: dict, name: str, width: int, height: int, out_dir: Path) -> dict:
    scenes = spec.get("scenes") or []
    fps = int(spec.get("fps", 30))
    root = Path(spec["_root"])
    workdir = Path(tempfile.mkdtemp(prefix=f"trailer-{name}-"))
    scene_files = []
    try:
        for index, scene in enumerate(scenes):
            tag = f"{name}-{index}"
            duration = float(scene.get("duration", 0))
            kind = _text(scene.get("kind", "card"))
            target = workdir / f"{tag}.mp4"
            caption = _text(scene.get("caption"))
            if kind == "card":
                card = _card_image(scene, spec, width, height, workdir, tag)
                command = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-loop", "1", "-t", str(duration), "-r", str(fps), "-i", str(card),
                    "-vf", "format=yuv420p",
                ]
            elif kind == "clip":
                source = root / _text(scene.get("source"))
                if not source.is_file():
                    raise TrailerError(f"missing clip source {source}")
                probe = _probe(source)
                if not any(stream.get("codec_type") == "video" for stream in probe.get("streams", [])):
                    raise TrailerError(f"{source} has no video stream")
                caption_file = _caption_image(caption, spec, width, height, workdir, tag) if caption else None
                if source.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".heic"):
                    framed = _framed_image(
                        source,
                        int(height * (0.58 if (caption and height > width * 1.5) else 0.70 if caption else 0.82)),
                        workdir, tag,
                    )
                    inputs = ["-i", str(source), "-i", str(framed)]
                    if caption_file:
                        inputs += ["-i", str(caption_file)]
                    command = [
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs,
                        "-filter_complex", _image_scene_graph(width, height, duration, fps, bool(caption_file)),
                        "-map", "[vout]", "-t", str(duration),
                    ]
                else:
                    start = float(scene.get("start", 0))
                    video_stream = next(
                        (stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"), {}
                    )
                    source_width = float(video_stream.get("width") or 0)
                    source_height = float(video_stream.get("height") or 0)
                    fill = bool(
                        source_width and source_height
                        and abs(source_width / source_height - width / height) < 0.02
                    )
                    inputs = ["-stream_loop", "-1", "-ss", str(start), "-i", str(source)]
                    if caption_file:
                        inputs += ["-i", str(caption_file)]
                    command = [
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs,
                        "-filter_complex",
                        _video_scene_graph(width, height, duration, fps, bool(caption_file), fill),
                        "-map", "[vout]", "-t", str(duration),
                    ]
            else:
                raise TrailerError(f"unknown scene kind {kind!r}")
            command += ["-an", "-c:v", "libx264", "-preset", "medium", "-crf", "16",
                        "-pix_fmt", "yuv420p", "-r", str(fps), str(target)]
            _run(command, f"scene {index + 1} ({kind})")
            scene_files.append(target)

        total = sum(float(scene.get("duration", 0)) for scene in scenes) - (len(scenes) - 1) * XFADE
        inputs = []
        for scene_file in scene_files:
            inputs += ["-i", str(scene_file)]
        music = _text(spec.get("music"))
        audio_index = None
        if music:
            music_path = root / music
            if not music_path.is_file():
                raise TrailerError(f"missing music {music_path}")
            inputs += ["-stream_loop", "-1", "-i", str(music_path)]
            audio_index = len(scene_files)

        graph = []
        for index in range(len(scene_files)):
            graph.append(f"[{index}:v]settb=AVTB,setpts=PTS-STARTPTS[v{index}]")
        last = "v0"
        offset = 0.0
        for index in range(1, len(scene_files)):
            offset += float(scenes[index - 1].get("duration", 0)) - XFADE
            output = f"x{index}"
            graph.append(f"[{last}][v{index}]xfade=transition=fade:duration={XFADE}:offset={offset:.3f}[{output}]")
            last = output
        graph.append(f"[{last}]format=yuv420p,fade=t=in:st=0:d=0.5,fade=t=out:st={max(0, total - 0.9):.3f}:d=0.9[v]")
        if audio_index is not None:
            gain = float(spec.get("music_db", -8))
            graph.append(
                f"[{audio_index}:a]atrim=0:{total:.3f},asetpts=PTS-STARTPTS,volume={gain}dB,"
                f"afade=t=in:st=0:d=0.8,afade=t=out:st={max(0, total - 1.6):.3f}:d=1.6[a]"
            )

        output_file = out_dir / f"{name}.mp4"
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs,
                   "-filter_complex", ";".join(graph), "-map", "[v]"]
        if audio_index is not None:
            command += ["-map", "[a]", "-c:a", "aac", "-b:a", "160k", "-shortest"]
        command += ["-c:v", "libx264", "-preset", "slow", "-crf", "20",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output_file)]
        _run(command, f"{name} master")

        poster = out_dir / f"{name}-poster.jpg"
        _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
              "-ss", str(float(spec.get("poster_at", 1.5))), "-i", str(output_file), "-frames:v", "1", "-q:v", "3", str(poster)],
             f"{name} poster")
        probe = _probe(output_file)
        video = next((stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"), {})
        return {
            "file": output_file.name,
            "poster": poster.name,
            "width": int(video.get("width", width)),
            "height": int(video.get("height", height)),
            "seconds": round(float(probe.get("format", {}).get("duration", total)), 2),
            "sha256": hashlib.sha256(output_file.read_bytes()).hexdigest(),
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def render(spec: dict, out_dir: Path, only: str | None = None) -> dict:
    reasons = validate(spec)
    if reasons:
        raise TrailerError("spec is not publishable:\n- " + "\n- ".join(reasons))
    out_dir.mkdir(parents=True, exist_ok=True)
    formats = _format_table(spec)
    if only:
        if only not in formats:
            raise TrailerError(f"format {only!r} is not declared")
        formats = {only: formats[only]}
    manifest = {
        "project": _text(spec.get("project")),
        "title": _text(spec.get("title")),
        "lifecycle": _text(spec.get("lifecycle", "live")).lower(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "captions": list(dict.fromkeys(trailer_text(spec))),
        "scenes": [
            {
                "kind": _text(scene.get("kind", "card")),
                "seconds": float(scene.get("duration", 0)),
                "caption": _text(scene.get("caption")),
            }
            for scene in spec.get("scenes") or []
        ],
        "formats": {},
    }
    for name, (width, height) in formats.items():
        print(f"rendering {name} {width}x{height}", file=sys.stderr)
        manifest["formats"][name] = render_format(spec, name, width, height, out_dir)
    (out_dir / "trailer-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True)
    parser.add_argument("--out", help="output directory; defaults to output_dir in the spec")
    parser.add_argument("--format", help="render one declared format")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    try:
        spec = load_spec(Path(args.spec))
        reasons = validate(spec)
        if args.dry_run:
            print(json.dumps(plan(spec), indent=2))
            return 1 if reasons else 0
        if reasons:
            raise TrailerError("spec is not publishable:\n- " + "\n- ".join(reasons))
        out_dir = Path(args.out) if args.out else Path(spec["_root"]) / _text(spec.get("output_dir", "trailer"))
        manifest = render(spec, out_dir, args.format)
        print(json.dumps(manifest, indent=2))
        return 0
    except TrailerError as error:
        print(f"trailer error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
