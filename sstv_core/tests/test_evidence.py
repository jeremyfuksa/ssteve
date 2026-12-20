"""The day-capture package is continuous, atomic and accountable."""

from __future__ import annotations

import json
import wave

import numpy as np
import pytest

from sstv_core.evidence import (
    CaptureManifest,
    EvidenceError,
    SegmentedAudioRecorder,
    extract_candidate,
)


def receiver(rate: int = 100) -> dict:
    return {
        "kind": "spyserver",
        "endpoint": "airspy.local:5555",
        "identity": "Airspy HF+",
        "frequency_hz": 14_230_000,
        "sample_rate": rate,
        "gain": 8,
        "software_revision": "deadbeef",
    }


def test_segments_rotate_without_a_gap_and_finalize_atomically(tmp_path) -> None:
    manifest = CaptureManifest(tmp_path, receiver())
    recorder = SegmentedAudioRecorder(manifest, 100, segment_seconds=1.0)
    original = np.linspace(-0.8, 0.8, 250, dtype=np.float32)

    recorder.start()
    recorder.write(original[:130])
    recorder.write(original[130:])
    recorder.stop()

    data = CaptureManifest.open(tmp_path).data
    assert [(s["start_sample"], s["end_sample"]) for s in data["segments"]] == [
        (0, 100),
        (100, 200),
        (200, 250),
    ]
    assert not list(tmp_path.glob("*.part.wav"))
    with wave.open(str(tmp_path / data["segments"][1]["file"]), "rb") as handle:
        assert handle.getnframes() == 100
    assert all(len(segment["sha256"]) == 64 for segment in data["segments"])


def test_candidate_is_durable_before_decode_and_terminal_once(tmp_path) -> None:
    manifest = CaptureManifest(tmp_path, receiver())
    candidate_id = manifest.begin_candidate(
        start_sample=10,
        mode="ScottieS2",
        vis_confidence=0.91,
        sync_evidence={"pulses": 12},
    )

    on_disk = json.loads((tmp_path / "capture.json").read_text())
    assert on_disk["candidates"][0]["status"] == "in_progress"

    manifest.finish_candidate(candidate_id, "decoded", end_sample=80, image_id="123")
    with pytest.raises(EvidenceError, match="already decoded"):
        manifest.finish_candidate(candidate_id, "decoder_failure", end_sample=90)


def test_restart_turns_an_unfinished_candidate_into_an_explanation(tmp_path) -> None:
    manifest = CaptureManifest(tmp_path, receiver())
    manifest.begin_candidate(start_sample=10, mode=None, vis_confidence=None)

    reopened = CaptureManifest.open(tmp_path)

    candidate = reopened.data["candidates"][0]
    assert candidate["status"] == "incomplete_signal"
    assert candidate["failure_class"] == "engine_restart"
    assert reopened.summary()["reconciled"] is True


def test_extract_spans_a_segment_boundary_and_keeps_provenance(tmp_path) -> None:
    manifest = CaptureManifest(tmp_path / "capture", receiver())
    recorder = SegmentedAudioRecorder(manifest, 100, segment_seconds=1.0)
    recorder.start()
    recorder.write(np.linspace(-0.5, 0.5, 300, dtype=np.float32))
    recorder.stop()
    candidate_id = manifest.begin_candidate(
        start_sample=90,
        mode="MartinM1",
        vis_confidence=0.95,
        sync_evidence={"pulses": 20},
    )
    manifest.finish_candidate(
        candidate_id,
        "decoded",
        end_sample=210,
        image_path="accepted.png",
        snr_db=12.5,
    )

    output = tmp_path / "fixture.wav"
    metadata = extract_candidate(
        manifest.root,
        candidate_id,
        output,
        leader_seconds=0.2,
        tail_seconds=0.3,
        license_status="private",
        independent_result={"decoder": "MMSSTV", "result": "Martin M1"},
    )

    with wave.open(str(output), "rb") as handle:
        assert handle.getnframes() == 170
    assert metadata["source_capture"] == manifest.data["capture_id"]
    assert metadata["accepted_ssteve_render"] == "accepted.png"
    assert metadata["independent_decoder_result"]["decoder"] == "MMSSTV"
    assert metadata["license_status"] == "private"


def test_summary_reconciles_only_terminal_classes(tmp_path) -> None:
    manifest = CaptureManifest(tmp_path, receiver())
    decoded = manifest.begin_candidate(start_sample=1, mode="Robot36", vis_confidence=1.0)
    manifest.finish_candidate(decoded, "decoded", end_sample=2)
    pending = manifest.begin_candidate(start_sample=3, mode=None, vis_confidence=None)

    assert manifest.summary()["reconciled"] is False
    manifest.finish_candidate(pending, "false_detection", end_sample=4)
    assert manifest.summary()["reconciled"] is True
    assert "Counts reconcile: yes" in manifest.human_report()
