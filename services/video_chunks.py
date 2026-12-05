"""Encode one video on several machines at once, then join the pieces.

A long video on one 2-core GitHub runner took about as long to encode as
it plays (an hour for an hour of 1080p). Here the output is cut into
``count`` time chunks that separate runners encode at the same time;
one more runner encodes the sound once, and a last step joins the
pieces with the concat demuxer (no re-encoding) and adds the sound.

Exactness, so the result equals a single pass:

- Every chunk runs the same ``EncodePlan`` filters on the source's own
  timestamps (``-copyts``, shifted by the same start), so all chunks
  share one constant-rate frame grid. Chunk ``i`` keeps exactly the
  output frames ``bounds[i]`` .. ``bounds[i+1] - 1`` (``trim`` cuts at
  half-frame points), so no frame is lost or doubled at a join.
- Each chunk starts with an IDR frame and uses identical x264 settings,
  so the joined H.264 stream is valid (same SPS/PPS everywhere).
- The sound is encoded in one piece (no clicks or gaps at joins) and
  placed at the same offset from the picture as a single pass would.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path

from services.video_speed_service import (
    _FHD_PIXELS,
    EncodePlan,
    VideoProbe,
    _ffmpeg_exe,
    _run,
    _run_cmd_output,
)

# Encoding speed on a GitHub 2-vCPU runner, in output frames per second
# at 1080p from an easy-to-decode source (estimates: an Apple M4 Pro
# limited to 2 threads measured medium 128, veryfast 261, superfast 322
# fps; runner cores are about 2-2.5x slower). Only a fallback: ``prepare``
# times the real pipeline on a sample (``measure_fps``), because decoding
# phone video (HEVC, 60 fps, 10-bit HDR, 4K) can cost more than encoding.
RUNNER_FPS_1080P = {
    "ultrafast": 180,
    "superfast": 130,
    "veryfast": 100,
    "faster": 70,
    "fast": 60,
    "medium": 52,
    "slow": 25,
}
# Encoding time each chunk runner may spend, so the whole job (queue,
# download, quality check, encode, join, upload) stays well under 30
# minutes. 12 minutes left too little room: a 1.5 GB compression took
# ~45 minutes end to end.
CHUNK_BUDGET_SECONDS = 6 * 60
# At most this many encode runners per job (GitHub Free runs 20 jobs at
# once; leave room for the audio job).
MAX_CHUNKS = 18
# Chunks shorter than this are not worth a runner of their own.
MIN_CHUNK_SECONDS = 60
# Seek this far before a chunk's first frame (the decoder starts at the
# keyframe before the seek point anyway; this covers sources whose
# keyframes are far apart and the frame-rate filter's look-behind).
_SEEK_MARGIN_SECONDS = 3.0

# Output seconds of the sample ``measure_fps`` encodes, and the margin
# added to the measured time (runners differ a little; the sample is
# taken from the middle of the video, which may be easier than the rest).
_SAMPLE_SECONDS = 8.0
_MEASURE_MARGIN = 1.15

_PTS_TIME_RE = re.compile(r"pts_time:\s*(-?[\d.]+)")

logger = logging.getLogger(__name__)

# The work directory that travels between runners as workflow artifacts.
WORK = Path(os.environ.get("VIDEO_WORK_DIR", "work"))
SOURCE = WORK / "source.mp4"
JOB_FILE = WORK / "job.json"  # the job, its ChunkJob and the status message
CHUNK_DIR = WORK / "chunks"
AUDIO = WORK / "audio.m4a"
OUTPUT = WORK / "output.mp4"


@dataclass
class ChunkLayout:
    """Where the chunks of one job begin and end, shared by every runner."""

    count: int
    rate: str  # output frame rate, "num/den"
    start: float  # source time that output time 0 stands for
    video_offset: float  # output time of the first picture
    audio_offset: float  # output time of the first sound sample
    has_audio: bool
    bounds: list[int] = field(default_factory=list)  # first output frame of each chunk


@dataclass
class ChunkJob:
    """Everything the chunk runners need, saved as JSON between jobs."""

    plan: EncodePlan
    layout: ChunkLayout

    def to_dict(self) -> dict:
        return {"plan": asdict(self.plan), "layout": asdict(self.layout)}

    @classmethod
    def from_dict(cls, data: dict) -> ChunkJob:
        return cls(EncodePlan(**data["plan"]), ChunkLayout(**data["layout"]))


def output_frames(plan: EncodePlan, info: VideoProbe) -> float:
    return info.duration / plan.speed * float(Fraction(plan.rate))


def max_chunks(plan: EncodePlan, info: VideoProbe) -> int:
    """The most chunks worth splitting ``plan``'s output into."""
    longest = int(info.duration / plan.speed // MIN_CHUNK_SECONDS)
    return max(1, min(MAX_CHUNKS, longest))


def workload_seconds(plan: EncodePlan, info: VideoProbe, fps: float | None = None) -> float:
    """Encode time of ``plan`` on one runner, in seconds.

    ``fps`` is the measured speed (``measure_fps``) in output frames per
    second; without it the speed is guessed from ``RUNNER_FPS_1080P``.
    """
    if not fps:
        pixels = plan.out_pixels or _FHD_PIXELS
        fps = RUNNER_FPS_1080P.get(plan.preset, RUNNER_FPS_1080P["medium"])
        fps = fps * _FHD_PIXELS / pixels
    return output_frames(plan, info) / fps


def chunk_count(plan: EncodePlan, info: VideoProbe, fps: float | None = None) -> int:
    """How many runners ``plan`` needs to stay within the time budget."""
    needed = math.ceil(workload_seconds(plan, info, fps) / CHUNK_BUDGET_SECONDS)
    return max(1, min(needed, max_chunks(plan, info)))


async def measure_fps(src: Path, plan: EncodePlan, info: VideoProbe) -> float | None:
    """Time ``plan``'s whole pipeline (decode, filters, x264) on a sample.

    Runs on the ``prepare`` runner, the same kind of machine as the chunk
    runners. Returns output frames per second (with a safety margin), or
    ``None`` if the sample could not be encoded.
    """
    out_seconds = min(_SAMPLE_SECONDS, info.duration / plan.speed)
    source_seconds = out_seconds * plan.speed
    start = max(0.0, info.duration * 0.4 - source_seconds / 2)
    began = time.monotonic()
    try:
        await _run(
            [
                _ffmpeg_exe(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                _seconds(start),
                "-t",
                _seconds(source_seconds),
                "-i",
                str(src),
                "-map",
                "0:v:0",
                "-an",
                "-vf",
                plan.vf,
                *plan.vcodec,
                "-f",
                "null",
                "-",
            ]  # fmt: skip
        )
    except Exception:  # noqa: BLE001 - fall back to the table estimate
        logger.warning("Could not time a sample of %s", src, exc_info=True)
        return None
    elapsed = (time.monotonic() - began) * _MEASURE_MARGIN
    return out_seconds * float(Fraction(plan.rate)) / max(elapsed, 0.01)


async def _first_time(src: Path, kind: str) -> float | None:
    """Timestamp of the first video frame (``"v"``) or audio frame (``"a"``)."""
    probe_filter = "showinfo" if kind == "v" else "ashowinfo"
    flag = "-vf" if kind == "v" else "-af"
    frames = "-frames:v" if kind == "v" else "-frames:a"
    text = await _run_cmd_output(
        [
            _ffmpeg_exe(),
            "-hide_banner",
            "-copyts",
            "-i",
            str(src),
            "-map",
            f"0:{kind}:0",
            flag,
            probe_filter,
            frames,
            "1",
            "-f",
            "null",
            "-",
        ]  # fmt: skip
    )
    match = _PTS_TIME_RE.search(text)
    return float(match.group(1)) if match else None


async def layout_chunks(src: Path, plan: EncodePlan, info: VideoProbe, count: int) -> ChunkLayout:
    """Split ``plan``'s output into ``count`` chunks of equal length."""
    rate = Fraction(plan.rate)
    video_first = await _first_time(src, "v") or 0.0
    audio_first = await _first_time(src, "a") if info.has_audio else None
    # ffmpeg shifts a single pass so its earliest stream starts at 0.
    start = min(video_first, audio_first) if audio_first is not None else video_first
    first_frame = round((video_first - start) / plan.speed * rate)
    total = math.ceil(info.duration / plan.speed * rate)
    bounds = [first_frame + round(i * (total - first_frame) / count) for i in range(count)]
    return ChunkLayout(
        count=count,
        rate=str(rate),
        start=start,
        video_offset=float(first_frame / rate),
        audio_offset=((audio_first - start) / plan.speed) if audio_first is not None else 0.0,
        has_audio=audio_first is not None,
        bounds=bounds,
    )


def _seconds(value: Fraction | float) -> str:
    return f"{float(value):.6f}"


async def encode_chunk(src: Path, job: ChunkJob, index: int, dest: Path) -> None:
    """Encode the picture of chunk ``index`` (no sound) into ``dest``."""
    plan, layout = job.plan, job.layout
    rate = Fraction(layout.rate)
    first = layout.bounds[index]
    last = layout.bounds[index + 1] if index + 1 < layout.count else None
    # Keep exactly the frames first .. last-1 of the shared grid. "select"
    # tests each frame's start time against half-frame points (exact);
    # "trim" (which tests frame *end* times) only stops reading the source
    # a frame after the chunk instead of decoding it to the end.
    keep = [f"gte(t\\,{_seconds((first - Fraction(1, 2)) / rate)})"] if index else []
    stop = ""
    if last is not None:
        keep.append(f"lt(t\\,{_seconds((last - Fraction(1, 2)) / rate)})")
        stop = f",trim=end={_seconds((last + 1) / rate)}"
    select = f",select='{'*'.join(keep)}'" if keep else ""
    vf = f"setpts=PTS-{_seconds(layout.start)}/TB,{plan.vf}{stop}{select},setpts=PTS-STARTPTS"
    seek = []
    if index:
        source_time = float(first / rate) * plan.speed - _SEEK_MARGIN_SECONDS
        if source_time > 0:
            seek = ["-ss", _seconds(source_time), "-noaccurate_seek"]
    await _run(
        [
            _ffmpeg_exe(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *seek,
            "-copyts",
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            vf,
            *plan.vcodec,
            str(dest),
        ]  # fmt: skip
    )


async def encode_audio(src: Path, job: ChunkJob, dest: Path) -> None:
    """Encode the whole sound once into ``dest`` (an .m4a), starting at 0."""
    plan = job.plan
    audio_filter = "asetpts=PTS-STARTPTS" + (f",{plan.af}" if plan.af else "")
    await _run(
        [
            _ffmpeg_exe(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            audio_filter,
            *plan.acodec,
            str(dest),
        ]  # fmt: skip
    )


async def join(chunks: list[Path], audio: Path | None, job: ChunkJob, dest: Path) -> None:
    """Join the encoded chunks without re-encoding and add the sound."""
    layout = job.layout
    rate = Fraction(layout.rate)
    listing = dest.with_suffix(".txt")
    lines = []
    for index, chunk in enumerate(chunks):
        lines.append(f"file '{chunk.resolve().as_posix()}'\n")
        if index + 1 < len(chunks):
            # The exact length on the frame grid: the muxer only guesses a
            # chunk's last frame duration, and the concat demuxer starts the
            # next chunk where it thinks this one ends (a 0.65 ms early join
            # makes the frame rate variable, which car players dislike).
            frames = layout.bounds[index + 1] - layout.bounds[index]
            lines.append(f"duration {_seconds(Fraction(frames) / rate)}\n")
    listing.write_text("".join(lines), encoding="utf-8")
    inputs = [
        "-itsoffset", _seconds(layout.video_offset),
        "-f", "concat", "-safe", "0", "-i", str(listing),
    ]  # fmt: skip
    maps = ["-map", "0:v:0"]
    if audio is not None:
        inputs += ["-itsoffset", _seconds(layout.audio_offset), "-i", str(audio)]
        maps += ["-map", "1:a:0"]
    await _run(
        [
            _ffmpeg_exe(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *inputs,
            *maps,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(dest),
        ]  # fmt: skip
    )


def chunk_path(index: int) -> Path:
    return CHUNK_DIR / f"chunk-{index:03d}.mp4"


def load_job_file() -> dict:
    return json.loads(JOB_FILE.read_text(encoding="utf-8"))


async def run_encode_stage(index: int) -> None:
    """Workflow stage: encode the picture of chunk ``index``."""
    chunked = ChunkJob.from_dict(load_job_file()["chunks"])
    CHUNK_DIR.mkdir(parents=True, exist_ok=True)
    await encode_chunk(SOURCE, chunked, index, chunk_path(index))


async def run_audio_stage() -> None:
    """Workflow stage: encode the whole sound once (nothing when silent)."""
    chunked = ChunkJob.from_dict(load_job_file()["chunks"])
    if chunked.layout.has_audio:
        await encode_audio(SOURCE, chunked, AUDIO)
