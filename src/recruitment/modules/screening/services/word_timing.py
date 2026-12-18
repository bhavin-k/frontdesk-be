"""Word offsets from the exact recording played in the dashboard."""

import re
import unicodedata
import wave
from array import array
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from io import BytesIO
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from recruitment.common.models.database import Row
from recruitment.core.errors import ProviderError

ENDPOINT = "https://api.sarvam.ai/speech-to-text/job/v1"
TRACKS = ("candidate", "agent")
MAX_RECORDING_BYTES = 120 * 1024 * 1024


def split_recording(path: Path) -> dict[str, bytes]:
    if path.stat().st_size > MAX_RECORDING_BYTES:
        raise ProviderError("RECORDING_TOO_LARGE")
    with wave.open(str(path), "rb") as audio:
        if audio.getnchannels() != len(TRACKS) or audio.getsampwidth() != 2:
            raise ProviderError("RECORDING_FORMAT")
        frame_rate = audio.getframerate()
        samples = array("h", audio.readframes(audio.getnframes()))
    result = {}
    for channel, speaker in enumerate(TRACKS):
        buffer = BytesIO()
        with wave.open(buffer, "wb") as mono:
            mono.setnchannels(1)
            mono.setsampwidth(2)
            mono.setframerate(frame_rate)
            mono.writeframes(samples[channel :: len(TRACKS)].tobytes())
        result[f"{speaker}.wav"] = buffer.getvalue()
    return result


def normalized_word(word: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKC", word).casefold()
        if unicodedata.category(char)[0] in {"L", "N", "M"}
    )


def align_words(turns: list[Row], tracks: dict[str, list[Row]]) -> dict[int, list[Row]]:
    words: dict[int, list[Row]] = defaultdict(list)
    for speaker, timed in tracks.items():
        originals = [
            (turn["sequence_no"], index, token)
            for turn in turns
            if turn["speaker"] == speaker
            for index, raw in enumerate(re.split(r"(\s+)", turn["turn_text"]))
            if (token := normalized_word(raw))
        ]
        heard = [
            (normalized_word(item["text"]), item.get("start"), item.get("end"))
            for item in timed
            if isinstance(item.get("text"), str)
        ]
        original_tokens, heard_tokens = [word[2] for word in originals], [word[0] for word in heard]
        original_count, heard_count = Counter(original_tokens), Counter(heard_tokens)
        matcher = SequenceMatcher(None, original_tokens, heard_tokens, autojunk=False)
        for left, right, length in matcher.get_matching_blocks():
            for offset in range(length):
                sequence, index, token = originals[left + offset]
                if length == 1 and (original_count[token] != 1 or heard_count[token] != 1):
                    continue
                _, start, end = heard[right + offset]
                if (
                    isinstance(start, int | float)
                    and isinstance(end, int | float)
                    and isfinite(start)
                    and isfinite(end)
                    and 0 <= start < end
                ):
                    words[sequence].append(
                        {
                            "index": index,
                            "start_ms": round(start * 1000),
                            "end_ms": round(end * 1000),
                        }
                    )
    return dict(words)


class SarvamWordTiming:
    def __init__(self, api_key: str, timeout: float) -> None:
        self.key = api_key
        self.timeout = timeout

    def request(self, method: str, endpoint: str, body: Row | None = None) -> Row:
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
                response = client.request(
                    method,
                    ENDPOINT + endpoint,
                    headers={"api-subscription-key": self.key},
                    json=body,
                )
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ProviderError(
                "WORD_TIMING_REQUEST", retryable=status in {408, 429} or status >= 500
            ) from None
        except (httpx.RequestError, ValueError):
            raise ProviderError("WORD_TIMING_UNAVAILABLE", retryable=True) from None
        if not isinstance(data, dict):
            raise ProviderError("WORD_TIMING_RESPONSE")
        return data

    def transfer(
        self,
        url: str,
        content: bytes | None = None,
        *,
        azure: bool = False,
    ) -> httpx.Response:
        address = urlsplit(url)
        host = address.hostname or ""
        if (
            address.scheme != "https"
            or address.username
            or address.password
            or not (
                host.endswith(".blob.core.windows.net")
                or host == "storage.googleapis.com"
                or host.endswith(".storage.googleapis.com")
                or re.fullmatch(r"(?:[a-z0-9.-]+\.)?s3(?:\.[a-z0-9-]+)?\.amazonaws\.com", host)
            )
        ):
            raise ProviderError("WORD_TIMING_STORAGE")
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
                if content is None:
                    response = client.get(url)
                else:
                    headers = {"Content-Type": "audio/wav"}
                    if azure:
                        headers["x-ms-blob-type"] = "BlockBlob"
                    response = client.put(url, headers=headers, content=content)
                response.raise_for_status()
        except httpx.HTTPError:
            raise ProviderError("WORD_TIMING_TRANSFER", retryable=True) from None
        return response

    def submit(self, path: Path, language: str) -> str:
        tracks = split_recording(path)
        job_id = self.request(
            "POST",
            "",
            {
                "job_parameters": {
                    "model": "saaras:v4",
                    "mode": "codemix",
                    "language_code": language,
                    "timestamp_granularity": "word",
                }
            },
        )["job_id"]
        if not isinstance(job_id, str) or not re.fullmatch(r"[\w-]{1,120}", job_id):
            raise ProviderError("WORD_TIMING_RESPONSE")
        links = self.request("POST", "/upload-files", {"job_id": job_id, "files": list(tracks)})
        azure = str(links.get("storage_container_type", "")).startswith("Azure")
        for name, content in tracks.items():
            self.transfer(links["upload_urls"][name]["file_url"], content, azure=azure)
        self.request("POST", f"/{job_id}/start")
        return job_id

    def collect(self, job_id: str) -> dict[str, list[Row]] | None:
        status = self.request("GET", f"/{job_id}/status")
        state = status.get("job_state")
        if state in {"Accepted", "Pending", "Running"}:
            return None
        if state not in {"Completed", "PartiallyCompleted"}:
            raise ProviderError("WORD_TIMING_FAILED")
        outputs = {
            detail["inputs"][0]["file_name"]: detail["outputs"][0]["file_name"]
            for detail in status.get("job_details", [])
            if detail["inputs"] and detail["outputs"]
        }
        if not outputs:
            raise ProviderError("WORD_TIMING_FAILED")
        links = self.request(
            "POST", "/download-files", {"job_id": job_id, "files": list(outputs.values())}
        )
        tracks = {}
        for speaker in TRACKS:
            if filename := outputs.get(f"{speaker}.wav"):
                result = self.transfer(links["download_urls"][filename]["file_url"]).json()
                tracks[speaker] = result.get("words") or []
        return tracks
