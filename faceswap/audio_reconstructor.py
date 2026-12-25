"""Free, local-first audio & subtitle reconstruction for TikTok originality.

Pipeline (Tier B - Free Stack):
1. Per-source cached ASR via local ``mlx-whisper`` (Apple Silicon MLX, ~4-6s once per source).
2. Per-source cached batch script rewriting via configured OpenAI-compatible LLM
   (e.g. ``nblol.cc`` ``gemini-4-hydrogen`` with SSE streaming, once per source for 20 variants).
3. Per-variant neural voiceover synthesis via free ``edge-tts`` using country/gender-matched
   voice pools + per-variant rate/pitch + synchronized TikTok-style ``.ass`` dynamic subtitles.
4. Optional royalty-free BGM ducking (auto-loads any audio in ``faceswap/bgm/`` or
   ``<storage_root>/bgm/``) + ``loudnorm`` + standard ``AAC 48kHz 160kbps`` output.
5. Automatic zero-failure fallback: for music-only clips (< 8 words) or network/TTS hiccups,
   applies FFmpeg ``rubberband`` tempo+pitch shift + 3-band EQ + ``afftdn`` + ``loudnorm``
   into clean ``AAC 48kHz 160kbps`` so the output NEVER shares source PCM or ``alac``.
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import math
import random
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from bgm_synthesizer import synthesize_procedural_bgm

WHISPER_MODEL_DEFAULT = "mlx-community/whisper-small-mlx"
MIN_SPEECH_WORDS = 8
DEFAULT_SCRIPT_VARIANTS = 20

# Country/language -> (female voices, male voices, default BCP-47 language code)
VOICE_POOLS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    "MX": (
        (
            "es-MX-DaliaNeural",
            "es-US-PalomaNeural",
            "es-CO-SalomeNeural",
            "es-AR-ElenaNeural",
            "es-CL-CatalinaNeural",
            "es-ES-XimenaNeural",
            "es-ES-ElviraNeural",
        ),
        (
            "es-MX-JorgeNeural",
            "es-US-AlonsoNeural",
            "es-CO-GonzaloNeural",
            "es-AR-TomasNeural",
            "es-CL-LorenzoNeural",
            "es-ES-AlvaroNeural",
        ),
        "es-MX",
    ),
    "ES": (
        (
            "es-ES-ElviraNeural",
            "es-ES-XimenaNeural",
            "es-MX-DaliaNeural",
            "es-CO-SalomeNeural",
            "es-US-PalomaNeural",
        ),
        (
            "es-ES-AlvaroNeural",
            "es-MX-JorgeNeural",
            "es-CO-GonzaloNeural",
            "es-US-AlonsoNeural",
        ),
        "es-ES",
    ),
    "US": (
        (
            "en-US-JennyNeural",
            "en-US-AriaNeural",
            "en-US-AvaNeural",
            "en-US-EmmaNeural",
            "en-US-MichelleNeural",
            "en-US-AnaNeural",
        ),
        (
            "en-US-GuyNeural",
            "en-US-AndrewNeural",
            "en-US-BrianNeural",
            "en-US-ChristopherNeural",
            "en-US-EricNeural",
        ),
        "en-US",
    ),
    "UK": (
        ("en-GB-SoniaNeural", "en-GB-LibbyNeural", "en-GB-MaisieNeural", "en-US-JennyNeural"),
        ("en-GB-RyanNeural", "en-GB-ThomasNeural", "en-US-GuyNeural"),
        "en-GB",
    ),
    "BR": (
        ("pt-BR-FranciscaNeural", "pt-BR-ThalitaNeural", "pt-BR-BrendaNeural", "pt-BR-GiovannaNeural"),
        ("pt-BR-AntonioNeural", "pt-BR-FabioNeural", "pt-BR-DonatoNeural"),
        "pt-BR",
    ),
    "DE": (
        ("de-DE-KatjaNeural", "de-DE-AmalaNeural", "de-DE-LouisaNeural", "de-DE-MajaNeural"),
        ("de-DE-ConradNeural", "de-DE-KillianNeural", "de-DE-FlorianMultilingualNeural"),
        "de-DE",
    ),
    "FR": (
        ("fr-FR-DeniseNeural", "fr-FR-EloiseNeural", "fr-FR-BrigitteNeural", "fr-FR-CelesteNeural"),
        ("fr-FR-HenriNeural", "fr-FR-AlainNeural", "fr-FR-ClaudeNeural"),
        "fr-FR",
    ),
    "IT": (
        ("it-IT-ElsaNeural", "it-IT-IsabellaNeural", "it-IT-FabiolaNeural"),
        ("it-IT-DiegoNeural", "it-IT-BenignoNeural", "it-IT-CalimeroNeural"),
        "it-IT",
    ),
    "ID": (
        ("id-ID-GadisNeural",),
        ("id-ID-ArdiNeural",),
        "id-ID",
    ),
    "TH": (
        ("th-TH-PremwadeeNeural", "th-TH-AcharaNeural"),
        ("th-TH-NiwatNeural",),
        "th-TH",
    ),
    "VN": (
        ("vi-VN-HoaiMyNeural",),
        ("vi-VN-NamMinhNeural",),
        "vi-VN",
    ),
    "MY": (
        ("ms-MY-YasminNeural",),
        ("ms-MY-OsmanNeural",),
        "ms-MY",
    ),
    "PH": (
        ("fil-PH-BlessicaNeural", "en-PH-RosaNeural"),
        ("fil-PH-AngeloNeural", "en-PH-JamesNeural"),
        "fil-PH",
    ),
    "JP": (
        ("ja-JP-NanamiNeural", "ja-JP-MayuNeural", "ja-JP-ShioriNeural"),
        ("ja-JP-KeitaNeural", "ja-JP-DaichiNeural"),
        "ja-JP",
    ),
    "KR": (
        ("ko-KR-SunHiNeural", "ko-KR-JiMinNeural", "ko-KR-SeoHyeonNeural"),
        ("ko-KR-InJoonNeural", "ko-KR-BongJinNeural"),
        "ko-KR",
    ),
    "PL": (
        ("pl-PL-ZofiaNeural", "pl-PL-AgnieszkaNeural"),
        ("pl-PL-MarekNeural",),
        "pl-PL",
    ),
    "TR": (
        ("tr-TR-EmelNeural",),
        ("tr-TR-AhmetNeural",),
        "tr-TR",
    ),
    "SA": (
        ("ar-SA-ZariyahNeural",),
        ("ar-SA-HamedNeural",),
        "ar-SA",
    ),
}

COUNTRY_ALIASES: dict[str, str] = {
    "墨西哥": "MX", "MEXICO": "MX", "MÉXICO": "MX", "MX": "MX",
    "西班牙": "ES", "SPAIN": "ES", "ES": "ES",
    "美国": "US", "USA": "US", "US": "US", "UNITED STATES": "US",
    "英国": "UK", "UK": "UK", "GB": "UK", "UNITED KINGDOM": "UK",
    "巴西": "BR", "BRAZIL": "BR", "BR": "BR",
    "德国": "DE", "GERMANY": "DE", "DE": "DE",
    "法国": "FR", "FRANCE": "FR", "FR": "FR",
    "意大利": "IT", "ITALY": "IT", "IT": "IT",
    "印尼": "ID", "印度尼西亚": "ID", "INDONESIA": "ID", "ID": "ID",
    "泰国": "TH", "THAILAND": "TH", "TH": "TH",
    "越南": "VN", "VIETNAM": "VN", "VN": "VN",
    "马来西亚": "MY", "MALAYSIA": "MY", "MY": "MY",
    "菲律宾": "PH", "PHILIPPINES": "PH", "PH": "PH",
    "日本": "JP", "JAPAN": "JP", "JP": "JP",
    "韩国": "KR", "KOREA": "KR", "KR": "KR",
    "波兰": "PL", "POLAND": "PL", "PL": "PL",
    "土耳其": "TR", "TURKEY": "TR", "TR": "TR",
    "沙特": "SA", "SAUDI": "SA", "SA": "SA",
    "阿联酋": "AE", "AE": "SA",
    "加拿大": "US", "CA": "US",
    "澳大利亚": "US", "澳洲": "US", "AU": "US",
    "新加坡": "US", "SG": "US",
}

LANGUAGE_TO_COUNTRY: dict[str, str] = {
    "es": "MX", "en": "US", "pt": "BR", "de": "DE", "fr": "FR", "it": "IT",
    "id": "ID", "th": "TH", "vi": "VN", "ms": "MY", "tl": "PH", "ja": "JP",
    "ko": "KR", "pl": "PL", "tr": "TR", "ar": "SA",
}

# ASS primary colors (BGR hex with &H00BBGGRR&) for TikTok-native captions
SUBTITLE_PALETTES: tuple[dict[str, str], ...] = (
    {"primary": "&H00FFFFFF", "outline": "&H00121212", "back": "&H90000000"},  # crisp white
    {"primary": "&H0038EEFF", "outline": "&H00121212", "back": "&H90000000"},  # warm yellow
    {"primary": "&H00E8FFE0", "outline": "&H00122212", "back": "&H90000000"},  # fresh mint-white
    {"primary": "&H00D8F0FF", "outline": "&H00161626", "back": "&H90000000"},  # soft cream
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _probe_duration(path: Path, ffprobe: str = "ffprobe") -> float:
    out = subprocess.check_output(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        text=True,
        timeout=30,
    ).strip()
    try:
        val = float(out)
        return val if math.isfinite(val) and val > 0 else 0.0
    except ValueError:
        return 0.0


def _resolve_country_code(country: str | None, detected_lang: str | None) -> str:
    if country:
        key = country.strip()
        if key in COUNTRY_ALIASES:
            return COUNTRY_ALIASES[key]
        upper = key.upper()
        if upper in COUNTRY_ALIASES:
            return COUNTRY_ALIASES[upper]
        for alias, code in COUNTRY_ALIASES.items():
            if alias in key or alias in upper:
                return code
    if detected_lang:
        lang = detected_lang.strip().lower().split("-")[0]
        if lang in LANGUAGE_TO_COUNTRY:
            return LANGUAGE_TO_COUNTRY[lang]
    return "MX"


def _voice_candidates(country_code: str, gender: str | None, seed: int, ordinal: int) -> tuple[list[str], str]:
    females, males, lang_tag = VOICE_POOLS.get(country_code, VOICE_POOLS["MX"])
    pool = males if (gender or "").strip().lower() == "male" else females
    if not pool:
        pool = females or males
    start = (abs(int(ordinal) - 1) + (seed % max(1, len(pool)))) % len(pool)
    ordered = [pool[(start + offset) % len(pool)] for offset in range(len(pool))]
    return ordered, lang_tag


def _select_voice(country_code: str, gender: str | None, seed: int, ordinal: int) -> tuple[str, str]:
    ordered, lang_tag = _voice_candidates(country_code, gender, seed, ordinal)
    return ordered[0], lang_tag


def _load_llm_config(request: dict[str, Any]) -> dict[str, str] | None:
    explicit = request.get("llm_config")
    if isinstance(explicit, dict) and explicit.get("base_url") and explicit.get("api_key") and explicit.get("model"):
        return {
            "base_url": str(explicit["base_url"]).rstrip("/"),
            "api_key": str(explicit["api_key"]),
            "model": str(explicit["model"]),
        }
    candidates: list[Path] = []
    storage_root = request.get("storage_root")
    if storage_root:
        candidates.append(Path(storage_root) / "model-config" / "background.json")
        candidates.append(Path(storage_root) / "model-config" / "collector.json")
    cache_root = request.get("cache_root")
    if cache_root:
        cr = Path(cache_root).resolve()
        candidates.append(cr.parent / "model-config" / "background.json")
        candidates.append(cr.parent / "model-config" / "collector.json")
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        providers = data.get("providers") or []
        if isinstance(providers, list):
            for p in providers:
                if isinstance(p, dict) and p.get("base_url") and p.get("api_key") and p.get("model"):
                    return {
                        "base_url": str(p["base_url"]).rstrip("/"),
                        "api_key": str(p["api_key"]),
                        "model": str(p["model"]),
                    }
    return None


def _extract_wav_16k(audio_source: Path, wav_path: Path, ffmpeg: str = "ffmpeg") -> None:
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(audio_source), "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", str(wav_path),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )


def _transcribe_cached(
    audio_source: Path,
    cache_dir: Path,
    *,
    whisper_model: str = WHISPER_MODEL_DEFAULT,
    ffmpeg: str = "ffmpeg",
) -> dict[str, Any]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / ".lock"
    asr_path = cache_dir / "asr.json"
    with lock_path.open("a") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            if asr_path.is_file():
                cached = json.loads(asr_path.read_text(encoding="utf-8"))
                if cached.get("schema") == "audio_reconstruct.asr.v1":
                    return cached

            wav_path = cache_dir / "source_16k.wav"
            _extract_wav_16k(audio_source, wav_path, ffmpeg=ffmpeg)
            audio_sha = _sha256_file(wav_path)
            duration_s = _probe_duration(wav_path)

            import mlx_whisper  # noqa: PLC0415

            t0 = time.monotonic()
            result = mlx_whisper.transcribe(str(wav_path), path_or_hf_repo=whisper_model)
            text = re.sub(r"\s+", " ", str(result.get("text") or "")).strip()
            lang = str(result.get("language") or "").strip().lower()
            words = re.findall(r"[^\W_]+", text, flags=re.UNICODE)
            segments = [
                {
                    "start": round(float(s.get("start", 0.0)), 3),
                    "end": round(float(s.get("end", 0.0)), 3),
                    "text": str(s.get("text") or "").strip(),
                }
                for s in (result.get("segments") or [])
                if str(s.get("text") or "").strip()
            ]
            payload = {
                "schema": "audio_reconstruct.asr.v1",
                "audio_sha256": audio_sha,
                "duration_s": round(duration_s, 3),
                "language": lang,
                "text": text,
                "word_count": len(words),
                "segments": segments,
                "whisper_model": whisper_model,
                "elapsed_s": round(time.monotonic() - t0, 2),
            }
            tmp_path = cache_dir / "asr.json.tmp"
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(asr_path)
            try:
                wav_path.unlink()
            except OSError:
                pass
            return payload
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def _call_llm_stream(llm_cfg: dict[str, str], system_prompt: str, user_prompt: str, *, timeout_s: float = 120.0) -> str:
    url = llm_cfg["base_url"].rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {llm_cfg['api_key']}",
        "Content-Type": "application/json",
    }
    use_stream = "nblol.cc" in url.lower()
    body: dict[str, Any] = {
        "model": llm_cfg["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.85,
        "stream": use_stream,
    }
    max_attempts = 3 if use_stream else 1
    last_err: Exception | None = None
    for attempt in range(max_attempts):
        try:
            if use_stream:
                chunks: list[str] = []
                stream_t0 = time.monotonic()
                with httpx.Client(timeout=timeout_s) as client:
                    with client.stream("POST", url, headers=headers, json=body) as resp:
                        if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < max_attempts:
                            time.sleep(2.5 * (attempt + 1))
                            continue
                        resp.raise_for_status()
                        for raw_line in resp.iter_lines():
                            if time.monotonic() - stream_t0 > timeout_s:
                                raise httpx.ReadTimeout("SSE total wall-clock timeout exceeded")
                            line = (raw_line or "").strip()
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                evt = json.loads(data_str)
                            except ValueError:
                                continue
                            choices = evt.get("choices") or []
                            if not choices:
                                continue
                            delta = choices[0].get("delta") or {}
                            piece = delta.get("content")
                            if isinstance(piece, str):
                                chunks.append(piece)
                text = "".join(chunks).strip()
                if not text and attempt + 1 < max_attempts:
                    time.sleep(2.5 * (attempt + 1))
                    continue
                return text

            with httpx.Client(timeout=timeout_s) as client:
                resp = client.post(url, headers=headers, json=body)
                resp.raise_for_status()
                data = resp.json()
            return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        except httpx.HTTPError as exc:
            last_err = exc
            if attempt + 1 < max_attempts:
                time.sleep(2.5 * (attempt + 1))
                continue
            raise
    if last_err is not None:
        raise last_err
    return ""


def _parse_json_scripts(raw_text: str) -> list[str]:
    text = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            items = obj.get("scripts")
            if isinstance(items, list):
                cleaned = [re.sub(r"\s+", " ", str(s)).strip() for s in items if isinstance(s, str) and len(str(s).strip()) >= 15]
                if cleaned:
                    return cleaned
        except ValueError:
            pass
    # Fallback: try JSON array directly
    a_start = text.find("[")
    a_end = text.rfind("]")
    if a_start != -1 and a_end > a_start:
        try:
            arr = json.loads(text[a_start:a_end + 1])
            if isinstance(arr, list):
                cleaned = [re.sub(r"\s+", " ", str(s)).strip() for s in arr if isinstance(s, str) and len(str(s).strip()) >= 15]
                if cleaned:
                    return cleaned
        except ValueError:
            pass
    return []


def _rewrite_scripts_cached(
    asr: dict[str, Any],
    cache_dir: Path,
    *,
    lang_tag: str,
    target_duration_s: float,
    llm_cfg: dict[str, str],
    variant_count: int = DEFAULT_SCRIPT_VARIANTS,
) -> list[str]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / ".lock"
    scripts_path = cache_dir / f"rewrites_{lang_tag}.json"
    with lock_path.open("a") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            if scripts_path.is_file():
                cached = json.loads(scripts_path.read_text(encoding="utf-8"))
                if cached.get("schema") == "audio_reconstruct.rewrites.v1" and cached.get("scripts"):
                    return list(cached["scripts"])

            source_text = asr["text"]
            approx_words = max(18, min(140, int(round(target_duration_s * 2.5))))
            system_prompt = (
                "You are a native TikTok Shop UGC copywriter. Rewrite a product voiceover script into "
                "completely original, fresh, natural spoken variations in the requested locale. "
                "Keep the same product benefits and energetic authentic UGC tone, but change sentence "
                "structure, hooks, phrasing, and vocabulary so ZERO phrases copy the original transcript "
                "verbatim. Output strictly valid JSON with a single key \"scripts\" containing an array of strings."
            )
            user_prompt = (
                f"Target locale: {lang_tag}\n"
                f"Target spoken duration per script: ~{target_duration_s:.0f} seconds (roughly {approx_words} words each).\n"
                f"Generate {variant_count} DISTINCT rewritten voiceover scripts.\n"
                "Rules:\n"
                "1. Every script must open with a different punchy 2-second hook.\n"
                "2. Keep punctuation clean for natural TTS narration (no emojis, no hashtags, no stage directions, no brackets).\n"
                "3. Do NOT repeat consecutive phrases from the original transcript.\n"
                "4. Return ONLY JSON: {\"scripts\": [\"...\", \"...\"]}\n\n"
                f"Original transcript:\n{source_text}"
            )
            t0 = time.monotonic()
            raw = _call_llm_stream(llm_cfg, system_prompt, user_prompt)
            scripts = _parse_json_scripts(raw)
            if not scripts:
                raise RuntimeError("AUDIO_REWRITE_LLM_PARSE_EMPTY")

            payload = {
                "schema": "audio_reconstruct.rewrites.v1",
                "lang_tag": lang_tag,
                "model": llm_cfg["model"],
                "source_word_count": asr["word_count"],
                "scripts": scripts,
                "elapsed_s": round(time.monotonic() - t0, 2),
            }
            tmp_path = cache_dir / f"rewrites_{lang_tag}.json.tmp"
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(scripts_path)
            return scripts
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


async def _synthesize_edge_tts_async(
    text: str,
    voice: str,
    rate: str,
    pitch: str,
    out_mp3: Path,
    *,
    timeout_s: float = 35.0,
) -> list[dict[str, Any]]:
    import edge_tts  # noqa: PLC0415

    async def _run_stream() -> list[dict[str, Any]]:
        comm = edge_tts.Communicate(text, voice=voice, rate=rate, pitch=pitch, boundary="WordBoundary")
        boundaries: list[dict[str, Any]] = []
        with out_mp3.open("wb") as fh:
            async for chunk in comm.stream():
                ctype = chunk.get("type")
                if ctype == "audio":
                    fh.write(chunk["data"])
                elif ctype in ("WordBoundary", "SentenceBoundary"):
                    offset_s = float(chunk.get("offset", 0)) / 10_000_000.0
                    dur_s = float(chunk.get("duration", 0)) / 10_000_000.0
                    token = str(chunk.get("text") or "").strip()
                    if token:
                        boundaries.append({"start": offset_s, "end": offset_s + max(0.08, dur_s), "text": token})
        return boundaries

    return await asyncio.wait_for(_run_stream(), timeout=timeout_s)


def _synthesize_edge_tts(text: str, voice: str, rate: str, pitch: str, out_mp3: Path) -> list[dict[str, Any]]:
    return asyncio.run(_synthesize_edge_tts_async(text, voice, rate, pitch, out_mp3))


def _format_ass_time(seconds: float) -> str:
    s = max(0.0, float(seconds))
    hours = int(s // 3600)
    minutes = int((s % 3600) // 60)
    secs = int(s % 60)
    cs = int(round((s - math.floor(s)) * 100))
    if cs >= 100:
        cs = 99
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def build_tiktok_ass_subtitles(
    script: str,
    boundaries: list[dict[str, Any]],
    *,
    width: int,
    height: int,
    time_scale: float,
    max_duration_s: float,
    seed: int,
    out_ass: Path,
) -> Path:
    """Create bold TikTok-native lower-third dynamic captions synchronized to TTS audio."""
    rng = random.Random(seed ^ 0x51B7171E)
    palette = SUBTITLE_PALETTES[seed % len(SUBTITLE_PALETTES)]
    font_size = max(46, int(round(min(width, height) * 0.056)))
    margin_v = int(round(height * rng.uniform(0.18, 0.23)))  # safely above TikTok bottom UI overlay
    margin_h = int(round(width * 0.08))

    chunks: list[tuple[float, float, str]] = []
    if boundaries and len(boundaries) >= 3:
        buf_words: list[str] = []
        seg_start = boundaries[0]["start"] * time_scale
        seg_end = boundaries[0]["end"] * time_scale
        for item in boundaries:
            w = item["text"]
            ws = item["start"] * time_scale
            we = item["end"] * time_scale
            if not buf_words:
                seg_start = ws
            buf_words.append(w)
            seg_end = max(seg_end, we)
            joined = " ".join(buf_words)
            ends_clause = bool(re.search(r"[.!?,;:¡¿]$", w))
            if len(buf_words) >= 4 or len(joined) >= 24 or (ends_clause and len(buf_words) >= 2):
                chunks.append((seg_start, seg_end, joined))
                buf_words = []
        if buf_words:
            chunks.append((seg_start, seg_end, " ".join(buf_words)))
    else:
        words = script.split()
        step = 4
        groups = [" ".join(words[i:i + step]) for i in range(0, len(words), step)]
        per = max(0.6, (max_duration_s - 0.3) / max(1, len(groups)))
        for idx, g in enumerate(groups):
            chunks.append((idx * per + 0.1, min(max_duration_s, (idx + 1) * per + 0.05), g))

    # Prevent overlaps and clamp inside output duration
    events: list[str] = []
    for idx, (st, en, text) in enumerate(chunks):
        st = max(0.05, min(max_duration_s - 0.15, st))
        next_st = chunks[idx + 1][0] if idx + 1 < len(chunks) else max_duration_s
        en = min(max_duration_s - 0.05, max(st + 0.22, min(en + 0.08, next_st - 0.02)))
        if en <= st or not text.strip():
            continue
        events.append(
            f"Dialogue: 0,{_format_ass_time(st)},{_format_ass_time(en)},TikTokCap,,0,0,0,,{_escape_ass_text(text.strip())}"
        )

    header = "\n".join([
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: TikTokCap,Helvetica Neue,{font_size},{palette['primary']},&H000000FF,{palette['outline']},"
        f"{palette['back']},-1,0,0,0,100,100,0,0,1,4,2,2,{margin_h},{margin_h},{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        *events,
        "",
    ])
    out_ass.write_text(header, encoding="utf-8")
    return out_ass


def _find_bgm_file(request: dict[str, Any], seed: int) -> Path | None:
    exts = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
    dirs = [Path(__file__).resolve().parent / "bgm"]
    if request.get("storage_root"):
        dirs.append(Path(request["storage_root"]) / "bgm")
    candidates: list[Path] = []
    for d in dirs:
        if d.is_dir():
            for p in sorted(d.iterdir()):
                if p.is_file() and p.suffix.lower() in exts:
                    candidates.append(p)
    if not candidates:
        return None
    return candidates[seed % len(candidates)]


def _atempo_chain(speed: float) -> str:
    """Build chained FFmpeg atempo filters for arbitrary positive ratios."""
    s = max(0.5, min(2.0, float(speed)))
    return f"atempo={s:.4f}"


def _build_tts_audio_track(
    tts_mp3: Path,
    out_m4a: Path,
    *,
    target_duration_s: float,
    bgm_path: Path | None,
    seed: int,
    ffmpeg: str = "ffmpeg",
) -> tuple[float, float]:
    """Fit TTS audio cleanly to target_duration_s, mix subtle BGM/room-tone, encode AAC 48kHz 160k."""
    tts_dur = _probe_duration(tts_mp3)
    if tts_dur <= 0.1:
        raise RuntimeError("AUDIO_TTS_EMPTY_OUTPUT")

    # Gentle tempo adjustment only if TTS significantly overshoots or undershoots
    available_s = max(1.0, target_duration_s - 0.25)
    tempo = 1.0
    if tts_dur > available_s:
        tempo = min(1.22, tts_dur / available_s)
    elif tts_dur < available_s * 0.72:
        tempo = max(0.88, tts_dur / (available_s * 0.85))
    time_scale = 1.0 / tempo

    rng = random.Random(seed ^ 0xA0D10B99)
    bgm_db = round(rng.uniform(-22.0, -18.5), 1)
    start_pad_ms = rng.randint(80, 220)

    if bgm_path is not None and bgm_path.is_file():
        # Subtle vocal-pocket EQ (-3.5dB around 1.8kHz) keeps rewritten speech crisp over BGM
        fg = (
            f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,{_atempo_chain(tempo)},"
            f"adelay={start_pad_ms}|{start_pad_ms},apad=whole_dur={target_duration_s:.3f},"
            f"atrim=0:{target_duration_s:.3f},asetpts=PTS-STARTPTS[vo];"
            f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            f"equalizer=f=1800:t=q:w=1.2:g=-3.5,volume={bgm_db}dB,"
            f"afade=t=in:st=0:d=0.6,afade=t=out:st={max(0.0, target_duration_s - 0.8):.3f}:d=0.8,"
            f"atrim=0:{target_duration_s:.3f},asetpts=PTS-STARTPTS[bg];"
            f"[vo][bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"loudnorm=I=-15:TP=-1.5:LRA=11[aout]"
        )
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(tts_mp3),
            "-stream_loop", "-1", "-i", str(bgm_path),
            "-filter_complex", fg,
            "-map", "[aout]",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-fflags", "+bitexact", "-flags:a", "+bitexact",
            str(out_m4a),
        ]
    else:
        # Clean voiceover + subtle warm room-tone floor (-46dB pink noise) so silences feel recorded, not synthetic zero
        fg = (
            f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,{_atempo_chain(tempo)},"
            f"adelay={start_pad_ms}|{start_pad_ms},apad=whole_dur={target_duration_s:.3f},"
            f"atrim=0:{target_duration_s:.3f},asetpts=PTS-STARTPTS[vo];"
            f"anoisesrc=color=pink:r=48000:a=0.0045:d={target_duration_s:.3f},"
            f"aformat=sample_rates=48000:channel_layouts=stereo,lowpass=f=2400[room];"
            f"[vo][room]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"loudnorm=I=-15:TP=-1.5:LRA=11[aout]"
        )
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(tts_mp3),
            "-filter_complex", fg,
            "-map", "[aout]",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-fflags", "+bitexact", "-flags:a", "+bitexact",
            str(out_m4a),
        ]

    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    return time_scale, start_pad_ms / 1000.0


def _build_rubberband_fallback_audio(
    audio_source: Path,
    out_m4a: Path,
    *,
    target_duration_s: float,
    bgm_path: Path | None,
    seed: int,
    ffmpeg: str = "ffmpeg",
) -> dict[str, Any]:
    """Resilient audio fingerprint breaker using rubberband tempo+pitch + 3-band EQ + afftdn + AAC."""
    rng = random.Random(seed ^ 0xF411BAC4)
    src_dur = _probe_duration(audio_source)
    # Trim a small slice from start so waveform phase never aligns with original
    trim_start = round(rng.uniform(0.35, min(1.2, max(0.36, src_dur * 0.08))), 3) if src_dur > 4.0 else 0.0
    semitones = rng.choice((-1, 1)) * round(rng.uniform(1.4, 2.1), 2)
    pitch_ratio = round(2.0 ** (semitones / 12.0), 4)
    tempo_ratio = round(rng.uniform(1.04, 1.09), 4)
    eq_low = round(rng.uniform(-2.5, 2.5), 1)
    eq_mid = round(rng.uniform(-2.0, 2.5), 1)
    eq_high = round(rng.uniform(-1.5, 3.0), 1)

    base_chain = (
        f"[0:a]atrim=start={trim_start:.3f},asetpts=PTS-STARTPTS,"
        f"aformat=sample_rates=48000:channel_layouts=stereo,"
        f"afftdn=nf=-25,"
        f"rubberband=tempo={tempo_ratio}:pitch={pitch_ratio}:formant=preserved,"
        f"equalizer=f=180:t=q:w=1.2:g={eq_low},"
        f"equalizer=f=1200:t=q:w=1.0:g={eq_mid},"
        f"equalizer=f=5500:t=q:w=1.2:g={eq_high},"
        f"apad=whole_dur={target_duration_s:.3f},atrim=0:{target_duration_s:.3f},asetpts=PTS-STARTPTS"
    )

    if bgm_path is not None and bgm_path.is_file():
        fg = (
            f"{base_chain}[main];"
            f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=-18dB,"
            f"afade=t=in:st=0:d=0.5,afade=t=out:st={max(0.0, target_duration_s - 0.7):.3f}:d=0.7,"
            f"atrim=0:{target_duration_s:.3f},asetpts=PTS-STARTPTS[bg];"
            f"[main][bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"loudnorm=I=-15:TP=-1.5:LRA=11[aout]"
        )
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(audio_source),
            "-stream_loop", "-1", "-i", str(bgm_path),
            "-filter_complex", fg,
            "-map", "[aout]",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-fflags", "+bitexact", "-flags:a", "+bitexact",
            str(out_m4a),
        ]
    else:
        fg = f"{base_chain},loudnorm=I=-15:TP=-1.5:LRA=11[aout]"
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(audio_source),
            "-filter_complex", fg,
            "-map", "[aout]",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-fflags", "+bitexact", "-flags:a", "+bitexact",
            str(out_m4a),
        ]

    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    return {
        "mode": "rubberband_fallback",
        "trim_start_s": trim_start,
        "semitones": semitones,
        "tempo_ratio": tempo_ratio,
        "eq_gains_db": [eq_low, eq_mid, eq_high],
        "bgm_used": bgm_path.name if bgm_path else None,
        "codec": "aac",
        "sample_rate": 48000,
    }


def reconstruct_audio_and_subtitles(
    *,
    audio_source: Path,
    work_dir: Path,
    cache_root: Path,
    request: dict[str, Any],
    detected_gender: str | None,
    target_duration_s: float,
    width: int,
    height: int,
    seed: int,
    ffmpeg: str = "ffmpeg",
) -> dict[str, Any]:
    """Reconstruct audio (ASR -> LLM rewrite -> Edge-TTS + ASS subtitles, or rubberband fallback)."""
    started = time.monotonic()
    out_m4a = work_dir / "reconstructed_audio.m4a"
    out_ass = work_dir / "dynamic_subtitles.ass"
    bgm_path = _find_bgm_file(request, seed)
    auto_bgm_path: Path | None = None
    bgm_meta: dict[str, Any] | None = None
    if bgm_path is not None:
        bgm_meta = {"source": "custom_bgm_file", "file": bgm_path.name}
    else:
        try:
            auto_bgm_path = work_dir / "auto_bgm.wav"
            bgm_meta = synthesize_procedural_bgm(
                auto_bgm_path,
                duration_s=target_duration_s + 0.5,
                seed=seed,
            )
            bgm_path = auto_bgm_path
        except Exception:  # noqa: BLE001 - never block compose if BGM synthesis fails
            bgm_path = None
            auto_bgm_path = None
            bgm_meta = None
    ordinal = int(request.get("ordinal") or 1)
    source_key = hashlib.sha256(
        f"{request.get('source_sha256') or request.get('rgb_sha256') or audio_source}".encode()
    ).hexdigest()[:24]
    cache_dir = Path(cache_root) / "audio_reconstruct" / source_key

    fallback_reason: str | None = None
    try:
        asr = _transcribe_cached(audio_source, cache_dir, ffmpeg=ffmpeg)
        if asr["word_count"] < MIN_SPEECH_WORDS:
            fallback_reason = f"low_speech_words:{asr['word_count']}"
        else:
            country_code = _resolve_country_code(request.get("country"), asr.get("language"))
            voice_list, lang_tag = _voice_candidates(country_code, detected_gender, seed, ordinal)
            llm_cfg = _load_llm_config(request)
            if not llm_cfg:
                fallback_reason = "llm_config_missing"
            else:
                scripts = _rewrite_scripts_cached(
                    asr,
                    cache_dir,
                    lang_tag=lang_tag,
                    target_duration_s=target_duration_s,
                    llm_cfg=llm_cfg,
                )
                chosen_script = scripts[(ordinal - 1) % len(scripts)]
                rng = random.Random(seed ^ 0xE06E7755)
                rate_pct = rng.randint(0, 9)
                pitch_hz = rng.randint(-3, 4)
                rate_str = f"+{rate_pct}%"
                pitch_str = f"{pitch_hz:+d}Hz"
                raw_mp3 = work_dir / "tts_raw.mp3"
                voice = voice_list[0]
                boundaries: list[dict[str, Any]] = []
                last_tts_err: Exception | None = None
                for attempt_idx, cand_voice in enumerate(voice_list[:3]):
                    cand_pitch = pitch_str if attempt_idx == 0 else "+0Hz"
                    try:
                        boundaries = _synthesize_edge_tts(chosen_script, cand_voice, rate_str, cand_pitch, raw_mp3)
                        if raw_mp3.is_file() and raw_mp3.stat().st_size > 1024:
                            voice = cand_voice
                            pitch_str = cand_pitch
                            last_tts_err = None
                            break
                    except Exception as exc:  # noqa: BLE001
                        last_tts_err = exc
                if last_tts_err is not None:
                    raise last_tts_err
                time_scale, pad_s = _build_tts_audio_track(
                    raw_mp3,
                    out_m4a,
                    target_duration_s=target_duration_s,
                    bgm_path=bgm_path,
                    seed=seed,
                    ffmpeg=ffmpeg,
                )
                shifted_boundaries = [
                    {
                        "start": b["start"] * time_scale + pad_s,
                        "end": b["end"] * time_scale + pad_s,
                        "text": b["text"],
                    }
                    for b in boundaries
                ]
                build_tiktok_ass_subtitles(
                    chosen_script,
                    shifted_boundaries,
                    width=width,
                    height=height,
                    time_scale=1.0,
                    max_duration_s=target_duration_s,
                    seed=seed,
                    out_ass=out_ass,
                )
                try:
                    raw_mp3.unlink()
                except OSError:
                    pass
                if auto_bgm_path is not None:
                    try:
                        auto_bgm_path.unlink()
                    except OSError:
                        pass
                return {
                    "mode": "asr_llm_edge_tts",
                    "audio_path": str(out_m4a),
                    "subtitle_path": str(out_ass),
                    "voice": voice,
                    "lang_tag": lang_tag,
                    "rate": rate_str,
                    "pitch": pitch_str,
                    "asr_language": asr.get("language"),
                    "asr_word_count": asr.get("word_count"),
                    "script_variant_index": (ordinal - 1) % len(scripts),
                    "script_preview": chosen_script[:160],
                    "bgm_used": bgm_meta or (bgm_path.name if bgm_path else None),
                    "codec": "aac",
                    "sample_rate": 48000,
                    "elapsed_s": round(time.monotonic() - started, 2),
                }
    except Exception as exc:  # noqa: BLE001 - resilient fallback ensures zero compose outages
        fallback_reason = f"{type(exc).__name__}:{str(exc)[:180]}"

    fb = _build_rubberband_fallback_audio(
        audio_source,
        out_m4a,
        target_duration_s=target_duration_s,
        bgm_path=bgm_path,
        seed=seed,
        ffmpeg=ffmpeg,
    )
    if auto_bgm_path is not None:
        try:
            auto_bgm_path.unlink()
        except OSError:
            pass
    fb["bgm_used"] = bgm_meta or fb.get("bgm_used")
    fb["audio_path"] = str(out_m4a)
    fb["subtitle_path"] = None
    fb["fallback_reason"] = fallback_reason
    fb["elapsed_s"] = round(time.monotonic() - started, 2)
    return fb
