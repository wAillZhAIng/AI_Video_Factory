"""Pure FFmpeg/FFprobe contracts shared by active Factory rendering paths.

This module deliberately owns no model, Comfy, Jianying, or queue operation.
It contains only deterministic media identity and timeline checks required by
the Factory-owned VideoFusion compositor and Alpha preview generator.  Keeping
these helpers outside the retired Comfy foreground worker prevents the active
background path from importing a cutout implementation merely to validate
already-produced RGB/Alpha media.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from fractions import Fraction
from pathlib import Path

from app.integrations.videofusion_contract import automatic_handoff_evidence_valid


def digest(path: Path) -> str:
    """Return the SHA-256 of one immutable-on-read media or evidence file."""
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def command(arguments, timeout=1800):
    """Run one local media tool without a shell and fail with bounded detail."""
    process = subprocess.run(arguments, shell=False, capture_output=True, check=False, timeout=timeout)
    if process.returncode:
        raise RuntimeError(Path(arguments[0]).name + ": " + process.stderr.decode(errors="replace")[-1500:])
    return process.stdout


def probe(path, count=True):
    """Read the media shape needed for full-decode/timeline contracts."""
    arguments = ["ffprobe", "-v", "error"] + (["-count_packets"] if count else [])
    data = json.loads(command(arguments + ["-show_streams", "-show_format", "-of", "json", str(path)]))
    video = next(stream for stream in data["streams"] if stream["codec_type"] == "video")
    rate = video.get("avg_frame_rate") if video.get("avg_frame_rate") not in (None, "0/0") else video["r_frame_rate"]
    frames = int(video.get("nb_frames") or video.get("nb_read_packets") or 0)
    duration = float(video["duration"]) if video.get("duration") else (
        frames / float(Fraction(rate)) if frames else float(data["format"].get("duration") or 0)
    )
    return {
        "width": video["width"], "height": video["height"], "fps": float(Fraction(rate)), "fps_rational": rate,
        "r_frame_rate": video.get("r_frame_rate"), "duration": duration,
        "container_duration": float(data["format"].get("duration") or 0), "frame_count": frames,
        "codec": video.get("codec_name"), "pix_fmt": video.get("pix_fmt"),
        "rotation": next((entry.get("rotation", 0) for entry in video.get("side_data_list", []) if "rotation" in entry), 0),
        "audio": [{key: stream.get(key) for key in ("codec_name", "sample_rate", "channels", "start_time", "duration")}
                  for stream in data["streams"] if stream["codec_type"] == "audio"],
        "video_start_time": video.get("start_time"),
    }


def frame_timestamps(path):
    packet_data = json.loads(command([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
        "-show_entries", "packet=pts_time", "-of", "json", str(path),
    ]))
    packets = packet_data.get("packets") or []
    if packets and all(pkt.get("pts_time") is not None for pkt in packets):
        return sorted(float(pkt["pts_time"]) for pkt in packets)
    data = json.loads(command([
        "ffprobe", "-v", "error", "-threads", "0", "-select_streams", "v:0", "-show_frames",
        "-show_entries", "frame=best_effort_timestamp_time,pkt_duration_time", "-of", "json", str(path),
    ]))
    return [float(frame["best_effort_timestamp_time"]) for frame in data["frames"] if frame["best_effort_timestamp_time"]]


def decoded_frame_hashes(path, pixel_format):
    """Hash every decoded video frame without involving a foreground model.

    The Jianying-return receipt needs a durable pixel-level binding between its
    lossless RGB/Alpha masters and the Factory asset it registers.  This helper
    deliberately lives with the neutral media contract rather than with the
    retired Comfy worker: it only invokes FFmpeg's ``framehash`` muxer.
    """
    output = command([
        "ffmpeg", "-v", "error", "-xerror", "-threads", "0", "-i", str(path), "-map", "0:v:0", "-an",
        "-pix_fmt", pixel_format, "-fps_mode", "passthrough", "-f", "framehash", "-hash", "sha256", "-",
    ])
    return [line.split(",")[-1].strip() for line in output.decode().splitlines()
            if line and not line.startswith("#")]


def decode_verify(path):
    command(["ffmpeg", "-v", "error", "-xerror", "-threads", "0", "-i", str(path), "-map", "0:v:0", "-an", "-f", "null", "-"])


def decode_verify_fast(path, *, duration: float = 0.0):
    """Verify container + head/tail video & audio decode on freshly encoded Tier-B MP4 outputs."""
    command(["ffmpeg", "-v", "error", "-xerror", "-threads", "0", "-t", "3", "-i", str(path),
             "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-"])
    if duration and float(duration) > 6.0:
        tail_seek = f"{max(0.0, float(duration) - 3.0):.3f}"
        command(["ffmpeg", "-v", "error", "-xerror", "-threads", "0", "-ss", tail_seek, "-i", str(path),
                 "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-"])


def verify_composition_audio(mother, composition):
    def evidence(path):
        pcm = command(["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0", "-f", "hash", "-hash", "sha256", "-"]).decode().strip()
        data = json.loads(command(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets", "-show_entries", "packet=data_hash", "-show_data_hash", "sha256", "-of", "json", str(path)]))
        return pcm, [packet["data_hash"] for packet in data["packets"]]

    source_pcm, source_packets = evidence(mother)
    output_pcm, output_packets = evidence(composition)
    if source_pcm != output_pcm or source_packets != output_packets:
        raise RuntimeError("composition_mother_audio_content_mismatch")
    return {"source": "mother_rgb", "pcm_sha256": source_pcm, "packet_count": len(source_packets),
            "packets_identical": True, "pcm_identical": True}


def video_packet_timestamps(path):
    data = json.loads(command(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-show_packets", "-show_entries", "stream=time_base:packet=pts,dts,duration", "-of", "json", str(path)]))
    tick = Fraction(data["streams"][0]["time_base"])
    packets = data.get("packets", [])
    if not packets or any(any(type(packet.get(key)) is not int for key in ("pts", "dts", "duration")) for packet in packets):
        raise RuntimeError("composition_packet_clock_unknown")
    return [{"pts": Fraction(packet["pts"]) * tick, "dts": Fraction(packet["dts"]) * tick,
             "duration": Fraction(packet["duration"]) * tick} for packet in packets], tick


def verify_composition_decode_clock(path, media):
    packets, tick = video_packet_timestamps(path)
    step = 1 / Fraction(media["fps_rational"])
    initial = packets[0]["dts"]
    if (len(packets) != media["frame_count"] or initial > packets[0]["pts"]
            or any(abs(packet["dts"] - initial - index * step) > tick or packet["dts"] > packet["pts"]
                   or abs(packet["duration"] - step) > tick for index, packet in enumerate(packets))):
        raise RuntimeError("composition_decode_clock_mismatch")
    serial = [{key: str(value) for key, value in packet.items()} for packet in packets]
    return {"policy": "continuous-decode-clock-v1", "packet_count": len(packets), "initial_dts": str(initial),
            "packet_timestamps_sha256": hashlib.sha256(json.dumps(serial, sort_keys=True).encode()).hexdigest(),
            "continuous_dts_verified": True, "dts_not_later_than_pts": True}


def verify_reconstructed_composition(composition, source, output, *, expected_size, expected_fps=30.0):
    """Validate a Tier-B reconstructed composition (30fps, 9:16/16:9, hook/speed edited, AAC audio)."""
    if (output["width"], output["height"]) != tuple(expected_size) or output["codec"] != "h264":
        raise RuntimeError("reconstructed_composition_video_format_invalid")
    if not output.get("frame_count") or output["frame_count"] <= 0:
        raise RuntimeError("reconstructed_composition_zero_frames")
    if not output.get("duration") or output["duration"] < 0.3:
        raise RuntimeError("reconstructed_composition_duration_invalid")
    if abs(float(output["fps"]) - float(expected_fps)) > 1.5:
        raise RuntimeError("reconstructed_composition_fps_invalid")
    audio_codec = None
    if source.get("audio"):
        if len(output.get("audio") or []) != 1:
            raise RuntimeError("reconstructed_composition_audio_missing")
        audio_codec = output["audio"][0].get("codec_name")
        if audio_codec != "aac":
            raise RuntimeError(f"reconstructed_composition_audio_codec_invalid:{audio_codec}")
    return {
        "policy": "reconstructed-tier-b-v2",
        "reconstructed": True,
        "frame_count": int(output["frame_count"]),
        "fps": round(float(output["fps"]), 3),
        "duration": round(float(output["duration"]), 3),
        "width": int(output["width"]),
        "height": int(output["height"]),
        "audio_codec": audio_codec,
    }


def verify_composition_timeline(composition, source, output):
    if (output["frame_count"] != source["frame_count"] or abs(output["fps"] - source["fps"]) > .001
            or abs(output["duration"] - source["frame_count"] / source["fps"]) > 1 / source["fps"]):
        raise RuntimeError("composition_time_alignment_failed")
    if source["video_start_time"] is None or output["video_start_time"] is None:
        raise RuntimeError("composition_video_origin_unknown")
    origin = float(source["video_start_time"])
    if abs(float(output["video_start_time"]) - origin) > .000001:
        raise RuntimeError("composition_video_origin_mismatch")
    timestamps = frame_timestamps(composition)
    if len(timestamps) != source["frame_count"] or any(abs(timestamp - origin - index / source["fps"]) > .0015 for index, timestamp in enumerate(timestamps)):
        raise RuntimeError("composition_frame_clock_mismatch")
    if source["audio"]:
        if len(output["audio"]) != len(source["audio"]):
            raise RuntimeError("composition_audio_missing")
        for before, after in zip(source["audio"], output["audio"]):
            if before["start_time"] is None or after["start_time"] is None:
                raise RuntimeError("composition_audio_origin_unknown")
            if abs(float(before["start_time"]) - float(after["start_time"])) > 1 / int(before["sample_rate"]) + .000001:
                raise RuntimeError("composition_audio_origin_mismatch")
    decode_clock = verify_composition_decode_clock(composition, source)
    return {"video_origin_s": origin, "video_origin_identical": True, "audio_origins_identical": bool(source["audio"]),
            "frame_count": len(timestamps), "frame_timestamps_sha256": hashlib.sha256(json.dumps(timestamps).encode()).hexdigest(),
            "all_frame_timestamps_verified": True, "decode_clock": decode_clock}


def presentation_timestamps_verify(rgb, alpha, media):
    rgb_pts, alpha_pts = frame_timestamps(rgb), frame_timestamps(alpha)
    if rgb_pts != alpha_pts or len(rgb_pts) != media["frame_count"]:
        raise RuntimeError("foreground_presentation_timestamps_mismatch")
    if any(abs(timestamp - index / media["fps"]) > .0015 for index, timestamp in enumerate(rgb_pts)):
        raise RuntimeError("foreground_cfr_presentation_timestamps_failed")


def paired_verify(rgb, alpha, media):
    rgb_media, alpha_media = probe(rgb), probe(alpha)
    for checked, candidate in ((rgb_media, rgb), (alpha_media, alpha)):
        if any(checked[key] != media[key] for key in ("width", "height", "frame_count")) or abs(checked["fps"] - media["fps"]) > .001:
            raise RuntimeError("foreground_alignment_failed")
        if abs(checked["frame_count"] / checked["fps"] - media["frame_count"] / media["fps"]) > 1 / media["fps"]:
            raise RuntimeError("foreground_duration_failed")
        decode_verify(candidate)
    if rgb_media["codec"] != "ffv1" or alpha_media["codec"] != "ffv1" or alpha_media["pix_fmt"] != "gray16le":
        raise RuntimeError("foreground_lossless_contract_failed")
    presentation_timestamps_verify(rgb, alpha, media)
    return rgb_media, alpha_media


def composition_mother_identity(person, reference, media):
    manifest = json.loads(Path(reference["manifest_path"]).read_text())
    source_sha256 = manifest["source_sha256"]
    if person.get("source_system") == "VideoFusionStudio":
        proof = reference.get("videofusion_handoff") or {}
        original_hash = reference.get("source_sha256")
        approved_handoff = proof.get("schema") == "videofusion.person-approved.v1"
        automatic_handoff = automatic_handoff_evidence_valid(
            proof,
            source_sha256=original_hash,
            rgb_sha256=person.get("sha256"),
            alpha_sha256=reference.get("alpha_sha256"),
        )
        if (not (approved_handoff or automatic_handoff) or manifest.get("workflow_source") != "videofusion_studio"
                or manifest.get("videofusion_handoff") != proof or manifest.get("bound_source_asset_id") != proof.get("source_asset_id")
                or proof.get("source_asset_id") != reference.get("source_asset_id") or not original_hash
                or proof.get("source_sha256") != original_hash or proof.get("bound_source_sha256") != original_hash
                or manifest.get("bound_source_sha256") != original_hash or source_sha256 != proof.get("input_rgb_sha256")
                or manifest.get("alpha_source_sha256") != proof.get("input_alpha_sha256")
                or manifest["rgb_sha256"] != proof.get("registered_rgb_sha256") or manifest["alpha_sha256"] != proof.get("registered_alpha_sha256")
                or not reference.get("manifest_sha256") or digest(Path(reference["manifest_path"])) != reference["manifest_sha256"]
                or digest(Path(manifest["bound_source_path"])) != original_hash):
            raise ValueError("composition_videofusion_source_binding_mismatch")
        source_sha256 = original_hash
    if (source_sha256 != reference.get("source_sha256") or manifest["rgb_sha256"] != person["sha256"]
            or manifest["alpha_sha256"] != reference["alpha_sha256"] or not manifest.get("full_decode_verified")):
        raise ValueError("composition_mother_manifest_mismatch")
    claims_audio = bool(reference.get("source_audio_path") or manifest.get("source_audio_path") or manifest.get("rgb_media", {}).get("audio"))
    if claims_audio and not media["audio"]:
        raise ValueError("composition_mother_audio_missing")
    return {"source_sha256": source_sha256,
            "audio": {"source": "mother_rgb", "rgb_sha256": person["sha256"]} if media["audio"] else {"source": None}}
