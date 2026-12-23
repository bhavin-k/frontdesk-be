import sys
import wave
from array import array
from math import ceil, sqrt
from pathlib import Path

from recruitment.common.models.database import Row
from recruitment.core.errors import AppError
from recruitment.modules.screening.services.word_timing import MAX_RECORDING_BYTES

WAVEFORM_BINS = 240
QUIET_RMS = 0.006


def recording_waveform(path: Path) -> Row:
    try:
        if path.stat().st_size > MAX_RECORDING_BYTES:
            raise AppError("RECORDING_TOO_LARGE", "The recording is too large to visualize.", 422)
        with wave.open(str(path), "rb") as audio:
            channels, frames, rate = audio.getnchannels(), audio.getnframes(), audio.getframerate()
            if channels not in (1, 2) or audio.getsampwidth() != 2 or not frames or not rate:
                raise AppError("RECORDING_FORMAT", "Audio visualization is unavailable.", 422)
            levels: list[list[float]] = [[] for _ in range(channels)]
            interval = ceil(frames / WAVEFORM_BINS)
            for _ in range(ceil(frames / interval)):
                samples = array("h", audio.readframes(interval))
                if sys.byteorder != "little":
                    samples.byteswap()
                for channel, values in enumerate(levels):
                    track = samples[channel::channels]
                    rms = (
                        sqrt(sum(sample * sample for sample in track) / len(track)) if track else 0
                    )
                    values.append(round(rms / 32768, 4))
    except (wave.Error, EOFError, OSError) as error:
        raise AppError("RECORDING_FORMAT", "Audio visualization is unavailable.", 422) from error
    names = ("candidate", "agent") if channels == 2 else ("recording",)
    quiet = [all(value < QUIET_RMS for value in moment) for moment in zip(*levels, strict=True)]
    return {
        "duration_seconds": frames / rate,
        "tracks": [
            {
                "speaker": name,
                "levels": values,
                "active_percent": round(100 * sum(v >= QUIET_RMS for v in values) / len(values)),
            }
            for name, values in zip(names, levels, strict=True)
        ],
        "quiet": quiet,
        "quiet_percent": round(100 * sum(quiet) / len(quiet)),
    }
