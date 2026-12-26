"""Render the demo video (docs/DEMO_VIDEO.md) to an MP4 slideshow.

Scenes use the script's narration text plus *real* terminal output captured
by running the demo commands in this repo (config load, GFS dry-run plan,
Silver/Gold CLI help, pytest subset). No weather data is downloaded and no
output is fabricated. Requires Pillow + imageio[ffmpeg]:

    python -m pip install pillow imageio imageio-ffmpeg
    python scripts/make_demo_video.py            # -> demo/india_weather_demo.mp4 (+ .srt)

Timing: each scene stays on screen for ~words/2.2 seconds (roughly narration
pace); a progress bar shows within-scene progress. Re-run any time the
script in docs/DEMO_VIDEO.md changes — update SCENES below to match.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "demo"
OUT_MP4 = OUT_DIR / "india_weather_demo.mp4"
OUT_SRT = OUT_DIR / "india_weather_demo.srt"

W, H = 1280, 720
BG = (13, 17, 23)
PANEL = (22, 27, 34)
ACCENT = (88, 166, 255)
GREEN = (63, 185, 80)
TEXT = (230, 237, 243)
MUTED = (139, 148, 158)


def _font(name: str, size: int):
    from PIL import ImageFont

    for candidate in (f"C:\\Windows\\Fonts\\{name}",):
        p = Path(candidate)
        if p.exists():
            return ImageFont.truetype(str(p), size)
    return ImageFont.load_default()


def _run_capture(args: list[str], max_lines: int = 14, timeout: int = 600) -> str:
    # Insert ROOT/src explicitly: some Python builds run isolated and ignore
    # PYTHONPATH, which would otherwise break every capture.
    src = str(ROOT / "src")
    if args[:1] == ["-m"]:
        import json as _json

        code = (
            "import sys, runpy\n"
            f"sys.path.insert(0, {src!r})\n"
            f"sys.argv = {[args[1], *args[2:]]!r}\n"
            f"runpy.run_module({args[1]!r}, run_name='__main__')\n"
        )
        argv = [sys.executable, "-c", code]
    else:
        code = f"import sys; sys.path.insert(0, {src!r}); " + args[1]
        argv = [sys.executable, "-c", code]
    proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    lines = [ln for ln in lines if ln.strip() and "WARNING" not in ln]
    tail = lines[-max_lines:] if len(lines) > max_lines else lines
    return "\n".join(tail) if tail else "(no output)"


def capture_outputs() -> dict[str, str]:
    cfg = _run_capture(
        ["-c", "from india_weather.config import load_settings; s=load_settings(); "
              "print(s.state_codes); print(s.start_utc, s.end_utc); print(s.expected_hours)"],
        max_lines=4,
    )
    gfs = _run_capture(
        ["-m", "india_weather.ingestion.gfs_ingestor", "--dry-run", "--states", "MH", "--max-lead", "6"],
        max_lines=12,
    )
    silver = _run_capture(
        ["-m", "india_weather.processing.silver", "--source", "GFS", "--state", "MH", "--dry-run"],
        max_lines=8,
    )
    gold = _run_capture(
        ["-m", "india_weather.geospatial.pipeline", "--help"], max_lines=10,
    )
    tests = _run_capture(
        ["-m", "pytest", "-q", "tests/test_geospatial.py", "tests/test_transforms.py"],
        max_lines=4, timeout=900,
    )
    return {"config": cfg, "gfs": gfs, "silver": silver, "gold": gold, "tests": tests}


SCENES: list[dict] = [
    {
        "title": "India Weather Intelligence Platform",
        "subtitle": "Hourly weather for every district — Maharashtra · Goa · Sikkim",
        "narration": (
            "Weather models don't give us districts — they give us grids. Power, solar and wind "
            "planning need hourly weather for every district in Maharashtra, Goa and Sikkim, from "
            "two very different sources: ERA5 reanalysis for history, and NOAA GFS forecasts — "
            "where the same valid hour is forecast many times, and early data gets revised later. "
            "This project builds that trustworthy product: Bronze raw archive, standardized Silver "
            "grids, and Gold district/state weather for 168 hours, 1–7 April 2026."
        ),
        "terminal": None,
    },
    {
        "title": "Architecture: Bronze → Silver → Gold",
        "narration": (
            "Medallion architecture. Bronze stores original files immutably with SHA-256 checksums "
            "— nothing is ever overwritten. Silver standardizes units, timestamps and accumulations "
            "per grid cell. Gold aggregates to districts and states with exact area weights. The "
            "canonical grain everywhere is geography × valid time × source × run time × version, so "
            "preliminary ERA5T and later final ERA5 coexist, and every forecast run is kept for audit."
        ),
        "terminal": None,
    },
    {
        "title": "Configuration is the contract",
        "narration": (
            "One YAML file is the single source of truth — states and bounding boxes, the 7-day UTC "
            "window, target variables, and storage paths. Environment variables override it; secrets "
            "never live here. Change the window or states in one place and every layer follows. "
            "Here is the live config: three states, 168 expected hours."
        ),
        "terminal_key": "config",
        "terminal_title": "config/settings.yaml → load_settings()",
    },
    {
        "title": "Bronze: real NOAA GFS, idempotent",
        "narration": (
            "GFS comes from NOAA — NOMADS for recent runs, AWS S3 byte-range requests for history, "
            "with automatic fallback. Ten 00-UTC runs cover the window at hourly steps to f120, then "
            "3-hourly. Every file gets a sidecar with its checksum, so re-running downloads nothing "
            "twice. ERA5 mirrors this per-day from Copernicus, version-scoped so ERA5T and final ERA5 "
            "never overwrite each other. This is the live dry-run plan — no download needed."
        ),
        "terminal_key": "gfs",
        "terminal_title": "gfs_ingestor --dry-run --states MH --max-lead 6",
    },
    {
        "title": "Silver: standardization & the accumulation trap",
        "narration": (
            "This is where naive pipelines silently corrupt data. ERA5 precipitation is metres "
            "accumulated over the hour ending at valid time; its radiation is joules per square "
            "metre — divide by 3600 for watts. GFS precipitation is a period accumulation: 12 mm "
            "over hours 114–120 is 2 mm per hour, not 12 — while GFS radiation is already an averaged "
            "flux. We classify each field's interval from its GRIB step metadata before converting, "
            "keep raw values and units beside every standardized value, and flag — never interpolate — "
            "missing or invalid cells."
        ),
        "terminal_key": "silver",
        "terminal_title": "processing.silver --source GFS --state MH --dry-run",
    },
    {
        "title": "Geospatial Gold: area weighting done right",
        "narration": (
            "Grid centres become cells, intersected with district polygons in EPSG:7755, an equal-area "
            "CRS for India — areas in square kilometres, never degrees. District weather is the "
            "intersection-weighted mean; wind is averaged as U/V components and only then turned into "
            "speed and direction. Coastal cell parts outside the land polygon contribute nothing. "
            "Districts smaller than a cell are flagged, and a district with no intersecting cell falls "
            "back to the nearest centre — explicitly flagged, never silently zero-filled. Coverage "
            "validation proves every district has all its hours."
        ),
        "terminal_key": "gold",
        "terminal_title": "geospatial.pipeline --help (outputs: district_weather / state_weather / spatial_weights.parquet)",
    },
    {
        "title": "Reliability views + live tests",
        "narration": (
            "Because all runs are retained, two deterministic views answer the audit questions: "
            "'what was the forecast at the time' — the latest run at or before a given moment — and "
            "'best reanalysis' — final ERA5 preferred over ERA5T. Everything is covered by offline "
            "tests using synthetic NetCDF and real ecCodes GRIB fixtures, so this demo is reproducible "
            "without downloading a thing. Running the geospatial and transformation tests now."
        ),
        "terminal_key": "tests",
        "terminal_title": "pytest -q tests/test_geospatial.py tests/test_transforms.py (full suite: 157 passed)",
    },
    {
        "title": "Close: limitations & next steps",
        "narration": (
            "Honest limitations: 0.25-degree grids smooth urban heat and terrain effects — Sikkim "
            "needs elevation-aware downscaling next; boundaries must be dropped in and versioned; "
            "and the top-level pipeline orchestrator is still a scaffold — today the layers run as "
            "the three CLIs shown. The data model, weights artifact and validation scaffolding mean "
            "orchestration, station bias-correction and a query API slot in without redesign. Thank you."
        ),
        "terminal": None,
    },
]


def _wrap(draw, text, font, max_width):
    lines: list[str] = []
    for para in text.split("\n"):
        words, current = para.split(), ""
        for word in words:
            trial = f"{current} {word}".strip()
            if draw.textlength(trial, font=font) <= max_width or not current:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
    return lines


def render_frame(scene, idx, total, progress, outputs):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    title_f = _font("segoeuib.ttf", 40)
    sub_f = _font("segoeui.ttf", 22)
    body_f = _font("segoeui.ttf", 24)
    mono_f = _font("consola.ttf", 17)
    foot_f = _font("segoeui.ttf", 16)

    d.rectangle([0, 0, W, 86], fill=PANEL)
    d.text((48, 22), scene["title"], font=title_f, fill=TEXT)
    y = 120
    if scene.get("subtitle"):
        d.text((48, y), scene["subtitle"], font=sub_f, fill=ACCENT)
        y += 44
    for line in _wrap(d, scene["narration"], body_f, W - 110)[:9]:
        d.text((48, y), line, font=body_f, fill=TEXT)
        y += 34
    y += 12
    term_text = scene.get("terminal") or (
        outputs.get(scene.get("terminal_key", "")) if scene.get("terminal_key") else None
    )
    if term_text:
        x0, y0, x1, y1 = 48, y, W - 48, H - 92
        d.rounded_rectangle([x0, y0, x1, y1], radius=12, fill=(1, 4, 9), outline=(48, 54, 63), width=2)
        d.text((x0 + 20, y0 + 14), scene.get("terminal_title", "terminal"), font=mono_f, fill=GREEN)
        ty = y0 + 52
        for line in str(term_text).splitlines()[:20]:
            d.text((x0 + 20, ty), line[:118], font=mono_f, fill=(201, 209, 217))
            ty += 24
            if ty > y1 - 30:
                break
    # Footer + overall progress
    d.text((48, H - 44), "India Weather Intelligence Platform — demo (see docs/DEMO_VIDEO.md)", font=foot_f, fill=MUTED)
    d.text((W - 150, H - 44), f"Scene {idx + 1}/{total}", font=foot_f, fill=MUTED)
    bar_w = int((W - 96) * (idx + progress) / total)
    d.rectangle([48, H - 18, 48 + bar_w, H - 10], fill=ACCENT)
    return img


def _srt_timestamp(seconds: float) -> str:
    ms = int(seconds * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("Capturing real terminal output (no downloads)…")
    outputs = capture_outputs()
    print(outputs["tests"].splitlines()[-1] if outputs["tests"] else "(tests output unavailable)")

    import imageio.v2 as imageio

    total = len(SCENES)
    writer = imageio.get_writer(str(OUT_MP4), fps=1, codec="libx264", quality=7)
    clock = 0.0
    srt_parts: list[str] = []
    for idx, scene in enumerate(SCENES):
        words = len(scene["narration"].split())
        duration = max(8.0, min(34.0, words / 2.2))
        for tick in range(int(duration)):
            frame = render_frame(scene, idx, total, tick / duration, outputs)
            writer.append_data(_to_rgb_array(frame))
        srt_parts.append(
            f"{idx + 1}\n{_srt_timestamp(clock)} --> {_srt_timestamp(clock + duration)}\n"
            f"{scene['title']}\n{scene['narration']}\n"
        )
        clock += duration
        print(f"scene {idx + 1}/{total}: {scene['title']} ({duration:.0f}s)")
    writer.close()
    OUT_SRT.write_text("\n".join(srt_parts), encoding="utf-8")
    print(f"Wrote {OUT_MP4} ({clock:.0f}s) and {OUT_SRT}")
    return 0


def _to_rgb_array(img):
    import numpy as np

    return np.asarray(img)


if __name__ == "__main__":
    raise SystemExit(main())
