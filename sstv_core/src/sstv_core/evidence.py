"""Durable evidence for unattended receive sessions.

A capture directory is deliberately boring: ordinary WAV segments plus one
JSON manifest.  The manifest is replaced atomically after every meaningful
change, and a candidate is written before decoding starts.  A power loss can
therefore damage only the open ``.part`` segment; it cannot erase the rest of
the day or leave a detected transmission silently absent from the ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
import wave
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

import numpy as np

TERMINAL_CLASSES: Final = (
    "decoded",
    "unsupported_mode",
    "false_detection",
    "incomplete_signal",
    "stream_failure",
    "decoder_failure",
)


def utc_now() -> str:
    """Return an unambiguous UTC timestamp."""
    return datetime.now(timezone.utc).isoformat()


def sha256(path: Path) -> str:
    """Hash a file without reading a day capture into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class EvidenceError(RuntimeError):
    """An evidence package is missing, inconsistent, or no longer writable."""


class CaptureManifest:
    """Atomic manifest and candidate ledger for one unattended run."""

    FILENAME = "capture.json"

    def __init__(self, root: Path | str, receiver: dict[str, Any] | None = None) -> None:
        self.root = Path(root).expanduser().resolve()
        self.path = self.root / self.FILENAME
        self._lock = threading.RLock()
        self.data: dict[str, Any]
        self.root.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
            self._recover_interrupted_candidates()
        else:
            if receiver is None:
                raise EvidenceError(f"No evidence manifest at {self.path}")
            self.data = {
                "schema_version": 1,
                "capture_id": str(uuid4()),
                "started_at": utc_now(),
                "ended_at": None,
                "receiver": receiver,
                "segments": [],
                "candidates": [],
                "recording_error": None,
            }
            self._save()

    @classmethod
    def open(cls, root: Path | str) -> CaptureManifest:
        """Open an existing package and reconcile an interrupted candidate."""
        return cls(root)

    def _save(self) -> None:
        payload = json.dumps(self.data, indent=2, sort_keys=True) + "\n"
        temporary = self.path.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    def _recover_interrupted_candidates(self) -> None:
        changed = False
        for candidate in self.data.get("candidates", []):
            if candidate.get("status") == "in_progress":
                candidate.update(
                    status="incomplete_signal",
                    ended_at=utc_now(),
                    failure_class="engine_restart",
                    detail="The engine stopped before this candidate reached a terminal result.",
                )
                changed = True
        if changed:
            self._save()

    @property
    def current_sample(self) -> int:
        """Absolute audio offset after the last finalized segment."""
        segments = self.data.get("segments", [])
        return int(segments[-1]["end_sample"]) if segments else 0

    def add_segment(self, segment: dict[str, Any]) -> None:
        """Append one closed, checksummed segment."""
        with self._lock:
            segments = self.data["segments"]
            if segments and int(segment["start_sample"]) != int(segments[-1]["end_sample"]):
                raise EvidenceError("Segment sample offsets are not continuous")
            segments.append(segment)
            self._save()

    def begin_candidate(
        self,
        *,
        start_sample: int,
        mode: str | None,
        vis_confidence: float | None,
        sync_evidence: dict[str, Any] | None = None,
    ) -> str:
        """Write a candidate before the decoder is allowed to proceed."""
        candidate_id = str(uuid4())
        with self._lock:
            self.data["candidates"].append(
                {
                    "id": candidate_id,
                    "created_at": utc_now(),
                    "ended_at": None,
                    "start_sample": int(start_sample),
                    "end_sample": None,
                    "status": "in_progress",
                    "mode": mode,
                    "vis_confidence": vis_confidence,
                    "sync_evidence": sync_evidence or {},
                    "segment_ids": [],
                    "image_id": None,
                    "image_path": None,
                    "rsv": None,
                    "snr_db": None,
                    "fskid": None,
                    "detail": None,
                }
            )
            self._save()
        return candidate_id

    def finish_candidate(
        self,
        candidate_id: str,
        status: str,
        *,
        end_sample: int,
        **facts: Any,
    ) -> None:
        """Give a candidate exactly one terminal classification."""
        if status not in TERMINAL_CLASSES:
            raise EvidenceError(f"Unknown terminal candidate class: {status}")
        with self._lock:
            candidate = next(
                (c for c in self.data["candidates"] if c["id"] == candidate_id),
                None,
            )
            if candidate is None:
                raise EvidenceError(f"Unknown candidate {candidate_id}")
            if candidate["status"] != "in_progress":
                raise EvidenceError(
                    f"Candidate {candidate_id} is already {candidate['status']}"
                )
            candidate.update(
                status=status,
                ended_at=utc_now(),
                end_sample=int(end_sample),
                **facts,
            )
            candidate["segment_ids"] = self.segment_ids_for(
                int(candidate["start_sample"]), int(end_sample)
            )
            self._save()

    def segment_ids_for(self, start_sample: int, end_sample: int) -> list[str]:
        """Return every segment overlapping an absolute sample range."""
        return [
            segment["id"]
            for segment in self.data["segments"]
            if int(segment["end_sample"]) > start_sample
            and int(segment["start_sample"]) < end_sample
        ]

    def note_recording_error(self, message: str) -> None:
        """Stop claiming that raw evidence is intact."""
        with self._lock:
            self.data["recording_error"] = {
                "at": utc_now(),
                "message": message,
                "suggested_action": "Free disk space or choose another capture folder.",
            }
            self._save()

    def close(self) -> None:
        """Mark the declared capture window closed."""
        with self._lock:
            for candidate in self.data["candidates"]:
                if candidate.get("end_sample") is not None:
                    candidate["segment_ids"] = self.segment_ids_for(
                        int(candidate["start_sample"]), int(candidate["end_sample"])
                    )
            self.data["ended_at"] = utc_now()
            self._save()

    def summary(self) -> dict[str, Any]:
        """Return reconciled machine-readable counts."""
        candidates = self.data.get("candidates", [])
        counts = Counter(candidate["status"] for candidate in candidates)
        terminal = sum(counts[name] for name in TERMINAL_CLASSES)
        return {
            "capture_id": self.data["capture_id"],
            "started_at": self.data["started_at"],
            "ended_at": self.data.get("ended_at"),
            "receiver": self.data["receiver"],
            "segments": len(self.data.get("segments", [])),
            "candidates": len(candidates),
            "terminal_candidates": terminal,
            "counts": {name: counts[name] for name in TERMINAL_CLASSES},
            "in_progress": counts["in_progress"],
            "reconciled": len(candidates) == terminal and counts["in_progress"] == 0,
            "recording_error": self.data.get("recording_error"),
        }

    def human_report(self) -> str:
        """Render a concise report without losing the machine-readable file."""
        summary = self.summary()
        lines = [
            f"Capture {summary['capture_id']}",
            f"Window: {summary['started_at']} to {summary['ended_at'] or 'still open'}",
            f"Segments: {summary['segments']}",
            f"Candidates: {summary['candidates']}",
        ]
        lines.extend(
            f"  {name.replace('_', ' ')}: {summary['counts'][name]}"
            for name in TERMINAL_CLASSES
        )
        lines.append(f"Counts reconcile: {'yes' if summary['reconciled'] else 'NO'}")
        if summary["recording_error"]:
            lines.append(f"Evidence failure: {summary['recording_error']['message']}")
        return "\n".join(lines)


class SegmentedAudioRecorder:
    """Non-blocking PCM recorder with atomic, bounded WAV segments."""

    def __init__(
        self,
        manifest: CaptureManifest,
        sample_rate: int,
        segment_seconds: float = 900.0,
        queue_blocks: int = 128,
    ) -> None:
        if sample_rate <= 0 or segment_seconds <= 0:
            raise ValueError("sample rate and segment length must be positive")
        self.manifest = manifest
        self.sample_rate = sample_rate
        self.segment_samples = max(1, int(sample_rate * segment_seconds))
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=queue_blocks)
        self._thread: threading.Thread | None = None
        self._running = False
        self._failed = False
        self._dropped_blocks = 0
        self._absolute_sample = manifest.current_sample
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        """The evidence package directory, for recorder-compatible reporting."""
        return self.manifest.root

    @property
    def duration_sec(self) -> float:
        """Audio duration accepted across all segments."""
        return self.current_sample / self.sample_rate

    @property
    def current_sample(self) -> int:
        """Absolute sample offset accepted by the recorder."""
        with self._lock:
            return self._absolute_sample

    @property
    def dropped_blocks(self) -> int:
        return self._dropped_blocks

    @property
    def preserving_evidence(self) -> bool:
        return self._running and not self._failed and self._dropped_blocks == 0

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._write_loop, name="segmented-audio-recorder", daemon=True
        )
        self._thread.start()

    def write(self, audio: np.ndarray) -> None:
        """Queue audio without making the receive thread wait on disk."""
        if not self._running or self._failed or len(audio) == 0:
            return
        pcm = bytes(
            (np.clip(np.asarray(audio), -1.0, 1.0) * 32767.0)
            .astype("<i2")
            .tobytes()
        )
        try:
            self._queue.put_nowait(pcm)
            with self._lock:
                self._absolute_sample += len(pcm) // 2
        except queue.Full:
            self._dropped_blocks += 1
            self._fail("The recording writer fell behind and dropped audio.")

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout=10.0)

    def _fail(self, message: str) -> None:
        if self._failed:
            return
        self._failed = True
        self.manifest.note_recording_error(message)

    def _write_loop(self) -> None:
        handle: wave.Wave_write | None = None
        part: Path | None = None
        segment_start = self.manifest.current_sample
        written = 0
        started_at = datetime.now(timezone.utc)

        def open_segment() -> None:
            nonlocal handle, part, written, started_at, segment_start
            segment_start += written
            written = 0
            started_at = datetime.now(timezone.utc)
            stamp = started_at.strftime("%Y%m%dT%H%M%S.%fZ")
            part = self.manifest.root / f"audio-{stamp}.part.wav"
            handle = wave.open(str(part), "wb")
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(self.sample_rate)

        def close_segment() -> None:
            nonlocal handle, part
            if handle is None or part is None:
                return
            handle.close()
            handle = None
            if written == 0:
                part.unlink(missing_ok=True)
                return
            final = part.with_name(part.name.replace(".part.wav", ".wav"))
            os.replace(part, final)
            ended_at = started_at + timedelta(seconds=written / self.sample_rate)
            self.manifest.add_segment(
                {
                    "id": str(uuid4()),
                    "file": final.name,
                    "sha256": sha256(final),
                    "start_utc": started_at.isoformat(),
                    "end_utc": ended_at.isoformat(),
                    "start_sample": segment_start,
                    "end_sample": segment_start + written,
                    "sample_rate": self.sample_rate,
                    "frames": written,
                }
            )

        try:
            open_segment()
            while True:
                block = self._queue.get()
                if block is None:
                    break
                cursor = 0
                frames = len(block) // 2
                while frames:
                    room = self.segment_samples - written
                    take = min(room, frames)
                    if handle is None:
                        raise EvidenceError("Recording segment was not open")
                    handle.writeframes(block[cursor : cursor + take * 2])
                    cursor += take * 2
                    frames -= take
                    written += take
                    if written == self.segment_samples:
                        close_segment()
                        open_segment()
            close_segment()
        except (OSError, wave.Error) as exc:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            self._fail(f"I couldn't continue writing capture audio: {exc}")


def extract_candidate(
    root: Path | str,
    candidate_id: str,
    output: Path | str,
    *,
    leader_seconds: float = 2.0,
    tail_seconds: float = 4.0,
    license_status: str,
    independent_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract one candidate by manifest offsets, with VIS/FSKID context."""
    manifest = CaptureManifest.open(root)
    candidate = next(
        (c for c in manifest.data["candidates"] if c["id"] == candidate_id),
        None,
    )
    if candidate is None:
        raise EvidenceError(f"Unknown candidate {candidate_id}")
    if candidate.get("end_sample") is None:
        raise EvidenceError("The candidate is not terminal yet")
    if license_status not in {"redistributable", "private", "redacted"}:
        raise EvidenceError("license_status must be redistributable, private, or redacted")

    rate = int(manifest.data["receiver"]["sample_rate"])
    wanted_start = max(0, int(candidate["start_sample"]) - int(leader_seconds * rate))
    wanted_end = int(candidate["end_sample"]) + int(tail_seconds * rate)
    output_path = Path(output).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with wave.open(str(output_path), "wb") as destination:
        destination.setnchannels(1)
        destination.setsampwidth(2)
        destination.setframerate(rate)
        for segment in manifest.data["segments"]:
            start = int(segment["start_sample"])
            end = int(segment["end_sample"])
            if end <= wanted_start or start >= wanted_end:
                continue
            with wave.open(str(manifest.root / segment["file"]), "rb") as source:
                local_start = max(0, wanted_start - start)
                local_end = min(end, wanted_end) - start
                source.setpos(local_start)
                destination.writeframes(source.readframes(local_end - local_start))

    metadata = {
        "schema_version": 1,
        "file": output_path.name,
        "sha256": sha256(output_path),
        "source_capture": manifest.data["capture_id"],
        "source_candidate": candidate_id,
        "source_offset_samples": wanted_start,
        "utc": candidate["created_at"],
        "frequency_hz": manifest.data["receiver"].get("frequency_hz"),
        "sample_rate": rate,
        "mode_evidence": {
            "mode": candidate.get("mode"),
            "vis_confidence": candidate.get("vis_confidence"),
            "sync": candidate.get("sync_evidence"),
        },
        "signal_conditions": {
            "snr_db": candidate.get("snr_db"),
            "rsv": candidate.get("rsv"),
        },
        "license_status": license_status,
        "accepted_ssteve_render": candidate.get("image_path"),
        "independent_decoder_result": independent_result,
    }
    metadata_path = output_path.with_suffix(output_path.suffix + ".json")
    metadata_path.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")
    return metadata


def stitch_capture(root: Path | str, output: Path | str) -> Path:
    """Materialize ordered segments as one WAV for the normal scan path."""
    manifest = CaptureManifest.open(root)
    rate = int(manifest.data["receiver"]["sample_rate"])
    output_path = Path(output).expanduser().resolve()
    with wave.open(str(output_path), "wb") as destination:
        destination.setnchannels(1)
        destination.setsampwidth(2)
        destination.setframerate(rate)
        expected = 0
        for segment in manifest.data["segments"]:
            if int(segment["start_sample"]) != expected:
                raise EvidenceError("Capture segments are not continuous")
            path = manifest.root / segment["file"]
            if sha256(path) != segment["sha256"]:
                raise EvidenceError(f"Checksum mismatch for {path.name}")
            with wave.open(str(path), "rb") as source:
                if source.getframerate() != rate:
                    raise EvidenceError(f"Sample-rate mismatch in {path.name}")
                destination.writeframes(source.readframes(source.getnframes()))
            expected = int(segment["end_sample"])
    return output_path
