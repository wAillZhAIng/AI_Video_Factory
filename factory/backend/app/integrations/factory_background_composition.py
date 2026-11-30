"""Factory-owned straight-alpha background compositor.

The Jianying service owns only source-video cutout and Alpha evidence.  Once a
verified person asset reaches Factory, this module owns the deterministic
background render.  Keeping the renderer here prevents a background job from
importing the cutout service (or any retired model code) just to compose a
finished RGB/Alpha pair.
"""

from fractions import Fraction
from pathlib import Path
import subprocess


ENGINE = "factory.background-composition.v1"


def opaque_overlay(background: str, foreground: str, output: str, *, output_size: tuple[int, int] | None = None) -> str:
    """Return the straight-alpha overlay graph used by Factory composition."""
    scale = ""
    if output_size:
        width, height = output_size
        scale = f"scale={width}:{height}:flags=lanczos,setsar=1,"
    return (f"[{background}][{foreground}]overlay=shortest=1:format=auto,"
            f"{scale}format=yuv420p[{output}]")


def render_background(*, rgb: Path, alpha: Path, background: Path, output: Path,
                      width: int, height: int, fps: str, frame_count: int,
                      source_width: int | None = None, source_height: int | None = None,
                      crf: int = 18, ffmpeg: str = "ffmpeg") -> dict:
    """Render exactly one composition frame for every verified RGB/Alpha frame.

    The caller owns input identity, audio muxing and post-render timeline
    validation.  This helper deliberately performs no cutout, model inference
    or contact with the Jianying desktop app.
    """
    rate = Fraction(fps)
    if (rate <= 0 or rate.numerator > 2_147_483_647 or type(frame_count) is not int or frame_count <= 0
            or any(type(value) is not int or value <= 0 or value % 2 for value in (width, height))
            or type(crf) is not int or not 0 <= crf <= 51):
        raise ValueError("invalid_factory_composition_timeline_or_dimensions")
    source_width = width if source_width is None else source_width
    source_height = height if source_height is None else source_height
    if any(type(value) is not int or value <= 0 for value in (source_width, source_height)):
        raise ValueError("invalid_factory_foreground_dimensions")
    rate_text = f"{rate.numerator}/{rate.denominator}"
    clock = f"settb=expr={rate.denominator}/{rate.numerator},setpts=N"
    graph = ";".join((
        f"[0:v]{clock},setsar=1,format=rgb24[rgb]",
        f"[1:v]{clock},scale=in_range=full:out_range=full,format=gray[alpha]",
        "[rgb][alpha]alphamerge=shortest=1:repeatlast=0[person]",
        f"[2:v]format=rgb24,scale={source_width}:{source_height}:"
        "force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={source_width}:{source_height}:exact=1,setsar=1,"
        f"loop=loop=-1:size=1:start=0,{clock}[background]",
        opaque_overlay("background", "person", "video", output_size=(width, height)),
    ))
    command = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin", "-n",
               "-threads", "2", "-i", str(rgb), "-threads", "2", "-i", str(alpha),
               "-f", "image2", "-pattern_type", "none", "-framerate", rate_text,
               "-i", str(background), "-filter_complex_threads", "2", "-filter_complex", graph,
               "-map", "[video]", "-an", "-frames:v", str(frame_count), "-fps_mode", "passthrough",
               "-enc_time_base", f"{rate.denominator}/{rate.numerator}", "-video_track_timescale", str(rate.numerator),
               "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-movflags", "+faststart", str(output)]
    result = subprocess.run(command, check=False, capture_output=True)
    if result.returncode:
        raise RuntimeError("factory_background_composition_failed: " + result.stderr.decode(errors="replace")[-1500:])
    return {"engine": ENGINE, "filter_graph": graph, "fps_rational": rate_text,
            "frame_count": frame_count, "width": width, "height": height}
