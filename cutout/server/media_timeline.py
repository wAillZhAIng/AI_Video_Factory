"""Container-neutral exact video timeline and alpha input helpers.

These utilities are shared by review, repair and render paths. They deliberately
do not import a matting backend or an inference runner.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path


def resolve_media_tool(name: str, explicit=None) -> str:
    if explicit is not None and str(explicit) not in ('ffmpeg', 'ffprobe'):
        path = Path(explicit).expanduser()
        found = str(path) if path.is_file() else shutil.which(str(explicit))
        if not found:
            raise ValueError(f'Explicit {name} executable is unavailable')
        return str(Path(found).resolve())
    project_root = Path(__file__).resolve().parents[1]
    suffix = '.exe' if __import__('os').name == 'nt' else ''
    candidates = [project_root / 'build' / 'runtime' / (name + suffix)]
    if name == 'ffmpeg':
        candidates.append(project_root / 'node_modules' / 'ffmpeg-static' / (name + suffix))
    candidates += [Path('/opt/homebrew/bin') / name, Path('/usr/local/bin') / name,
        Path('/usr/bin') / name]
    for path in candidates:
        if path.is_file():
            return str(path.resolve())
    found = shutil.which(name)
    if found:
        return str(Path(found).resolve())
    raise ValueError(f'No project/bundled {name} is available; select an explicit executable')


def _frame_timeline(frames, stream):
    try:
        time_base = Fraction(str(stream['time_base']))
        pts = [int(frame['best_effort_timestamp']) for frame in frames]
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError('decoded integer frame timestamps/time base are unavailable') from exc
    if time_base <= 0 or not pts or any(b <= a for a, b in zip(pts, pts[1:])):
        raise ValueError('presentation timestamps must be present and strictly increasing')
    relative = [value - pts[0] for value in pts]
    durations = []
    for frame in frames:
        try:
            duration = int(frame['pkt_duration'])
            durations.append(duration if duration > 0 else None)
        except (KeyError, TypeError, ValueError):
            durations.append(None)
    last_duration = durations[-1]
    if last_duration is None:
        try:
            last_duration = int(stream.get('start_pts', pts[0])) + int(stream['duration_ts']) - pts[-1]
        except (KeyError, TypeError, ValueError):
            last_duration = None
    if last_duration is None or last_duration <= 0:
        raise ValueError('last frame duration unavailable; cannot preserve the complete presentation timeline')
    differences = [b-a for a, b in zip(relative, relative[1:])]
    classification = 'CFR_EXACT' if len(set(differences)) <= 1 else 'VFR'
    try:
        rate = Fraction(str(stream.get('r_frame_rate', '0/0')))
    except (ValueError, ZeroDivisionError):
        rate = Fraction(0)
    if classification == 'VFR' and rate > 0 and max(differences)-min(differences) <= 1:
        if all(abs(Fraction(value)-Fraction(index)/(rate*time_base)) <= 1
               for index, value in enumerate(relative)):
            classification = 'CFR_QUANTIZED'
    return {'schema': 'videofusion.frame-timeline.v1', 'time_base': str(time_base),
        'timestamp_source': 'decoded best_effort_timestamp', 'first_pts': pts[0],
        'original_pts': pts, 'relative_pts': relative,
        'relative_seconds': [float(value*time_base) for value in relative],
        'packet_durations': durations, 'last_duration_ticks': last_duration,
        'duration_seconds': float((relative[-1]+last_duration)*time_base),
        'r_frame_rate': str(stream.get('r_frame_rate', '0/0')),
        'classification': classification}


def probe_video(path, ffprobe):
    completed = subprocess.run([str(ffprobe), '-v', 'error', '-select_streams', 'v:0',
        '-count_frames', '-show_frames', '-show_entries',
        'frame=best_effort_timestamp,pkt_duration:stream=codec_name,profile,width,height,avg_frame_rate,r_frame_rate,time_base,start_pts,nb_read_frames,duration,duration_ts,pix_fmt:stream_tags=alpha_mode',
        '-of', 'json', str(path)], check=True, capture_output=True, text=True)
    streams = json.loads(completed.stdout).get('streams') or []
    if not streams:
        raise ValueError(f'no video stream in {path}')
    stream = streams[0]
    try:
        width, height = int(stream['width']), int(stream['height'])
        frames = int(stream['nb_read_frames'])
        fps = Fraction(str(stream['avg_frame_rate']))
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f'video dimensions, decoded frame count, or frame rate unavailable: {path}') from exc
    if min(width, height, frames) <= 0 or fps <= 0:
        raise ValueError(f'invalid video dimensions, decoded frame count, or frame rate: {path}')
    try:
        duration = float(stream['duration'])
    except (KeyError, TypeError, ValueError):
        duration = None
    timeline = _frame_timeline(json.loads(completed.stdout).get('frames') or [], stream)
    if len(timeline['original_pts']) != frames:
        raise ValueError(f'timestamp count does not match decoded frame count: {path}')
    pix_fmt = str(stream.get('pix_fmt', ''))
    alpha_mode = str((stream.get('tags') or {}).get('alpha_mode', ''))
    suffix = Path(path).suffix.lower()
    has_alpha = (stream.get('codec_name') == 'vp9' and alpha_mode == '1' if suffix == '.webm' else
        stream.get('codec_name') == 'prores' and stream.get('profile') in ('4444', '4444xq')
        and pix_fmt.startswith(('yuva', 'gbrap', 'rgba', 'argb', 'bgra', 'abgr')) if suffix == '.mov' else False)
    return {'codec': stream.get('codec_name'), 'profile': stream.get('profile'),
        'width': width, 'height': height, 'frames': frames, 'fps': fps,
        'fps_rational': str(stream['avg_frame_rate']), 'duration': duration,
        'pix_fmt': pix_fmt, 'alpha_mode': alpha_mode, 'has_alpha': has_alpha,
        'timeline': timeline}


def has_alpha_channel(path, ffprobe=None):
    """Check the encoded video stream declares alpha, without decoding every frame."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in {'.mov', '.webm'} or path.is_symlink() or not path.is_file():
        return False
    binary = resolve_media_tool('ffprobe', ffprobe)
    try:
        completed = subprocess.run([binary, '-v', 'error', '-select_streams', 'v:0',
            '-show_entries', 'stream=codec_name,profile,pix_fmt:stream_tags=alpha_mode',
            '-of', 'json', str(path)], check=True, capture_output=True, text=True)
        streams = json.loads(completed.stdout).get('streams') or []
    except (OSError, subprocess.CalledProcessError, ValueError, TypeError):
        return False
    if not streams:
        return False
    stream = streams[0]
    if suffix == '.webm':
        return stream.get('codec_name') == 'vp9' and str((stream.get('tags') or {}).get('alpha_mode', '')) == '1'
    return (stream.get('codec_name') == 'prores' and stream.get('profile') in ('4444', '4444xq')
        and str(stream.get('pix_fmt', '')).startswith(('yuva', 'gbrap', 'rgba', 'argb', 'bgra', 'abgr')))


def validate_timeline(source, encoded, suffix):
    for key in ('width', 'height', 'frames'):
        if encoded[key] != source[key]:
            raise RuntimeError(f'encoded {key} {encoded[key]} != source {source[key]}')
    original, actual = source['timeline'], encoded['timeline']
    if len(original['relative_pts']) != source['frames'] or len(actual['relative_pts']) != source['frames']:
        raise RuntimeError('encoded/source timestamp counts differ from complete frame count')
    source_tb, output_tb = Fraction(original['time_base']), Fraction(actual['time_base'])
    if actual['first_pts'] != 0:
        raise RuntimeError('encoded presentation timeline does not start at zero')
    if suffix == '.webm':
        if output_tb > Fraction(1, 1000):
            raise RuntimeError('WebM output timestamp quantum is coarser than one millisecond')
        tolerance, end_tolerance = output_tb / 2, output_tb
    elif suffix == '.mov':
        if output_tb.denominator != source_tb.denominator or output_tb.numerator != 1:
            raise RuntimeError('MOV timescale does not preserve the source rational time base')
        tolerance = end_tolerance = Fraction(0)
    else:
        raise RuntimeError('unsupported transparent video container')
    errors = [right*output_tb-left*source_tb for left, right in
        zip(original['relative_pts'], actual['relative_pts'])]
    if any(abs(error) > tolerance for error in errors):
        raise RuntimeError('encoded presentation timestamps differ from source')
    original_end = (original['relative_pts'][-1]+original['last_duration_ticks'])*source_tb
    actual_end = (actual['relative_pts'][-1]+actual['last_duration_ticks'])*output_tb
    if abs(actual_end-original_end) > end_tolerance:
        raise RuntimeError('encoded last-frame duration does not preserve the source presentation endpoint')
    has_alpha = (encoded['codec'] == 'vp9' and encoded['alpha_mode'] == '1' if suffix == '.webm' else
        encoded['codec'] == 'prores' and encoded['profile'] in ('4444', '4444xq')
        and encoded['pix_fmt'].startswith(('yuva', 'gbrap', 'rgba', 'argb', 'bgra', 'abgr')))
    if not has_alpha:
        raise RuntimeError('encoded video does not declare the required alpha channel')
    return {'frames': source['frames'], 'source_time_base': str(source_tb),
        'output_time_base': str(output_tb), 'max_abs_error_seconds': float(max(map(abs, errors), default=0)),
        'allowed_error_seconds': float(tolerance), 'endpoint_error_seconds': float(actual_end-original_end)}


def pts_expression(relative_pts):
    if not relative_pts or relative_pts[0] != 0:
        raise ValueError('timestamp lookup requires a nonempty zero-based timeline')
    if len(relative_pts) == 1:
        return '0', 0
    delta = relative_pts[1]
    if all(value == index*delta for index, value in enumerate(relative_pts)):
        return f'N*{delta}', 0
    def build(left, right):
        if right-left == 1:
            return str(relative_pts[left]), 0
        middle = (left+right)//2
        before, a = build(left, middle)
        after, b = build(middle, right)
        return f'if(lt(N,{middle}),{before},{after})', 1+max(a, b)
    return build(0, len(relative_pts))


def carrier_rate_for_terminal_packet(timeline, suffix):
    time_base = Fraction(timeline['time_base'])
    original_last = timeline['relative_pts'][-1] * time_base
    original_end = original_last + timeline['last_duration_ticks'] * time_base
    if suffix == '.webm':
        quantum = Fraction(1, 1000)
        def nearest(value):
            return (2*value.numerator + value.denominator) // (2*value.denominator)
        terminal_ticks = nearest(original_end/quantum) - nearest(original_last/quantum)
        if terminal_ticks <= 0:
            raise ValueError('last frame has no positive duration in the WebM timestamp quantum')
        duration = terminal_ticks*quantum
        details = {'method': 'difference of nearest source presentation-end and last-PTS millisecond ticks',
            'output_quantum': str(quantum), 'terminal_output_ticks': terminal_ticks,
            'source_terminal_duration': str(timeline['last_duration_ticks']*time_base),
            'carrier_only': True, 'reconstructs_frame_timestamps': False}
    else:
        duration = timeline['last_duration_ticks']*time_base
        details = {'method': 'exact source final packet duration', 'carrier_only': True,
            'source_terminal_duration': str(duration), 'reconstructs_frame_timestamps': False}
    return Fraction(1, 1)/duration, details


def read_frame(stream, size):
    frame = bytearray()
    while len(frame) < size:
        chunk = stream.read(size-len(frame))
        if not chunk:
            if not frame:
                return None
            raise RuntimeError(f'truncated decoded frame: {len(frame)} bytes != {size}')
        frame.extend(chunk)
    return bytes(frame)


def alpha_decoder_args(path):
    return ['-c:v', 'libvpx-vp9'] if Path(path).suffix.lower() == '.webm' else []
