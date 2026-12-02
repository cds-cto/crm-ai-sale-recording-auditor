# ******** external import
import configparser
import mimetypes
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from os import path
from typing import List

import requests


@dataclass
class Utterance:
    start: float  # seconds from the start of the recording
    end: float
    speaker: int
    text: str


@dataclass
class TranscriptResult:
    duration: int  # whole seconds
    utterances: List[Utterance] = field(default_factory=list)

    @property
    def has_speech(self) -> bool:
        return any(u.text.strip() for u in self.utterances)


def format_timestamp(seconds: float) -> str:
    """125.4 -> '02:05', 3725 -> '1:02:05' (same format the auditor quotes back)."""
    total = int(seconds or 0)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class DeepgramService:
    """
    Speech-to-text with speaker diarization via the Deepgram pre-recorded API.
    Replaces the transcription step that used to run inside the n8n workflow.

    config.ini:
        [DEEPGRAM]
        API_KEY = <deepgram api key>
        MODEL = nova-3          ; optional
        LANGUAGE = en           ; optional ("multi" for English/Spanish code-switching)
        TIMEOUT_SECONDS = 600   ; optional
    """

    LISTEN_URL = "https://api.deepgram.com/v1/listen"
    MAX_ATTEMPTS = 3

    def __init__(self, config_file: str, config_name: str = "DEEPGRAM"):
        current_folder = path.dirname(path.abspath(__file__))
        config = configparser.ConfigParser()
        config.read(path.join(current_folder, config_file))

        if not config.has_section(config_name) or not config.get(
            config_name, "API_KEY", fallback=""
        ).strip():
            raise ValueError(
                f"Missing [{config_name}] API_KEY in {config_file} - "
                "a Deepgram API key is required to transcribe recordings."
            )

        self.api_key = config.get(config_name, "API_KEY").strip()
        self.model = config.get(config_name, "MODEL", fallback="nova-3").strip()
        self.language = config.get(config_name, "LANGUAGE", fallback="en").strip()
        self.timeout = config.getint(config_name, "TIMEOUT_SECONDS", fallback=600)

    # ********************************************************************************************************
    # Public
    # ********************************************************************************************************
    def transcribe(self, audio_url: str, file_name: str = "") -> TranscriptResult:
        """
        Transcribe a recording by URL. Deepgram fetches the URL itself; if it
        can't (e.g. the link isn't reachable from Deepgram), the audio is
        downloaded here and uploaded instead.
        """
        try:
            payload = self._post(json_body={"url": audio_url})
        except DeepgramRemoteFetchError as e:
            print(f"   -> Deepgram could not fetch the URL ({e}); uploading the audio instead...")
            audio_bytes = self._download(audio_url)
            content_type = mimetypes.guess_type(file_name or "")[0] or "audio/mpeg"
            payload = self._post(data=audio_bytes, content_type=content_type)

        return self._parse(payload)

    @staticmethod
    def build_transcript_text(result: TranscriptResult, file_name: str) -> str:
        """Same layout as the transcripts n8n stored (viewable via the transcript link)."""
        header = [
            "TRANSCRIPT",
            f"Original File: {file_name}",
            f"Transcribed: {datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')}",
            f"Duration: {format_timestamp(result.duration)}",
            "=" * 50,
            "",
        ]
        return "\n".join(header) + "\n" + DeepgramService.build_dialogue(result)

    @staticmethod
    def build_dialogue(result: TranscriptResult) -> str:
        """Timestamped, speaker-labelled lines - the text sent to the compliance audit."""
        return "\n\n".join(
            f"[{format_timestamp(u.start)}] Speaker {u.speaker}: {u.text.strip()}"
            for u in result.utterances
            if u.text.strip()
        )

    # ********************************************************************************************************
    # Internals
    # ********************************************************************************************************
    def _params(self) -> dict:
        return {
            "model": self.model,
            "language": self.language,
            "smart_format": "true",
            "punctuate": "true",
            "diarize": "true",
            "utterances": "true",
        }

    def _post(self, json_body: dict = None, data: bytes = None, content_type: str = None) -> dict:
        headers = {"Authorization": f"Token {self.api_key}"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        else:
            headers["Content-Type"] = content_type

        last_error = None
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                response = requests.post(
                    self.LISTEN_URL,
                    params=self._params(),
                    headers=headers,
                    json=json_body,
                    data=data,
                    timeout=(10, self.timeout),
                )
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last_error = f"connection error: {e}"
            else:
                if response.status_code == 200:
                    return response.json()

                body = response.text[:500]
                if response.status_code == 400 and json_body is not None and (
                    "REMOTE_CONTENT" in body or "remote" in body.lower()
                ):
                    raise DeepgramRemoteFetchError(body)
                if response.status_code in (401, 402, 403):
                    # Bad/expired key or no credit - affects every recording, not just this one
                    raise RuntimeError(f"Deepgram auth/billing error {response.status_code}: {body}")
                if response.status_code not in (408, 429) and response.status_code < 500:
                    # The audio itself was rejected (corrupt, unsupported, too large) - retrying won't help
                    raise DeepgramAudioError(f"Deepgram rejected the audio ({response.status_code}): {body}")
                last_error = f"HTTP {response.status_code}: {body}"

            if attempt < self.MAX_ATTEMPTS:
                wait = 5 * attempt
                print(f"   -> Deepgram attempt {attempt} failed ({last_error}); retrying in {wait}s...")
                time.sleep(wait)

        raise RuntimeError(f"Deepgram failed after {self.MAX_ATTEMPTS} attempts: {last_error}")

    def _download(self, audio_url: str) -> bytes:
        response = requests.get(audio_url, timeout=(10, 300))
        if response.status_code != 200:
            raise RuntimeError(f"Downloading recording failed with HTTP {response.status_code}")
        return response.content

    @staticmethod
    def _parse(payload: dict) -> TranscriptResult:
        duration = int(round(float(payload.get("metadata", {}).get("duration") or 0)))
        results = payload.get("results", {}) or {}

        utterances = [
            Utterance(
                start=float(u.get("start") or 0),
                end=float(u.get("end") or 0),
                speaker=int(u.get("speaker") or 0),
                text=u.get("transcript") or "",
            )
            for u in (results.get("utterances") or [])
        ]

        # Fallback: no utterances returned -> use the plain channel transcript
        if not utterances:
            try:
                text = results["channels"][0]["alternatives"][0]["transcript"]
            except (KeyError, IndexError, TypeError):
                text = ""
            if text.strip():
                utterances = [Utterance(start=0.0, end=float(duration), speaker=0, text=text)]

        return TranscriptResult(duration=duration, utterances=utterances)


class DeepgramRemoteFetchError(Exception):
    """Deepgram could not download the audio from the URL it was given."""


class DeepgramAudioError(Exception):
    """Deepgram rejected this recording's audio (permanent for this file)."""
