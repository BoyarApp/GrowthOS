"""Deterministic, bounded media and hosted tools. No generated code execution."""

import asyncio
import hashlib
import html
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .config import EngineConfig
from .errors import IntegrationUnavailable, InvalidArtifact


def _text(value, limit=1000) -> str:
    if not isinstance(value, (str, int, float)):
        raise InvalidArtifact("Artifact text must be a string or number.")
    result = str(value).strip()
    if len(result) > limit:
        raise InvalidArtifact(f"Artifact text exceeds {limit} characters.")
    return result


def _color(value, default="#0f766e") -> str:
    result = str(value or default)
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", result):
        raise InvalidArtifact("Colors must be six-digit hexadecimal values.")
    return result


def _cta_url(value: str) -> str:
    if value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise InvalidArtifact("Call-to-action URLs must be HTTP(S) or local paths.")
    if any(ord(ch) < 32 for ch in value) or "\\" in value:
        raise InvalidArtifact("Invalid call-to-action URL.")
    return value


class ArtifactBuilder:
    def __init__(self, config: EngineConfig):
        self.config = config

    def _write(self, data: bytes, suffix: str, content_type: str, **extra) -> dict:
        root = Path(self.config.asset_dir)
        root.mkdir(parents=True, exist_ok=True)
        name = uuid.uuid4().hex + suffix
        path = root / name
        with path.open("xb") as handle:
            handle.write(data)
        return {
            "id": name,
            "path": str(path),
            "url": self.config.public_asset_base_url.rstrip("/") + "/" + name,
            "content_type": content_type,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            **extra,
        }

    def render_graphic(self, spec: dict) -> dict:
        title = _text(spec.get("title", ""), 200)
        if not title:
            raise InvalidArtifact("A graphic title is required.")
        subtitle = _text(spec.get("subtitle", ""), 600)
        brand = _text(spec.get("brand", ""), 80)
        cta = _text(spec.get("cta", ""), 100)
        color = _color(spec.get("color"))
        background = _color(spec.get("background"), "#f7faf9")
        size = spec.get("size", "square")
        sizes = {"square": (1080, 1080), "portrait": (720, 1280), "landscape": (1200, 630)}
        if not isinstance(size, str) or size not in sizes:
            raise InvalidArtifact("Graphic size must be square, portrait or landscape.")
        image_format = spec.get("format", "png")
        if not isinstance(image_format, str) or image_format not in {"png", "jpeg"}:
            raise InvalidArtifact("Graphic format must be png or jpeg.")
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError as exc:
            raise IntegrationUnavailable("Pillow is required to render publishing-ready graphics.") from exc
        font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
        bold_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")

        def font(px, bold=False):
            path = bold_path if bold else font_path
            return ImageFont.truetype(str(path), px) if path.exists() else ImageFont.load_default(size=px)

        def wrap_pixels(value, measured_font, available):
            lines, line = [], ""
            for char in value:
                if char == "\n":
                    lines.append(line.strip())
                    line = ""
                    continue
                if measured_font.getlength(line + char) > available:
                    last_space = line.rfind(" ")
                    if last_space > 0:
                        lines.append(line[:last_space].strip())
                        line = line[last_space + 1 :] + char
                    else:
                        lines.append(line.strip())
                        line = char
                else:
                    line += char
            if line.strip():
                lines.append(line.strip())
            return lines

        width, height = sizes[size]
        font_size = 42 if size == "portrait" else 42 if size == "landscape" else 48
        title_lines = wrap_pixels(title, font(font_size, True), width - 120)
        subtitle_lines = wrap_pixels(subtitle, font(25), width - 120)
        if font(25).getlength(brand) > width - 120 or font(25).getlength(cta) > width - 168:
            raise InvalidArtifact("Brand or CTA text is too long for the selected graphic size.")
        y_start = 190 if size != "landscape" else 130
        available_height = height - 180 - y_start
        if len(title_lines) * (font_size + 15) + len(subtitle_lines) * 34 + 45 > available_height:
            raise InvalidArtifact(
                "Text is too long for this graphic format. Shorten the title/subtitle or use a taller format."
            )
        svg_text = []
        for index, line in enumerate(title_lines):
            svg_text.append(
                f'<text x="60" y="{y_start + index * (font_size + 15)}" font-size="{font_size}" font-weight="700" fill="#102820">{html.escape(line)}</text>'
            )
        subtitle_y = y_start + len(title_lines) * (font_size + 15) + 45
        for index, line in enumerate(subtitle_lines):
            svg_text.append(
                f'<text x="60" y="{subtitle_y + index * 34}" font-size="25" fill="#3a5149">{html.escape(line)}</text>'
            )
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
            f'<rect width="{width}" height="{height}" fill="{background}"/>'
            f'<rect width="{width}" height="16" fill="{color}"/>'
            f'<g font-family="DejaVu Sans, sans-serif"><text x="60" y="83" font-size="25" fill="{color}">{html.escape(brand)}</text>'
            + "".join(svg_text)
            + f'<rect x="60" y="{height - 122}" width="{width - 120}" height="62" rx="12" fill="{color}"/>'
            f'<text x="84" y="{height - 82}" font-size="25" fill="#ffffff">{html.escape(cta)}</text></g></svg>'
        )
        svg_artifact = self._write(svg.encode(), ".svg", "image/svg+xml", width=width, height=height)
        image = Image.new("RGB", (width, height), background)
        draw = ImageDraw.Draw(image)

        draw.rectangle((0, 0, width, 16), fill=color)
        draw.text((60, 54), brand, fill=color, font=font(25))
        for index, line in enumerate(title_lines):
            draw.text(
                (60, y_start - 45 + index * (font_size + 15)),
                line,
                fill="#102820",
                font=font(font_size, True),
            )
        for index, line in enumerate(subtitle_lines):
            draw.text((60, subtitle_y - 25 + index * 34), line, fill="#3a5149", font=font(25))
        draw.rounded_rectangle((60, height - 122, width - 60, height - 60), radius=12, fill=color)
        draw.text((84, height - 111), cta, fill="white", font=font(25))
        import io

        output = io.BytesIO()
        if image_format == "jpeg":
            image.save(output, format="JPEG", quality=92, optimize=True)
        else:
            image.save(output, format="PNG", optimize=True)
        png = self._write(
            output.getvalue(),
            ".jpg" if image_format == "jpeg" else ".png",
            "image/jpeg" if image_format == "jpeg" else "image/png",
            width=width,
            height=height,
        )
        return {
            "artifact": png,
            "editable_source": svg_artifact,
            "method": "deterministic_template",
            "usage": {"model_requests": 0},
        }

    async def render_video(self, spec: dict, *, narration: dict | None = None) -> dict:
        if not shutil.which(self.config.ffmpeg_executable):
            raise IntegrationUnavailable("FFmpeg is not installed on this media worker.")
        scenes = spec.get("scenes", [])
        if not isinstance(scenes, list) or not 1 <= len(scenes) <= 8:
            raise InvalidArtifact("A template video requires 1–8 scenes.")
        durations = []
        for scene in scenes:
            if not isinstance(scene, dict):
                raise InvalidArtifact("Video scenes must be objects.")
            seconds = scene.get("seconds", 5)
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 2 <= seconds <= 15:
                raise InvalidArtifact("Scene durations must be 2–15 seconds.")
            durations.append(seconds)
        duration = sum(durations)
        if duration > 60:
            raise InvalidArtifact("Template videos are limited to 60 seconds.")
        root = Path(self.config.asset_dir)
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="video-", dir=root) as temporary:
            folder = Path(temporary)
            lines = []
            for index, (scene, seconds) in enumerate(zip(scenes, durations, strict=True)):
                rendered = self.render_graphic(
                    {
                        "title": scene.get("text", ""),
                        "subtitle": scene.get("subtitle", ""),
                        "brand": spec.get("brand", ""),
                        "cta": spec.get("cta", ""),
                        "color": spec.get("color", "#0f766e"),
                        "size": "portrait",
                    }
                )
                target = folder / f"scene-{index}.png"
                shutil.copyfile(rendered["artifact"]["path"], target)
                Path(rendered["artifact"]["path"]).unlink()
                Path(rendered["editable_source"]["path"]).unlink()
                # Temp manifest paths are generated by us, never caller-supplied.
                lines.extend([f"file 'scene-{index}.png'", f"duration {seconds}"])
            lines.append(f"file 'scene-{len(scenes) - 1}.png'")
            manifest = folder / "scenes.txt"
            manifest.write_text("\n".join(lines) + "\n")
            output = folder / "video.mp4"
            command = [
                self.config.ffmpeg_executable,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                str(manifest),
            ]
            if narration:
                audio_path = Path(narration["artifact"]["path"]).resolve()
                if not audio_path.is_relative_to(root.resolve()) or audio_path.suffix != ".mp3":
                    raise InvalidArtifact(
                        "Narration must be an artifact generated by this tenant's speech worker."
                    )
                command.extend(["-i", str(audio_path), "-c:a", "aac", "-b:a", "96k", "-af", "apad"])
            command.extend(
                [
                    "-t",
                    str(duration),
                    "-r",
                    "24",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-crf",
                    "28",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    "-threads",
                    "2",
                    str(output),
                ]
            )
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, _stderr = await asyncio.wait_for(process.communicate(), timeout=120)
            except (TimeoutError, asyncio.CancelledError):
                process.kill()
                await process.wait()
                raise
            if process.returncode != 0 or not output.exists():
                raise InvalidArtifact("Video rendering failed; inspect worker health.")
            artifact = self._write(
                output.read_bytes(), ".mp4", "video/mp4", width=720, height=1280, duration_seconds=duration
            )
        return {
            "artifact": artifact,
            "method": "ffmpeg_template",
            "audio": bool(narration),
            "usage": {
                "model_requests": 1 if narration else 0,
                "rendered_seconds": duration,
                "estimated_cost_usd": narration.get("usage", {}).get("estimated_cost_usd", 0)
                if narration
                else 0,
                "speech_characters": narration.get("usage", {}).get("speech_characters", 0)
                if narration
                else 0,
            },
            "limitations": []
            if narration
            else ["Silent branded slideshow; set narration with a configured speech provider for audio."],
        }

    def build_page(self, spec: dict) -> dict:
        kind = spec.get("kind", "landing")
        if not isinstance(kind, str) or kind not in {"landing", "calculator", "assessment"}:
            raise InvalidArtifact("Supported hosted templates: landing, calculator, assessment.")
        title = _text(spec.get("title", ""), 200)
        if not title:
            raise InvalidArtifact("A page title is required.")
        description = _text(spec.get("description", ""), 3000)
        brand = _text(spec.get("brand", ""), 100)
        color = _color(spec.get("color"))
        cta = _text(spec.get("cta", "Learn more"), 100)
        cta_url = _cta_url(str(spec.get("cta_url", "/")))
        h = html.escape
        extra, script = "", ""
        sections = spec.get("sections", [])
        if not isinstance(sections, list) or len(sections) > 6:
            raise InvalidArtifact("Pages support at most six text sections.")
        for section in sections:
            if not isinstance(section, dict):
                raise InvalidArtifact("Page sections must be objects.")
            heading = h(_text(section.get("title", ""), 200))
            body = h(_text(section.get("body", ""), 20000)).replace("\n", "<br>")
            extra += f"<section><h2>{heading}</h2><p>{body}</p></section>"
        if kind == "calculator":
            calculator = spec.get("calculator", "roi")
            definitions = {
                "roi": (
                    "Estimated monthly revenue",
                    "Monthly cost",
                    "ROI",
                    "return b > 0 ? (((a-b)/b)*100).toFixed(1)+'%' : 'Enter a cost above zero';",
                ),
                "staffing_markup": (
                    "Hourly pay rate",
                    "Markup (%)",
                    "Hourly bill rate",
                    "return (a*(1+b/100)).toFixed(2);",
                ),
                "budget": ("Customers", "Revenue per customer", "Gross revenue", "return (a*b).toFixed(2);"),
            }
            if not isinstance(calculator, str) or calculator not in definitions:
                raise InvalidArtifact("Choose roi, staffing_markup or budget calculator.")
            first, second, result, formula = definitions[calculator]
            extra = f'<section><h2>Try the calculator</h2><label for="a">{first}</label><input id="a" type="number" min="0" max="1000000000" step="0.01" value="100"><label for="b">{second}</label><input id="b" type="number" min="0" max="1000000000" step="0.01" value="20"><p>{result}: <output id="result" aria-live="polite"></output></p><p class="muted">Illustrative arithmetic using your inputs; this is not a financial projection.</p></section>'
            script = (
                "const calc=(a,b)=>{"
                + formula
                + "};function update(){const a=Number(document.getElementById('a').value),b=Number(document.getElementById('b').value);document.getElementById('result').textContent=(Number.isFinite(a)&&Number.isFinite(b)&&a>=0&&b>=0&&a<=1e9&&b<=1e9)?calc(a,b):'Enter valid non-negative amounts';}document.querySelectorAll('input[type=number]').forEach(e=>e.addEventListener('input',update));update();"
            )
        elif kind == "assessment":
            questions = spec.get(
                "questions",
                [
                    "Do you have a clear customer segment?",
                    "Can visitors contact you easily?",
                    "Do you track qualified enquiries?",
                    "Do you publish useful original material?",
                ],
            )
            if not isinstance(questions, list) or not 1 <= len(questions) <= 10:
                raise InvalidArtifact("Assessments require 1–10 questions.")
            extra = (
                "<section><h2>Business self-assessment</h2>"
                + "".join(
                    f'<label class="check"><input type="checkbox" class="answer">{h(_text(q, 300))}</label>'
                    for q in questions
                )
                + '<p>Completed practices: <output id="result" aria-live="polite">0</output></p><p class="muted">A self-reported checklist, not a prediction of sales.</p></section>'
            )
            script = "const inputs=[...document.querySelectorAll('.answer')];function update(){document.getElementById('result').textContent=inputs.filter(e=>e.checked).length+' / '+inputs.length;}inputs.forEach(e=>e.addEventListener('change',update));update();"
        form_action = spec.get("form_action")
        if form_action:
            if (
                not isinstance(form_action, str)
                or not form_action.startswith("/")
                or form_action.startswith("//")
                or "\\" in form_action
            ):
                raise InvalidArtifact("Lead forms must submit to a local server-controlled endpoint.")
            form_token = h(_text(spec.get("form_token", ""), 500), quote=True)
            extra += f'<section><h2>Request more information</h2><form data-growthos-lead-form method="post" action="{h(form_action, quote=True)}"><input type="hidden" name="token" value="{form_token}"><input name="website_check" tabindex="-1" aria-hidden="true" style="display:none"><label for="name">Your name</label><input id="name" name="name" maxlength="150" required><label for="email">Email</label><input id="email" type="email" name="email" maxlength="254" required><label class="check"><input type="checkbox" name="consent" value="yes" required>I agree to be contacted about this enquiry.</label><label class="check"><input type="checkbox" name="marketing_consent" value="yes">I agree to receive marketing emails from this business and can unsubscribe.</label><button type="submit">Send enquiry</button></form></section>'
        script_hash = ""
        if script:
            import base64

            script_hash = (
                " 'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"
            )
        csp = (
            "default-src 'none'; style-src 'unsafe-inline'; script-src"
            + (script_hash or " 'none'")
            + "; img-src 'self'; form-action 'self'; base-uri 'none'"
        )
        document = f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="{h(csp, quote=True)}"><title>{h(title)}</title><meta name="description" content="{h(description[:160], quote=True)}"><style>body{{margin:0;background:#f6f8f7;color:#142b22;font:17px/1.65 system-ui,sans-serif}}main{{max-width:760px;margin:5vh auto;padding:28px}}header{{color:{color};font-weight:700}}h1{{font-size:clamp(2rem,5vw,3.2rem);line-height:1.1}}section{{margin:30px 0;padding:24px;background:white;border:1px solid #dae4df;border-radius:14px}}label{{display:block;margin-top:16px}}input:not([type=checkbox]){{box-sizing:border-box;width:100%;padding:12px;border:1px solid #9bb2a6;border-radius:6px;font:inherit}}.check{{display:flex;gap:12px}}button,.cta{{display:inline-block;background:{color};color:white;padding:12px 22px;border:0;border-radius:7px;text-decoration:none;font:inherit;margin-top:20px}}.muted,footer{{color:#4e675a;font-size:.9rem}}output{{font-weight:700}}</style></head><body><main><header>{h(brand)}</header><h1>{h(title)}</h1><p>{h(description)}</p>{extra}<a class="cta" href="{h(cta_url, quote=True)}" rel="noopener">{h(cta)}</a><footer><p>Information supplied by {h(brand or "the business")}.</p></footer></main>{f"<script>{script}</script>" if script else ""}</body></html>'''
        artifact = self._write(document.encode(), ".html", "text/html", template=kind)
        return {
            "artifact": artifact,
            "html": document,
            "template": kind,
            "csp": csp,
            "method": "validated_template",
            "usage": {"model_requests": 0},
        }
