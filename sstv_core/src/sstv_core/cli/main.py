"""Command-line interface for SSTeVe SSTV operations.

Provides decode and encode operations with verbose/JSON logging modes
for accessibility (screen reader compatibility).
"""

from __future__ import annotations

import argparse
import json
import logging
import string
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np
    import soundfile as sf

    from sstv_core.decode.fsk_decoder import FSKIDResult
    from sstv_core.sdr.spyserver.client import SpyServerError

from sstv_core.sdr.bands import BAND_PRESETS, FM_BANDS

logger = logging.getLogger(__name__)


# Level thresholds and their wording live in audio/levels.py: the API
# needs the same judgement, and one copy of a measured threshold is enough.
from sstv_core.audio.levels import DEAF_RMS, describe_level  # noqa: E402


def stall_should_end_listen(failure: SpyServerError | None) -> bool:
    """Whether a stream failure means to stop listening now.

    Any failure does. Whatever went wrong -- the server went silent, the
    link dropped, the peer reset -- more audio is not coming, and waiting
    out the timeout only buys a longer recording of a ring buffer that
    stopped changing.

    This exists because the CLI used to read `stream_failure` only after
    the decode returned, which is at --timeout. A 4-hour 40m run on
    2026-08-19 lost its stream at 27 minutes, kept "listening" to a frozen
    buffer for another 3.5 hours, and reported the right error at the
    wrong time. A frozen session and a quiet band looked identical.
    """
    return failure is not None


def _deaf_receiver_action(src: Any) -> str:
    """Suggest what to try when the input never rose above the deaf threshold.

    "Raise the gain" is only useful if there is gain left to raise. On an
    Airspy HF+ the ladder tops out at index 8, so a session that already
    ran at 8 was told to turn a knob that was against its stop -- and sent
    looking at the receiver while the actual fault was upstream of it.
    At the ceiling the antenna is the next thing to suspect, so say that
    instead.
    """
    gain = getattr(src, "resolved_gain", None)
    maximum = getattr(src, "max_gain", None)

    if gain is None:
        return "Raise --gain and try again."
    if maximum is None or gain < maximum:
        return f"Raise --gain (I used {gain}) and try again."
    return (
        f"--gain {gain} is already this device's maximum, so the gain isn't "
        f"the problem. Check the antenna, its connection, and that the "
        f"receiver is tuned to a band that's actually open."
    )


class JSONFormatter(logging.Formatter):
    """JSON log formatter for screen reader accessibility."""

    def format(self, record: logging.LogRecord) -> str:
        """Format log record as JSON."""
        log_data = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "message": record.getMessage(),
        }

        # Add extra fields if present
        if hasattr(record, "event_type"):
            log_data["event"] = record.event_type
        if hasattr(record, "progress"):
            log_data["progress"] = record.progress
        if hasattr(record, "data"):
            log_data.update(record.data)

        return json.dumps(log_data)


def setup_logging(verbose: bool = False, json_mode: bool = False) -> None:
    """Configure logging based on CLI mode.

    Args:
        verbose: Enable verbose logging (DEBUG level)
        json_mode: Use JSON formatter for screen readers

    """
    level = logging.DEBUG if verbose else logging.INFO

    # Create console handler
    handler = logging.StreamHandler(sys.stderr)

    formatter: logging.Formatter
    if json_mode:
        # JSON mode for screen readers
        formatter = JSONFormatter()
    else:
        # Human-readable format
        formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        )

    handler.setFormatter(formatter)

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.addHandler(handler)


def log_event(event_type: str, **kwargs: Any) -> None:
    """Log an event with optional JSON data.

    Args:
        event_type: Type of event (vis_detected, scanline_update, etc.)
        **kwargs: Additional event data

    """
    # Create log record with extra attributes
    extra = {"event_type": event_type, "data": kwargs}
    logger.info(f"{event_type}: {kwargs}", extra=extra)


def cmd_decode(args: argparse.Namespace) -> int:
    """Execute decode command.

    Args:
        args: Parsed command-line arguments

    Returns:
        Exit code (0 = success)

    """
    from sstv_core.audio.device_manager import AudioDeviceManager

    # A tuning flag means the SDR path even without --spyserver itself:
    # --band and --frequency are only meaningful there, so decoding from a
    # sound card instead would be a lie. --gain deliberately does NOT
    # count -- it's a SpyServer setting, but on its own it's too weak a
    # signal of intent to hijack a --file or --device run.
    wants_spyserver = bool(
        args.spyserver or args.band is not None or args.frequency is not None
    )
    if wants_spyserver:
        if args.file or args.device:
            log_event(
                "error",
                message="I can only listen to one source at a time.",
                suggested_action="Use --spyserver, --device, or --file -- not more than one.",
            )
            return 1
        return _decode_spyserver(args)

    if args.gain is not None and (args.file or args.device):
        # Saying so beats silently ignoring it: --gain is a SpyServer
        # setting and does nothing on a file or sound-card decode.
        log_event(
            "warning",
            message="--gain only applies to --spyserver, so I'm ignoring it here.",
        )

    if args.file:
        return _decode_file(args)

    if not args.device:
        # No source named at all. A stored SpyServer host is a real
        # answer to "listen to what?", so use it before complaining --
        # that's the point of saving one.
        if _spyserver_settings()["host"]:
            return _decode_spyserver(args)
        log_event(
            "error",
            message="I need either --device or --file to decode",
            suggested_action=(
                "Pass --device, --file, or --spyserver -- or save a server "
                "as spyserver.host in your settings."
            ),
        )
        return 1

    log_event("decode_start", mode=args.mode, device=args.device)

    # Get audio devices
    device_mgr = AudioDeviceManager()
    devices = device_mgr.list_all_devices()

    if not devices:
        log_event("error", message="Can't find any audio devices")
        return 1

    # Select device. --device is guaranteed non-empty here: the guard above
    # already returned when neither --device nor --file was given.
    selected_device = next((d for d in devices if d.id == args.device), None)
    if not selected_device:
        log_event(
            "error",
            message=f"Can't find device '{args.device}'",
            available_devices=[d.id for d in devices],
        )
        return 1

    log_event("device_selected", device_id=selected_device.id, device_name=selected_device.name)

    device_index = device_mgr.get_device_index(selected_device.id)
    return _decode_live(args, device_index)


def _decode_live(args: argparse.Namespace, device_index: int | None) -> int:
    """Decode from a live audio device through the real RX pipeline.

    Same RXManager the API server uses: VIS auto-detect (or forced --mode),
    bandpass, sync detection, per-mode decode, image save. (Until
    2026-08-08 the CLI's device path was an honest not-wired-up error; long
    before that it fabricated success events.)
    """
    import asyncio
    import shutil

    from sstv_core.audio.stream_manager import AudioStreamManager
    from sstv_core.decode.rx_manager import RXManager

    save_directory = (
        Path(args.output).resolve().parent if args.output else Path.home() / "sstv_images"
    )
    rx = RXManager(
        stream_manager=AudioStreamManager(),
        save_directory=save_directory,
    )

    def on_progress(progress) -> None:
        log_event(
            "rx_progress",
            state=progress.state.value,
            mode=progress.mode,
            line=progress.current_line,
            total=progress.total_lines,
            percent=round(progress.percent_complete, 1),
        )

    rx.set_progress_callback(on_progress)

    try:
        result = asyncio.run(
            rx.receive(
                input_device_index=device_index,
                mode=args.mode,
                timeout_sec=float(args.timeout),
                save_image=True,
                callsign=None,
            )
        )
    except KeyboardInterrupt:
        log_event("decode_stopped", message="Stopped by user.")
        return 130
    except Exception as exc:
        log_event(
            "error",
            message="Live decode failed.",
            detail=str(exc),
            suggested_action="Check the audio device with list-devices.",
        )
        return 1

    if result is None:
        log_event(
            "error",
            message="I didn't hear an SSTV transmission before the timeout.",
            suggested_action="Check the frequency and input level, or raise --timeout.",
        )
        return 2

    output = Path(args.output) if args.output else Path(result)
    if args.output and Path(result) != output:
        shutil.move(str(result), str(output))

    log_event("decode_complete", output_path=str(output))
    return 0


#: What SpyServerSettings gives us when there's no database to read.
#: Mirrors the model's own defaults (config/manager.py SpyServerSettings);
#: an empty host means "the operator hasn't saved one".
_SPYSERVER_CONFIG_DEFAULTS: dict[str, Any] = {
    "host": "",
    "port": 5555,
    "frequency_hz": 14_230_000,
    # None, not 0: 0 is a legal gain and a deaf one, so "unset" has to be
    # its own value. The source derives a gain from the device's ladder.
    "gain": None,
    "stall_timeout_sec": 5.0,
}


def _read_spyserver_config() -> dict[str, Any]:
    """Read stored SpyServer settings, following DSPManager's pattern.

    Synchronous where DSPManager._read_decode_config is async -- the CLI
    has no event loop -- but the same shape: a defaults dict, one
    ConfigManager, dot-notation keys, and the documented defaults when
    there's no usable database.
    """
    import os

    from sstv_core.config.manager import ConfigManager
    from sstv_core.database import init_database

    _engine, session_factory = init_database(db_path=os.environ.get("SSTVE_DB_PATH"))
    with session_factory() as db_session:
        config = ConfigManager(db_session)
        return {
            key: config.get(f"spyserver.{key}", default)
            for key, default in _SPYSERVER_CONFIG_DEFAULTS.items()
        }


def _spyserver_settings() -> dict[str, Any]:
    """Return stored settings, or the defaults when the database can't be read.

    A config failure must never stop a command that specified everything
    on the command line, so this never raises -- callers that genuinely
    need a stored value (an absent --spyserver) fail later, on the empty
    host, with an error that names the real problem.
    """
    try:
        return _read_spyserver_config()
    except Exception as exc:
        logger.warning("Couldn't read stored SpyServer settings: %s", exc)
        return dict(_SPYSERVER_CONFIG_DEFAULTS)


def _resolve_spyserver_target(
    args: argparse.Namespace, stored: dict[str, Any]
) -> tuple[str, int, int] | None:
    """Resolve the target to (host, port, frequency_hz).

    Flags always win; stored settings fill whatever a flag didn't specify,
    so an operator who saved a host and frequency once can just run
    `decode`. Returns None when nothing names a target we can tune; the
    error has already been logged.

    --band is validated here rather than with argparse `choices=`, which
    aborts the process with SystemExit(2) before main() can return an exit
    code or say anything in our voice.
    """
    if args.spyserver:
        host, _, port_text = args.spyserver.partition(":")
        if not host:
            log_event(
                "error",
                message="I need a hostname for --spyserver.",
                suggested_action="Pass --spyserver host or --spyserver host:port.",
            )
            return None
        try:
            port = int(port_text) if port_text else int(stored["port"])
        except ValueError:
            log_event(
                "error",
                message=f"I couldn't read '{port_text}' as a port number.",
                suggested_action=(
                    "Use --spyserver host:port, for example sdr.example.com:5555."
                ),
            )
            return None
    else:
        host = str(stored["host"])
        port = int(stored["port"])
        # --usb needs no host at all, and demanding one sent an operator
        # with a radio in hand off to configure a server they were not
        # using.
        if not host and not getattr(args, "usb", False):
            log_event(
                "error",
                message="I don't know which server to connect to.",
                suggested_action=(
                    "Pass --spyserver host:port, connect a USB radio and use "
                    "--usb, or save a server in your settings as "
                    "spyserver.host."
                ),
            )
            return None

    if not 1 <= port <= 65535:
        log_event(
            "error",
            message=f"Port {port} is outside the range I can connect to.",
            suggested_action="Use a port between 1 and 65535.",
        )
        return None

    # A cheap sanity check only. The authoritative range is the device's
    # own maximum_gain_index, which doesn't arrive until connect(), so
    # SpyServerSource._resolve_gain does the real check and names the
    # actual range. This one just keeps obvious nonsense off the wire
    # without a round trip -- unvalidated, -1 raised a bare struct.error
    # (which is NOT a ValueError) and 99999 went silently onto the wire.
    if args.gain is not None and not 0 <= args.gain <= 63:
        log_event(
            "error",
            message=f"I can't set the gain to {args.gain}.",
            suggested_action=(
                "Use a gain index of 0 or more; your device's real upper "
                "limit is reported once I connect."
            ),
        )
        return None

    if args.frequency is not None:
        frequency = args.frequency
        if not 0 <= frequency <= 4_294_967_295:
            log_event(
                "error",
                message=f"I can't tune {frequency} Hz.",
                suggested_action="Give --frequency in Hz, for example 14230000 for 20m.",
            )
            return None
    elif args.band is not None:
        band = args.band.lower()
        if band in FM_BANDS:
            log_event(
                "error",
                message=f"I can't listen on {args.band} yet -- it's FM, and I only demodulate SSB.",
                suggested_action=(
                    "Use an HF band for now: " + ", ".join(sorted(BAND_PRESETS)) + "."
                ),
            )
            return None
        if band not in BAND_PRESETS:
            log_event(
                "error",
                message=f"I don't know a calling frequency for '{args.band}'.",
                suggested_action=(
                    "Try one of: "
                    + ", ".join(sorted(BAND_PRESETS))
                    + " -- or give --frequency in Hz."
                ),
            )
            return None
        frequency = BAND_PRESETS[band]
    else:
        # Neither flag given: the stored frequency, whose own default is
        # the 20m calling frequency.
        frequency = int(stored["frequency_hz"])

    return host, port, frequency


def _decode_spyserver(args: argparse.Namespace) -> int:
    """Decode from a SpyServer network stream.

    Same RXManager the sound-card path uses: the source is swapped, the
    decode stack is not.
    """
    import asyncio
    import shutil

    from sstv_core.decode.rx_manager import RXManager
    from sstv_core.sdr import source as source_module
    from sstv_core.sdr.spyserver.client import SpyServerError, StreamStalledError

    stored = _spyserver_settings()
    target = _resolve_spyserver_target(args, stored)
    if target is None:
        return 1
    host, port, frequency = target

    # Flag beats stored setting; None from both means "nobody chose", and
    # SpyServerSource derives one from the device's own gain ladder once
    # it has connected. Passing 0 here instead would be the deaf default
    # issue #90 is about.
    stored_gain = stored["gain"]
    gain = args.gain if args.gain is not None else (
        int(stored_gain) if stored_gain is not None else None
    )

    save_directory = (
        Path(args.output).resolve().parent if args.output else Path.home() / "sstv_images"
    )
    save_directory.mkdir(parents=True, exist_ok=True)

    # Looked up on the module at call time, not bound at import: the tests
    # substitute SpyServerSource here, and a direct import would give them
    # the real class and a real socket.
    record_path = getattr(args, "record", None)
    capture_dir = getattr(args, "capture_dir", None)
    if record_path and capture_dir:
        log_event(
            "error",
            message="Choose one evidence format, not both.",
            suggested_action="Use --capture-dir for a segmented day or --record for one WAV.",
        )
        return 1
    # Recording implies an overnight listen, so it also turns off quitting at
    # the first picture. Nothing else changes: without --record this is the
    # single-shot decode it has always been.
    continuous = record_path is not None or capture_dir is not None

    # A USB radio is the same pipeline with a different transport: the
    # client is injected and SpyServerSource never builds a network one.
    # Typed as the protocol, not the concrete class: SpyServerSource takes
    # any _Client, and annotating it here is what lets a second radio type
    # be added without touching this call.
    usb_client: source_module._Client | None = None
    if getattr(args, "usb", False):
        from sstv_core.sdr.airspyhf import AirspyHFClient, AirspyHFError

        try:
            usb_client = AirspyHFClient()
        except AirspyHFError as exc:
            log_event(
                "error",
                message=exc.message,
                suggested_action=exc.suggested_action,
            )
            return 1

    src = source_module.SpyServerSource(
        host="" if usb_client is not None else host,
        port=port,
        frequency_hz=frequency,
        gain=gain,
        # No flag for this one -- config is its only route in.
        stall_timeout_sec=float(stored["stall_timeout_sec"]),
        monitor_port=getattr(args, "monitor_stream", None),
        record_path=record_path,
        capture_dir=capture_dir,
        segment_seconds=float(getattr(args, "segment_minutes", 15.0)) * 60.0,
        client=usb_client,
    )
    log_event(
        "decode_start",
        mode=args.mode,
        source="usb" if usb_client is not None else f"{host}:{port}",
        frequency_hz=frequency,
        gain=gain if gain is not None else "auto",
    )

    # RXManager starts the source itself. Starting it here too would build
    # a second ring buffer that RXManager then replaces -- the audio would
    # land in the discarded one.
    rx = RXManager(stream_manager=src, save_directory=save_directory)

    # The loudest level seen while listening. The timeout message needs it:
    # "I heard nothing" and "I heard noise but no SSTV" call for different
    # advice, and only a measurement separates them. Peak rather than last,
    # so one quiet moment can't mask a band that was alive earlier.
    loudest_listening_rms = 0.0

    # The monitor's port is only known after RXManager has started the
    # source -- with --monitor-stream 0 the OS assigns it. The first
    # progress callback is the earliest point it can be read, and the
    # flag says the number is "reported once bound", so report it there.
    monitor_reported = False
    # Latched so a stream that fails mid-listen is announced once rather
    # than on every progress tick until cancellation takes effect.
    stall_reported = False
    active_candidate: str | None = None

    def evidence_recorder():
        from sstv_core.evidence import SegmentedAudioRecorder

        recorder = getattr(src, "audio_recorder", None)
        return recorder if isinstance(recorder, SegmentedAudioRecorder) else None

    def finish_candidate(status: str, **facts: Any) -> None:
        nonlocal active_candidate
        recorder = evidence_recorder()
        if recorder is None or active_candidate is None:
            return
        recorder.manifest.finish_candidate(
            active_candidate,
            status,
            end_sample=recorder.current_sample,
            **facts,
        )
        active_candidate = None

    def on_progress(progress) -> None:
        nonlocal loudest_listening_rms, monitor_reported, stall_reported, active_candidate
        if not monitor_reported:
            # getattr, not attribute access: the source here is duck-typed
            # (AudioStreamManager is the other implementation, and tests
            # substitute their own), and only SpyServerSource carries a
            # monitor. A bare src.audio_monitor turned every such source
            # into a failed decode.
            monitor = getattr(src, "audio_monitor", None)
            if monitor is not None:
                monitor_reported = True
                log_event(
                    "monitor_stream",
                    port=monitor.port,
                    sample_rate=src.sample_rate,
                    encoding="pcm_s16le",
                    channels=1,
                )
        listening = progress.state.value == "listening"

        if progress.state.value == "vis_detected" and active_candidate is None:
            recorder = evidence_recorder()
            if recorder is not None:
                active_candidate = recorder.manifest.begin_candidate(
                    start_sample=max(0, recorder.current_sample - 2 * recorder.sample_rate),
                    mode=progress.mode,
                    vis_confidence=float(progress.mode_confidence),
                    sync_evidence={"detector": "correlation_vis"},
                )
                log_event(
                    "candidate_detected",
                    candidate_id=active_candidate,
                    mode=progress.mode,
                    vis_confidence=round(float(progress.mode_confidence), 3),
                )

        # A stalled stream is caught here rather than after the decode.
        # The client detects it correctly and latches it, but the report
        # below only runs once the decode returns -- at --timeout. That
        # gap let a 4-hour run listen to a frozen buffer for 3.5 hours
        # (2026-08-19, 40m). Cancelling hands control to the same
        # reporting path, which still tells a stall from a disconnect.
        if listening and stall_should_end_listen(src.stream_failure):
            if not stall_reported:
                stall_reported = True
                log_event(
                    "stream_ended",
                    message="The stream stopped, so I'm ending the session here.",
                    detail=(
                        "Waiting out the timeout would only record a buffer "
                        "that stopped changing."
                    ),
                    elapsed_sec=round(progress.elapsed_sec, 1),
                )
                asyncio.get_running_loop().create_task(rx.cancel())
            return

        rms = getattr(progress.audio_levels, "rms", None)
        if listening and rms is not None:
            loudest_listening_rms = max(loudest_listening_rms, float(rms))
            # Its own event, not a field on rx_progress: this is the line
            # the operator watches during a long listen, and log_event
            # keeps it structured for --json screen-reader output.
            # `signal_level`, not `level`: JSONFormatter already emits
            # `level` for the log severity, and reusing the name
            # overwrote INFO with "silent" -- a screen reader parsing
            # severity would have read the audio reading instead.
            log_event(
                "listening_level",
                signal_level=describe_level(float(rms)),
                rms=round(float(rms), 6),
                elapsed_sec=round(progress.elapsed_sec, 1),
            )
            return

        log_event(
            "rx_progress",
            state=progress.state.value,
            mode=progress.mode,
            line=progress.current_line,
            total=progress.total_lines,
            percent=round(progress.percent_complete, 1),
        )

    rx.set_progress_callback(on_progress)

    result: Path | None = None
    decoded_paths: list[Path] = []
    try:
        if continuous:
            # --record means an overnight session, and a session that quit at
            # the first picture would record a few minutes of a whole night.
            # --timeout becomes a wall-clock deadline for the run rather than
            # for one image: each pass gets whatever is left of it, so an
            # early decode does not shorten the listen.
            deadline = time.monotonic() + float(args.timeout)

            async def listen_until_deadline() -> Path | None:
                last: Path | None = None
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 1.0:
                        return last
                    # Before anything else: a stream that died stays dead.
                    # The client latches the failure, but a single-shot
                    # decode only ever reads it after receive() returns for
                    # good -- so looping here without this check outlived
                    # the stream. An overnight run did exactly that: the
                    # SpyServer stopped sending 40 minutes in, and the
                    # session spent five more hours reporting the last
                    # level it had seen, recording nothing.
                    if src.stream_failure is not None:
                        return last
                    got = await rx.receive(
                        mode=args.mode, timeout_sec=remaining, save_image=True
                    )
                    if got is None:
                        unsupported = rx.get_unsupported_mode()
                        if unsupported:
                            finish_candidate(
                                "unsupported_mode",
                                mode=unsupported,
                                detail=f"No production decoder for {unsupported}.",
                            )
                        elif src.stream_failure is not None:
                            finish_candidate(
                                "stream_failure",
                                detail=src.stream_failure.message,
                            )
                        elif active_candidate is not None:
                            finish_candidate(
                                "incomplete_signal",
                                detail="The signal ended before a complete image was decoded.",
                            )
                        # Timed out, or the stream failed during the pass.
                        # Either way the checks at the top of the loop
                        # decide whether the session goes on.
                        continue
                    last = got
                    decoded_paths.append(got)
                    metrics = rx.get_decode_metrics()
                    fskid = rx.get_fskid_result()
                    finish_candidate(
                        "decoded",
                        image_path=str(got),
                        mode=getattr(metrics, "mode", None) or getattr(rx, "_mode", None),
                        snr_db=getattr(metrics, "snr_db", None),
                        rsv=None,
                        fskid=(
                            {
                                "callsign": fskid.callsign,
                                "confidence": fskid.confidence,
                                "checksum_valid": fskid.checksum_valid,
                            }
                            if fskid is not None
                            else None
                        ),
                    )
                    log_event(
                        "image_decoded",
                        output_path=str(got),
                        images_so_far=len(decoded_paths),
                    )

            result = asyncio.run(listen_until_deadline())
        else:
            result = asyncio.run(
                rx.receive(
                    mode=args.mode, timeout_sec=float(args.timeout), save_image=True
                )
            )
    except SpyServerError as exc:
        finish_candidate("stream_failure", detail=exc.message)
        log_event("error", message=exc.message, suggested_action=exc.suggested_action)
        return 1
    except KeyboardInterrupt:
        finish_candidate("incomplete_signal", detail="Stopped by the operator.")
        log_event("decode_stopped", message="Stopped by user.")
        return 130
    except Exception as exc:
        finish_candidate("decoder_failure", detail=str(exc))
        # The wording follows the transport. This said "The SpyServer
        # decode failed" and advised checking a server address for every
        # failure, which sent an operator with a USB radio off to fix a
        # server they were not using.
        over_usb = usb_client is not None
        log_event(
            "error",
            message=(
                "The USB decode failed." if over_usb
                else "The SpyServer decode failed."
            ),
            detail=str(exc),
            suggested_action=(
                "Check the radio is plugged in and not open in another "
                "program, then try again."
                if over_usb
                else "Check the server address and frequency, then try again."
            ),
        )
        return 1
    finally:
        # RXManager stops the source in its own finally block; this covers
        # a failure before receive() got that far. stop_input never raises.
        src.stop_input()
        # Recording is session-scoped, not decode-scoped: stop_input() runs
        # after every image and deliberately leaves the recorder alone, so
        # ending it is an explicit call here. It returns the recorder after
        # closing the file, which is the only point the duration is right.
        close = getattr(src, "close_recording", None)
        recorder = close() if callable(close) else None
        if recorder is not None:
            log_event(
                "recording_saved",
                output_path=str(recorder.path),
                duration_sec=round(recorder.duration_sec, 1),
                dropped_blocks=recorder.dropped_blocks,
            )

    # Order matters: a stream that dropped mid-decode also returns None.
    # Checking `result is None` first would report a dead TCP link as a
    # quiet band -- the one thing this command must never do.
    failure = src.stream_failure
    if failure is not None:
        # The detail follows the failure. It was hardcoded to "that's a
        # network problem" back when that was true of every stream
        # failure; once stall became its own case, a stalled stream got
        # three lines that contradicted each other -- the network both
        # was and wasn't at fault. Both branches still say "not a weak
        # signal", which is the confusion the ordering rule above exists
        # to prevent.
        if isinstance(failure, StreamStalledError):
            detail = (
                "The stream went silent -- that's the source or the radio, "
                "not a weak signal."
            )
        else:
            detail = "The stream failed -- that's a network problem, not a weak signal."
        log_event(
            "error",
            message=failure.message,
            detail=detail,
            suggested_action=failure.suggested_action,
        )
        if result is None:
            return 1
    if src.dropped_frames:
        log_event(
            "stream_warning",
            message=f"The server dropped {src.dropped_frames} frames.",
            suggested_action="Any gaps in the image came from the stream, not the signal.",
        )

    if result is None:
        # A quiet band and a deaf receiver produced identical wording
        # until now, which is what cost the first live session its first
        # decode (issue #90). The measured level separates them, so say
        # which one it was.
        if loudest_listening_rms < DEAF_RMS:
            log_event(
                "error",
                message=(
                    "I didn't hear an SSTV transmission before the timeout -- "
                    "and I barely heard anything at all."
                ),
                detail=(
                    f"Input stayed at {loudest_listening_rms:.6f} RMS the whole "
                    f"time, which reads as a deaf receiver rather than a quiet band."
                ),
                suggested_action=_deaf_receiver_action(src),
            )
        else:
            log_event(
                "error",
                message="I didn't hear an SSTV transmission before the timeout.",
                detail=(
                    f"Input level was fine -- {loudest_listening_rms:.6f} RMS at its "
                    f"loudest -- so I was hearing the band, just no SSTV on it."
                ),
                suggested_action="Check the frequency and the band, or raise --timeout.",
            )
        return 2

    output = Path(args.output) if args.output else Path(result)
    if args.output and Path(result) != output:
        shutil.move(str(result), str(output))
    log_event("decode_complete", output_path=str(output))
    return 0


def _detect_mode_from_vis(audio: np.ndarray, sample_rate: int) -> str | None:
    """Detect the SSTV mode from the VIS header at the start of a recording.

    Returns the mode name (e.g. "SCOTTIE_S1") or None when no header is
    found with confidence. Only the opening seconds are searched -- a VIS
    header lives at the start of a transmission.
    """
    from sstv_core.decode.correlation_vis_detector import (
        CorrelationVISConfig,
        CorrelationVISDetector,
    )

    detector = CorrelationVISDetector(CorrelationVISConfig(sample_rate=sample_rate))
    chunk = 4096
    search_span = min(len(audio), sample_rate * 5)
    for start in range(0, search_span, chunk):
        result = detector.process_samples(audio[start : start + chunk])
        if result is not None and result.mode is not None:
            return result.mode.name
    return None


#: Seconds of audio read at a time when scanning a long recording. Large
#: enough that the FFT below runs on a worthwhile batch, small enough that a
#: multi-hour capture never lands in memory all at once.
_SCAN_BLOCK_SECONDS = 300

#: A VIS header opens with a 300ms 1900Hz leader. Requiring most of that as a
#: contiguous run is what makes the pre-filter cheap: band noise rarely holds
#: one tone for a quarter of a second.
_LEADER_FREQ_HZ = 1900.0
_LEADER_MIN_SECONDS = 0.25


def _find_leader_candidates(handle: sf.SoundFile, sample_rate: int) -> list[float]:
    """Find times that look like a VIS leader, cheaply, across a whole file.

    Running the correlation VIS detector over a long recording is not
    practical -- it works at roughly 0.9x realtime, so a ten-hour capture
    would take longer to scan than it took to record. This is the cheap first
    pass: a batched FFT looking for a sustained 1900Hz tone, which reduces
    hours of audio to a handful of offsets worth the expensive check.

    Returns candidate start times in seconds, in file order.
    """
    import numpy as np

    window = 2048
    hop = window // 2
    freqs = np.fft.rfftfreq(window, 1 / sample_rate)
    leader_bin = int(np.argmin(np.abs(freqs - _LEADER_FREQ_HZ)))
    in_band = (freqs >= 1000) & (freqs <= 2600)
    taper = np.hanning(window)
    frames_needed = int(_LEADER_MIN_SECONDS / (hop / sample_rate))

    candidates: list[float] = []
    elapsed = 0.0
    run = 0
    run_start = 0.0

    while True:
        block = handle.read(_SCAN_BLOCK_SECONDS * sample_rate, dtype="float32")
        if len(block) == 0:
            break
        if block.ndim > 1:
            block = block.mean(axis=1)
        if len(block) < window:
            break

        count = (len(block) - window) // hop + 1
        offsets = np.arange(count)[:, None] * hop + np.arange(window)[None, :]
        spectra = np.abs(np.fft.rfft(block[offsets] * taper, axis=1))
        total = spectra[:, in_band].sum(axis=1) + 1e-9
        strong = (spectra[:, leader_bin] / total) > 0.10

        for index, is_leader in enumerate(strong):
            if is_leader:
                if run == 0:
                    run_start = elapsed + index * hop / sample_rate
                run += 1
            else:
                if run >= frames_needed:
                    candidates.append(run_start)
                run = 0

        elapsed += len(block) / sample_rate

    if run >= frames_needed:
        candidates.append(run_start)

    # A VIS header shows up as a pair of leader runs either side of its
    # 1200Hz break, and one transmission needs one candidate, not two.
    merged: list[float] = []
    for start in candidates:
        if not merged or start - merged[-1] > 1.0:
            merged.append(start)
    return merged


def _confirm_vis_at(handle: sf.SoundFile, sample_rate: int, when: float) -> str | None:
    """Run the real VIS detector around one candidate time.

    Returns the mode name, or None when the candidate was a false positive
    from the cheap pre-filter.
    """
    from sstv_core.decode.correlation_vis_detector import (
        CorrelationVISConfig,
        CorrelationVISDetector,
    )

    handle.seek(max(0, int((when - 1.0) * sample_rate)))
    audio = handle.read(8 * sample_rate, dtype="float32")
    if len(audio) == 0:
        return None
    if audio.ndim > 1:
        audio = audio.mean(axis=1)

    detector = CorrelationVISDetector(CorrelationVISConfig(sample_rate=sample_rate))
    chunk = 4096
    for offset in range(0, max(0, len(audio) - chunk), chunk):
        result = detector.process_samples(audio[offset : offset + chunk])
        if result is not None and result.mode is not None:
            return str(result.mode.name)
    return None


def _decode_fskid_after_image(
    audio: np.ndarray, rate: int, config: Any
) -> FSKIDResult | None:
    """Find the FSKID that follows a picture, without assuming where it is.

    Computing the end of the image and slicing there does not work, for two
    reasons found against a real recording on 2026-08-19. The scan seeks to
    one second *before* the candidate, so sample 0 is not the start of the
    picture; and a faded transmission decodes fewer lines than it sent, so
    `lines * line_samples` lands mid-picture rather than past it.

    Locating the preamble by its strongest 1500 Hz moment does not work
    either, and the reason is worth keeping. The decoder wants the window to
    open within about 200 ms of the preamble: measured on KD2TT's real ID,
    starting at 56.5 s read the callsign and 56.3 s read nothing. But the
    strongest moment of a 300 ms tone is its middle, so aiming at the peak
    lands late by design.

    So candidate starts are tried in turn and the decoder is used as its own
    oracle -- it carries an XOR checksum, which makes it a far better judge
    of "did this land right" than any tone measurement of ours. The first
    checksum-valid read wins.
    """
    import numpy as np

    from sstv_core.decode.fsk_decoder import FSKIDDecoder

    step = int(rate * 0.05)
    if step <= 0 or len(audio) < step * 4:
        return None

    # The ID always trails the picture, so searching the first half of a
    # frame only invites a false match on picture content.
    search_from = max(
        0, min(len(audio) - step, config.total_line_samples * config.height // 2)
    )
    times = np.arange(step) / rate
    reference = np.exp(-2j * np.pi * FSKIDDecoder.PREAMBLE_FREQ * times)

    powers = [
        (
            float(abs(np.sum(audio[offset : offset + step] * reference)) / step),
            offset,
        )
        for offset in range(search_from, len(audio) - step, step)
    ]
    if not powers:
        return None
    powers.sort(reverse=True)

    # Walk outward from each strong moment. The peak is mid-tone, so the
    # opening edge sits a little before it, and the tolerance is tight
    # enough that guessing one offset is not good enough.
    tried: set[int] = set()
    fallback: FSKIDResult | None = None
    for _power, peak in powers[:_FSKID_PEAKS_TRIED]:
        for back in range(_FSKID_BACKOFF_STEPS + 1):
            offset = peak - back * step
            if offset < 0 or offset in tried:
                continue
            tried.add(offset)
            result = FSKIDDecoder(sample_rate=rate).decode(audio[offset:])
            if result is None or not result.callsign.strip():
                continue
            if result.checksum_valid:
                return result
            # Keep a failed-checksum read to report, but keep looking: a
            # better-aligned window may still verify.
            fallback = fallback or result
    return fallback


#: How many of the strongest 1500 Hz moments to investigate. More than one
#: because a picture can hold a bright tone briefly and the real ID may not
#: be the loudest thing in the window.
_FSKID_PEAKS_TRIED = 3

#: How many 50 ms steps to walk back from each peak. The measured tolerance
#: is about 200 ms, and the peak sits mid-tone, so a few steps covers the
#: opening edge without wandering into the picture.
_FSKID_BACKOFF_STEPS = 6


#: Characters a callsign may contribute to a filename. Everything else is
#: dropped. A decoded FSKID is untrusted input -- it is whatever happened to
#: be on the air, and a garbled read can produce any bytes at all -- so it
#: must never reach the filesystem as anything but letters and digits.
_CALLSIGN_SAFE = set(string.ascii_letters + string.digits)

#: Longest callsign fragment allowed into a filename. The longest real
#: callsign with a portable suffix is well under this; anything longer is a
#: bad decode, not a station.
_CALLSIGN_MAX = 16


def scan_output_name(
    stem: str | Path,
    offset_sec: float,
    mode_name: str,
    fskid: FSKIDResult | None,
) -> str:
    """Name one scanned image, with the callsign when FSKID verified it.

    The callsign is appended only when its checksum passes. FSKID carries
    an XOR checksum precisely because a fading signal produces plausible
    letters, and a wrong callsign in a filename is worse than no callsign:
    it reads as fact, it is what someone greps for, and nothing later in
    the pipeline re-checks it. A failed checksum is still logged, so the
    read is not lost -- it just does not get to name the file.

    The offset stays zero-padded so an alphabetical listing is also
    chronological.
    """
    base = f"{stem}_{int(offset_sec):06d}s_{mode_name.lower()}"
    if fskid is None or not fskid.checksum_valid:
        return f"{base}.png"
    safe = "".join(c for c in fskid.callsign.strip() if c in _CALLSIGN_SAFE)
    if not safe:
        return f"{base}.png"
    return f"{base}_{safe[:_CALLSIGN_MAX]}.png"


def _decode_file_scan(
    args: argparse.Namespace,
    path: Path,
    rate: int,
    duration_sec: float,
    decoders: dict,
) -> int:
    """Pull every transmission out of a long recording.

    `--file` on its own decodes one image from the top of the file, which is
    what a single-transmission WAV needs. A band recording is a different
    shape of input: hours of mostly-noise with transmissions scattered
    through it. This walks the file in pieces, finds each VIS header, and
    decodes each transmission to its own image.

    Returns 0 when at least one image was decoded, 2 when the file held no
    transmissions, 1 on a read error.
    """
    from pathlib import Path

    import soundfile as sf

    from sstv_core.decode.sync_detector import SyncPulseDetector

    log_event(
        "scan_start",
        file=str(path),
        sample_rate=rate,
        duration_sec=round(duration_sec, 2),
    )

    try:
        with sf.SoundFile(str(path)) as handle:
            candidates = _find_leader_candidates(handle, rate)
    except (RuntimeError, OSError) as exc:
        log_event("error", message=f"I couldn't read {path.name}.", detail=str(exc))
        return 1

    log_event("scan_candidates", count=len(candidates))

    if not candidates:
        log_event(
            "error",
            message="I scanned the whole file and found no SSTV transmissions.",
            suggested_action=(
                "Check the recording really covers an SSTV frequency and that "
                "the receiver was tuned so the 1200Hz sync sits inside the "
                "passband."
            ),
        )
        return 2

    stem = Path(args.output).with_suffix("") if args.output else path.with_suffix("")
    decoded = 0

    try:
        with sf.SoundFile(str(path)) as handle:
            for when in candidates:
                mode_name = _confirm_vis_at(handle, rate, when)
                if mode_name is None:
                    continue

                entry = decoders.get(mode_name.lower().replace("_", ""))
                if entry is None:
                    # Worth saying out loud: the transmission is really there,
                    # we just have no decoder for that mode yet.
                    log_event(
                        "scan_skipped",
                        offset_sec=round(when, 1),
                        mode=mode_name,
                        reason="no decoder for this mode",
                    )
                    continue
                decoder_cls, config_cls, line_ms = entry

                config = config_cls(sample_rate=rate)
                # A frame's worth of audio plus slack for the header and any
                # FSKID trailing the image.
                span = config.total_line_samples * config.height + 4 * rate
                handle.seek(max(0, int((when - 1.0) * rate)))
                audio = handle.read(span, dtype="float32")
                if len(audio) == 0:
                    continue
                if audio.ndim > 1:
                    audio = audio.mean(axis=1)

                detector = SyncPulseDetector(sample_rate=rate)
                detector.detect_in_buffer(audio)
                positions = detector.get_sync_positions(line_duration_ms=line_ms)
                if not positions:
                    log_event(
                        "scan_skipped",
                        offset_sec=round(when, 1),
                        mode=mode_name,
                        reason="no sync pulses",
                    )
                    continue

                decoder = decoder_cls(config)
                lines = sum(1 for _ in decoder.decode_stream(iter([audio]), positions))
                image = decoder.get_image()
                if image is None or lines == 0:
                    log_event(
                        "scan_skipped",
                        offset_sec=round(when, 1),
                        mode=mode_name,
                        reason="no scanlines decoded",
                    )
                    continue

                # FSKID rides immediately after the picture, as its own
                # transmission (docs/features/FSKID_SPECIFICATION.md). It is
                # attempted on every decoded image, not only complete ones:
                # a fade that wrecks the picture can leave the ID intact, and
                # a fragment is exactly where a callsign in the filename is
                # worth most -- there is no readable picture to identify it by.
                #
                # Only a short window is handed over, never the whole slice.
                # The decoder scans forward from sample 0 for its preamble and
                # gives up after TIMEOUT_SAMPLES (3 s), so passing a 110 s
                # Scottie S1 times out a thirtieth of the way in and returns
                # None every time -- indistinguishable from "no station sent
                # an ID", which is how this shipped broken once already.
                fskid = None
                try:
                    fskid = _decode_fskid_after_image(audio, rate, config)
                except Exception as exc:
                    # FSKID is a bonus. A recording still yields its images
                    # when the ID is unreadable, so this never fails a decode.
                    logger.warning("FSKID decode error at %.1fs: %s", when, exc)
                if fskid is not None and fskid.callsign.strip():
                    log_event(
                        "fskid_decoded",
                        offset_sec=round(when, 1),
                        callsign=fskid.callsign.strip(),
                        confidence=round(fskid.confidence, 2),
                        checksum_valid=fskid.checksum_valid,
                        named=fskid.checksum_valid,
                    )

                output = Path(scan_output_name(stem, when, mode_name, fskid))
                try:
                    import cv2

                    if not cv2.imwrite(
                        str(output), cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
                    ):
                        log_event(
                            "error",
                            message=f"I couldn't write the image to {output}.",
                            suggested_action="Check the path exists and is writable.",
                        )
                        return 1
                except ImportError:
                    log_event(
                        "error",
                        message="I need opencv-python installed to save the image.",
                    )
                    return 1

                decoded += 1
                log_event(
                    "image_decoded",
                    offset_sec=round(when, 1),
                    mode=mode_name,
                    lines=lines,
                    output_path=str(output),
                )
    except (RuntimeError, OSError) as exc:
        log_event("error", message=f"I stopped reading {path.name}.", detail=str(exc))
        return 1

    if decoded == 0:
        log_event(
            "error",
            message=(
                f"I found {len(candidates)} possible transmissions but decoded no "
                "images from them."
            ),
            suggested_action=(
                "The signals may be too weak, or in a mode I can't decode yet "
                f"(I have: {', '.join(sorted(decoders))})."
            ),
        )
        return 2

    log_event("scan_complete", images=decoded, candidates=len(candidates))
    return 0


def _decode_file(args: argparse.Namespace) -> int:
    """Decode an SSTV image from a WAV file.

    Args:
        args: Parsed command-line arguments; `args.file` is the input path.

    Returns:
        Exit code (0 = success)

    """
    from pathlib import Path

    import soundfile as sf

    from sstv_core.decode.martin_decoder import (
        MartinM1Config,
        MartinM1Decoder,
        MartinM2Config,
    )
    from sstv_core.decode.robot_decoder import Robot36Config, Robot36Decoder
    from sstv_core.decode.scottie_decoder import (
        ScottieS1Config,
        ScottieS1Decoder,
        ScottieS2Config,
    )
    from sstv_core.decode.sync_detector import SyncPulseDetector

    decoders = {
        "scotties1": (ScottieS1Decoder, ScottieS1Config, 428.22),
        "scotties2": (ScottieS1Decoder, ScottieS2Config, 277.692),
        "martinm1": (MartinM1Decoder, MartinM1Config, 446.446),
        "martinm2": (MartinM1Decoder, MartinM2Config, 226.798),
        "robot36": (Robot36Decoder, Robot36Config, 150.0),
    }

    path = Path(args.file)
    if not path.exists():
        log_event("error", message=f"I couldn't find {path}")
        return 1

    # soundfile rather than the wave module: an SDR writes whatever its
    # recorder felt like, and a 6.2-hour float32 capture of 20m read back as
    # "unknown format: 3" -- reported as zero transmissions, which looks
    # exactly like a dead band. This reads float32, 24-bit and the rest.
    try:
        info = sf.info(str(path))
        rate = info.samplerate
        total_frames = info.frames
    except (RuntimeError, OSError) as exc:
        log_event(
            "error",
            message=f"I couldn't read {path.name} as an audio file.",
            detail=str(exc),
        )
        return 1

    duration_sec = total_frames / rate if rate else 0.0

    if args.scan:
        return _decode_file_scan(args, path, rate, duration_sec, decoders)

    try:
        audio, rate = sf.read(str(path), dtype="float32")
    except (RuntimeError, OSError, MemoryError) as exc:
        log_event(
            "error",
            message=f"I couldn't read the audio from {path.name}.",
            detail=str(exc),
            suggested_action=(
                "For a long band recording, use --scan: it reads the file in "
                "pieces and pulls out every transmission it finds."
            ),
        )
        return 1

    if audio.ndim > 1:
        audio = audio.mean(axis=1)

    log_event("audio_loaded", sample_rate=rate, duration_sec=round(len(audio) / rate, 2))

    if args.mode:
        mode_name = args.mode
    else:
        # No --mode: read the VIS header. Until 2026-08-07 this path
        # silently decoded everything as ScottieS1 while the help text
        # promised auto-detection.
        mode_name = _detect_mode_from_vis(audio, rate)
        if mode_name is None:
            # Say what was actually searched. Without this the message reads
            # as a claim about the whole file, which sends you hunting for
            # tuning problems when the recording is simply longer than one
            # transmission.
            suggestion = (
                "Tell me the mode explicitly, e.g. --mode "
                + " or --mode ".join(sorted(decoders))
            )
            if duration_sec > 60:
                suggestion = (
                    f"That file is {duration_sec / 60:.0f} minutes long but I only "
                    "read the first 5 seconds, where a single transmission keeps "
                    "its VIS header. If it's a band recording, use --scan to find "
                    "every transmission in it. Otherwise "
                    + suggestion[0].lower()
                    + suggestion[1:]
                )
            log_event(
                "error",
                message=(
                    "I couldn't find a VIS header in the first 5 seconds to "
                    "auto-detect the mode."
                ),
                suggested_action=suggestion,
            )
            return 2
        log_event("mode_detected", mode=mode_name, source="vis")

    mode_key = mode_name.lower().replace(" ", "").replace("_", "")
    entry = decoders.get(mode_key)
    if entry is None:
        log_event(
            "error",
            message=f"I don't have a decoder for '{mode_name}'.",
            suggested_action=f"Try one of: {', '.join(sorted(decoders))}",
        )
        return 1
    decoder_cls, config_cls, line_ms = entry

    log_event("decode_start", mode=mode_name, file=str(path))

    detector = SyncPulseDetector(sample_rate=rate)
    detector.detect_in_buffer(audio)
    positions = detector.get_sync_positions(line_duration_ms=line_ms)

    if not positions:
        log_event(
            "error",
            message="I couldn't find any sync pulses in that audio.",
            suggested_action=(
                "Check the file really contains an SSTV transmission, and that "
                "--mode matches how it was sent."
            ),
        )
        return 1

    log_event("sync_detected", line_starts=len(positions))

    config = config_cls(sample_rate=rate)
    decoder = decoder_cls(config)

    lines = 0
    for _ in decoder.decode_stream(iter([audio]), positions):
        lines += 1
        if lines % 32 == 0:
            log_event(
                "scanline_update",
                line=lines,
                total=config.height,
                progress=round(lines / config.height * 100, 1),
            )

    image = decoder.get_image()
    if image is None or lines == 0:
        log_event("error", message="I decoded no scanlines from that audio.")
        return 1

    output = Path(args.output) if args.output else path.with_suffix(".png")
    try:
        import cv2

        # imwrite reports failure (bad path, permissions) by returning False,
        # not by raising. Unchecked, we'd log decode_complete naming a file
        # that doesn't exist.
        if not cv2.imwrite(str(output), cv2.cvtColor(image, cv2.COLOR_RGB2BGR)):
            log_event(
                "error",
                message=f"I couldn't write the image to {output}.",
                suggested_action="Check the path exists and is writable.",
            )
            return 1
    except ImportError:
        log_event("error", message="I need opencv-python installed to save the image.")
        return 1

    log_event("decode_complete", lines=lines, output_path=str(output))
    return 0


def cmd_evidence(args: argparse.Namespace) -> int:
    """Inspect and replay an unattended capture without hand-editing WAVs."""
    import tempfile
    import wave

    from sstv_core.evidence import (
        CaptureManifest,
        EvidenceError,
        extract_candidate,
        sha256,
        stitch_capture,
    )

    try:
        manifest = CaptureManifest.open(args.capture_dir)
        if args.action == "report":
            if args.json:
                print(json.dumps(manifest.summary(), indent=2, sort_keys=True))
            else:
                print(manifest.human_report())
            return 0 if manifest.summary()["reconciled"] else 2

        if args.action == "verify":
            for segment in manifest.data["segments"]:
                path = manifest.root / segment["file"]
                if not path.exists() or sha256(path) != segment["sha256"]:
                    raise EvidenceError(f"Missing or changed segment: {path.name}")
            summary = manifest.summary()
            if not summary["reconciled"]:
                raise EvidenceError("Candidate counts do not reconcile")
            if summary["recording_error"]:
                raise EvidenceError(summary["recording_error"]["message"])
            print("Evidence package verified; every candidate has one terminal class.")
            return 0

        if args.action == "extract":
            if not args.candidate or not args.output:
                raise EvidenceError("extract needs --candidate and --output")
            metadata = extract_candidate(
                manifest.root,
                args.candidate,
                args.output,
                license_status=args.license_status,
            )
            print(json.dumps(metadata, indent=2, sort_keys=True))
            return 0

        # Replay uses the same --file --scan path as any ordinary recording.
        # The temporary joined WAV is streamed one segment at a time and
        # removed afterwards; the operator never has to splice files.
        with tempfile.NamedTemporaryFile(
            prefix="ssteve-replay-", suffix=".wav", dir=manifest.root, delete=False
        ) as temporary:
            joined = Path(temporary.name)
        try:
            stitch_capture(manifest.root, joined)
            replay_args = argparse.Namespace(
                file=str(joined),
                scan=True,
                mode=None,
                output=args.output,
                verbose=args.verbose,
                json=args.json,
            )
            return _decode_file(replay_args)
        finally:
            joined.unlink(missing_ok=True)
    except (EvidenceError, OSError, wave.Error) as exc:
        log_event(
            "error",
            message=f"I couldn't use that evidence package: {exc}",
            suggested_action="Run `evidence verify` and check the capture folder.",
        )
        return 1


def cmd_encode(args: argparse.Namespace) -> int:
    """Execute encode command.

    Args:
        args: Parsed command-line arguments

    Returns:
        Exit code (0 = success)

    """
    # Validate image path
    image_path = Path(args.image)
    if not image_path.exists():
        log_event("error", message=f"Can't find image file: {args.image}")
        return 1

    if not image_path.is_file():
        log_event("error", message=f"Not a file: {args.image}")
        return 1

    if not args.output and not args.device:
        log_event(
            "error",
            message="I need somewhere to put the audio.",
            suggested_action="Pass --output out.wav to write a file, or --device to transmit.",
        )
        return 1

    encoders = {
        "scotties1": ("SCOTTIE_S1", "ScottieS1Encoder"),
        "martinm1": ("MARTIN_M1", "MartinM1Encoder"),
        "robot36": ("ROBOT_36", "Robot36Encoder"),
    }
    mode_key = (args.mode or "ScottieS1").lower().replace(" ", "").replace("_", "")
    if mode_key not in encoders:
        log_event(
            "error",
            message=f"I don't have an encoder for '{args.mode}'.",
            suggested_action=f"Try one of: {', '.join(sorted(encoders))}",
        )
        return 1

    from sstv_core.encode.image_preprocessor import ImagePreprocessor, ModeResolution
    from sstv_core.encode.martin_encoder import MartinM1Encoder
    from sstv_core.encode.robot_encoder import Robot36Encoder
    from sstv_core.encode.scottie_encoder import ScottieS1Encoder
    from sstv_core.encode.vis_generator import SSTVMode

    encoder = {
        "scotties1": ScottieS1Encoder,
        "martinm1": MartinM1Encoder,
        "robot36": Robot36Encoder,
    }[mode_key]()
    mode = SSTVMode[encoders[mode_key][0]]

    log_event("encode_start", image=args.image, mode=mode.name)

    if args.callsign:
        # Overlay isn't implemented yet; saying so beats silently dropping it.
        log_event(
            "warning",
            message=f"I can't overlay '{args.callsign}' on the image yet -- sending without it.",
        )

    resolution = ModeResolution(
        width=encoder.config.width,
        height=encoder.config.height,
        aspect_ratio=encoder.config.width / encoder.config.height,
    )
    try:
        result = ImagePreprocessor(target_resolution=resolution).process(image_path)
    except Exception as exc:  # any load failure gets the same honest report
        log_event(
            "error",
            message=f"I couldn't load {image_path.name} as an image.",
            detail=str(exc),
        )
        return 1

    log_event(
        "image_loaded",
        width=encoder.config.width,
        height=encoder.config.height,
        mode=mode.name,
    )

    if args.output:
        import wave

        import numpy as np

        audio = encoder.encode_image(result.image, include_vis=True)
        duration = len(audio) / encoder.config.sample_rate
        pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
        try:
            with wave.open(args.output, "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(encoder.config.sample_rate)
                handle.writeframes(pcm.tobytes())
        except OSError as exc:
            log_event(
                "error",
                message=f"I couldn't write {args.output}.",
                detail=str(exc),
            )
            return 1
        log_event(
            "encode_complete",
            output_path=args.output,
            duration_sec=round(duration, 1),
        )
        return 0

    return _transmit_to_device(args, result.image, mode)


def _transmit_to_device(args: argparse.Namespace, image: np.ndarray, mode: Any) -> int:
    """Transmit a preprocessed image through a real audio device.

    Uses the same TXManager the API server uses: VOX PTT by default, real
    output stream, real completion status.
    """
    import asyncio

    from sstv_core.audio.device_manager import AudioDeviceManager
    from sstv_core.audio.ptt_controller import PTTController, PTTMethod
    from sstv_core.audio.stream_manager import AudioStreamManager
    from sstv_core.encode.tx_manager import TXManager

    device_mgr = AudioDeviceManager()
    devices = device_mgr.list_all_devices()
    selected = next((d for d in devices if d.id == args.device), None)
    if selected is None:
        log_event(
            "error",
            message=f"Can't find device '{args.device}'",
            available_devices=[d.id for d in devices],
        )
        return 1
    device_index = device_mgr.get_device_index(selected.id)
    log_event("device_selected", device_id=selected.id, device_name=selected.name)

    tx = TXManager(
        stream_manager=AudioStreamManager(),
        ptt_controller=PTTController(method=PTTMethod.VOX),
    )

    def on_progress(progress) -> None:
        log_event("tx_progress", **progress.to_dict())

    tx.set_progress_callback(on_progress)

    try:
        ok = asyncio.run(tx.transmit(image, mode=mode, output_device_index=device_index))
    except Exception as exc:  # report any transmit failure honestly
        log_event("error", message="Transmission failed.", detail=str(exc))
        return 1

    if not ok:
        log_event("error", message="Transmission did not complete.")
        return 1

    log_event("transmit_complete")
    return 0


def cmd_list_devices(args: argparse.Namespace) -> int:
    """List available audio devices.

    Args:
        args: Parsed command-line arguments

    Returns:
        Exit code (0 = success)

    """
    from sstv_core.audio.device_manager import AudioDeviceManager

    device_mgr = AudioDeviceManager()
    devices = device_mgr.list_all_devices()

    if not devices:
        log_event("info", message="No audio devices found")
        return 0

    for dev in devices:
        device_info = {
            "device_id": dev.id,
            "name": dev.name,
            "inputs": dev.channels if dev.is_input else 0,
            "outputs": dev.channels if dev.is_output else 0,
            "sample_rate": dev.sample_rates[0] if dev.sample_rates else None,
            "is_default": dev.is_default,
        }

        if args.json:
            print(json.dumps({"event": "device", **device_info}))
        else:
            default_marker = " [DEFAULT]" if dev.is_default else ""
            print(
                f"{dev.id}: {dev.name}{default_marker}\n"
                f"  Inputs: {device_info['inputs']}, Outputs: {device_info['outputs']}, "
                f"Sample Rate: {device_info['sample_rate']} Hz"
            )

    return 0


def _add_global_flags(
    parser: argparse.ArgumentParser, *, dest_suffix: str = ""
) -> None:
    """Register --verbose/--json on a parser.

    Called once for the top-level parser and once per subparser, and the
    two copies must not collide. argparse merges the subparser's results
    over the top-level namespace, so sharing a dest loses the earlier
    flag: with a `store_true` default of False, `--verbose decode` comes
    back False, and even `default=None` only downgrades True to None.
    Verified both ways before settling on separate dests.

    So the top-level copy stores to `verbose_global`/`json_global` and the
    subparser copy keeps the plain names; main() ORs the pair. `--verbose`
    then means the same thing on either side of the subcommand.
    """
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=None,
        dest=f"verbose{dest_suffix}",
        help="Enable verbose logging (DEBUG level)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=None,
        dest=f"json{dest_suffix}",
        help="Output logs in JSON format (for screen readers)",
    )


def create_parser() -> argparse.ArgumentParser:
    """Create argument parser for CLI.

    Returns:
        Configured ArgumentParser

    """
    parser = argparse.ArgumentParser(
        prog="sstv-cli",
        description="SSTeVe SSTV command-line interface",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Decode SSTV signal (auto-detect mode)
  sstv-cli decode --device "USB Audio" --timeout 300

  # Decode with specific mode
  sstv-cli decode --mode ScottieS1 --device "USB Audio"

  # Decode from a SpyServer instead of a sound card (HF/SSB only)
  sstv-cli decode --spyserver sdr.example.com:5555 --band 20m

  # With a server saved in settings, no flags are needed at all
  sstv-cli decode

  # Encode and transmit image
  sstv-cli encode --image photo.jpg --mode ScottieS1 --device "USB Audio"

  # List audio devices
  sstv-cli list-devices

  # Verbose mode with JSON logging (for screen readers)
  sstv-cli decode --verbose --json --device "USB Audio"
""",
    )

    # Global options. Added to the top-level parser AND to every subparser
    # (see _add_global_flags): argparse only accepts a top-level flag
    # BEFORE the subcommand, and the console scripts -- sstv-decode,
    # sstv-encode -- prepend the subcommand, so the user's argv always
    # lands after it. Registering both places makes `--verbose` and
    # `--json` work in either position, which is what --json being the
    # screen-reader output path requires (issue #91).
    _add_global_flags(parser, dest_suffix="_global")

    # Subcommands
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Decode command
    decode_parser = subparsers.add_parser("decode", help="Decode SSTV signal from audio input")
    _add_global_flags(decode_parser)
    decode_parser.add_argument(
        "--mode",
        type=str,
        default=None,
        help="SSTV mode (ScottieS1, ScottieS2, MartinM1, Robot36, etc.). "
        "Auto-detect if not specified.",
    )
    decode_parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Audio input device ID (use list-devices to see options). "
        "Required unless --file is given.",
    )
    decode_parser.add_argument(
        "--file",
        type=str,
        default=None,
        help="Decode a WAV file instead of listening to a device",
    )
    decode_parser.add_argument(
        "--scan",
        action="store_true",
        help=(
            "Treat --file as a band recording rather than a single "
            "transmission: read it in pieces, find every VIS header in it, and "
            "save each transmission as its own image named after the second it "
            "starts at. Without this I only look at the first 5 seconds."
        ),
    )
    decode_parser.add_argument(
        "--usb",
        action="store_true",
        help="Receive from an Airspy HF+ plugged into this machine rather "
        "than a SpyServer. Needs libairspyhf (`brew install airspyhf`, or "
        "`apt install libairspyhf-dev`).",
    )
    decode_parser.add_argument(
        "--spyserver",
        type=str,
        default=None,
        help="SpyServer to receive from, as host or host:port. Use instead of "
        "--device or --file. Defaults to the stored spyserver.host/port "
        "settings, so a saved server needs no flag at all.",
    )
    decode_parser.add_argument(
        "--band",
        type=str,
        default=None,
        help="Tune --spyserver to a band's SSTV calling frequency: "
        + ", ".join(sorted(BAND_PRESETS)),
    )
    decode_parser.add_argument(
        "--frequency",
        type=int,
        default=None,
        help="Tune --spyserver to this frequency in Hz (overrides --band). "
        "Defaults to the stored spyserver.frequency_hz setting "
        "(14230000, the 20m calling frequency, until you change it).",
    )
    decode_parser.add_argument(
        "--gain",
        type=int,
        default=None,
        help="SpyServer RF/IF gain index. The usable range is per-device and "
        "reported once I connect. Default: the stored spyserver.gain "
        "setting, or three-quarters of the device's own gain range.",
    )
    decode_parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Timeout in seconds (default: 300)",
    )
    decode_parser.add_argument(
        "--record",
        type=str,
        default=None,
        metavar="PATH",
        help=(
            "Record what the radio hears to a 16-bit mono WAV while decoding, "
            "so a night on the band can be re-decoded later. Also switches "
            "decoding to continuous: I keep listening and saving images until "
            "--timeout rather than stopping at the first one. SpyServer only."
        ),
    )
    decode_parser.add_argument(
        "--capture-dir",
        type=str,
        default=None,
        metavar="DIRECTORY",
        help=(
            "Keep a long SpyServer listen as atomic WAV segments plus a durable "
            "candidate manifest. This is the unattended-day evidence format and "
            "also keeps listening after each image."
        ),
    )
    decode_parser.add_argument(
        "--segment-minutes",
        type=float,
        default=15.0,
        help="Length of each --capture-dir WAV segment (default: 15 minutes).",
    )
    decode_parser.add_argument(
        "--monitor-stream",
        type=int,
        default=None,
        metavar="PORT",
        help="Serve the demodulated audio live on this TCP port while "
        "decoding, so you can hear the band the decoder is hearing. "
        "Raw 48 kHz signed 16-bit mono PCM, loopback only. Use 0 to let "
        "the OS pick a port (reported once bound). SpyServer only.",
    )
    decode_parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Output image path (default: auto-generated timestamp)",
    )

    # Encode command
    encode_parser = subparsers.add_parser("encode", help="Encode image and transmit as SSTV")
    _add_global_flags(encode_parser)
    encode_parser.add_argument(
        "--image",
        type=str,
        required=True,
        help="Path to image file to transmit",
    )
    encode_parser.add_argument(
        "--mode",
        type=str,
        default="ScottieS1",
        help="SSTV mode (default: ScottieS1)",
    )
    encode_parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Audio output device ID to transmit through (use list-devices to see options)",
    )
    encode_parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Write the encoded audio to this WAV file instead of transmitting",
    )
    encode_parser.add_argument(
        "--callsign",
        type=str,
        default=None,
        help="Callsign to overlay on image",
    )

    # List devices command
    _add_global_flags(
        subparsers.add_parser("list-devices", help="List available audio devices")
    )

    evidence_parser = subparsers.add_parser(
        "evidence", help="Inspect, verify, replay or curate a day capture"
    )
    _add_global_flags(evidence_parser)
    evidence_parser.add_argument(
        "action", choices=["report", "verify", "replay", "extract"]
    )
    evidence_parser.add_argument("capture_dir", help="Directory containing capture.json")
    evidence_parser.add_argument("--candidate", help="Candidate ID for extract")
    evidence_parser.add_argument("--output", help="Output WAV or replay image prefix")
    evidence_parser.add_argument(
        "--license-status",
        choices=["redistributable", "private", "redacted"],
        default="private",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Command-line arguments (None = use sys.argv)

    Returns:
        Exit code

    """
    parser = create_parser()
    args = parser.parse_args(argv)

    # Collapse the before- and after-subcommand copies of each global flag
    # into the plain name, so everything downstream (cmd_list_devices reads
    # args.json) sees one merged value however the operator typed it.
    args.verbose = bool(args.verbose or args.verbose_global)
    args.json = bool(args.json or args.json_global)

    # Setup logging
    setup_logging(verbose=args.verbose, json_mode=args.json)

    # Dispatch to command handler
    if args.command == "decode":
        return cmd_decode(args)
    elif args.command == "encode":
        return cmd_encode(args)
    elif args.command == "list-devices":
        return cmd_list_devices(args)
    elif args.command == "evidence":
        return cmd_evidence(args)
    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
