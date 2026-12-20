"""DSP manager for coordinating RX/TX instances with API sessions.

Bridges the gap between the API layer (FastAPI routes) and the DSP modules
(rx_manager, tx_manager). Manages lifecycle of decode/transmit operations,
wires progress callbacks to WebSocket events, and handles session state updates.
"""

import asyncio
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
from sqlalchemy.orm import Session, sessionmaker

from sstv_core.accessibility.guidance_player import GuidancePlayer
from sstv_core.api.image_ids import db_image_id_to_uuid
from sstv_core.api.models import (
    AudioLevelsEvent,
    DecodeCompleteEvent,
    DecodeState,
    ErrorEvent,
    ScanlineUpdateEvent,
    SSTVMode,
    TransmitCompleteEvent,
    TransmitProgressEvent,
    TransmitState,
    VISDetectedEvent,
)
from sstv_core.api.scanlines import rows_to_rgb_payload
from sstv_core.api.session_manager import session_manager
from sstv_core.api.websocket_manager import websocket_manager
from sstv_core.audio.device_manager import AudioDeviceManager
from sstv_core.audio.file_source import FileSource
from sstv_core.audio.levels import nothing_heard
from sstv_core.audio.ptt_controller import PTTController, PTTMethod
from sstv_core.audio.stream_manager import AudioStreamManager
from sstv_core.decode.fsk_decoder import FSKIDResult
from sstv_core.decode.rsv import DecodeMetrics, RSVCalculator
from sstv_core.decode.rx_manager import RXManager, RXProgress, RXState
from sstv_core.encode.tx_manager import TXManager, TXProgress, TXState
from sstv_core.evidence import SegmentedAudioRecorder
from sstv_core.sdr.bands import BAND_PRESETS, FM_BANDS
from sstv_core.sdr.source import SpyServerSource
from sstv_core.sdr.spyserver.client import SpyServerError, StreamStalledError

logger = logging.getLogger(__name__)


def station_key(entry: str) -> str:
    """Normalize "Host[:port]" so a saved station matches the server in use.

    Case and a missing default port are the differences an operator would
    not think of as a different server. Anything else -- an IP where the
    hostname was saved -- stays a mismatch, which reads as remote: the
    direction that can only withhold an export, never invent one.
    """
    host, _, port = entry.strip().lower().rpartition(":")
    if not host or not port.isdigit():
        return f"{entry.strip().lower()}:5555"
    return f"{host}:{port}"


class DecodeSourceError(ValueError):
    """A decode source the request named but I can't open (#134).

    A ValueError so the route's existing 400 path catches it, and carrying
    its own suggested_action so that path stops telling a SpyServer
    listener to check their sound cards.
    """

    def __init__(self, message: str, suggested_action: str) -> None:
        super().__init__(message)
        self.suggested_action = suggested_action


def spectrum_frame_to_event(frame: Any) -> dict[str, Any]:
    """Turn a waterfall row into the wire event (#53).

    Every value is cast to a Python builtin. A frame computed from real
    audio carries numpy scalars, and `json.dumps` raises on those -- a
    failure that would only surface once a client was attached, which is
    exactly the kind that reaches production.
    """
    return {
        "event_type": "spectrum_update",
        "start_hz": float(frame.start_hz),
        "bin_hz": float(frame.bin_hz),
        "magnitudes_db": [int(v) for v in frame.magnitudes_db],
        "sync_detected": bool(frame.sync_detected),
        "peak_hz": None if frame.peak_hz is None else float(frame.peak_hz),
        "peak_db": None if frame.peak_db is None else int(frame.peak_db),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


async def broadcast_spectrum_frame(frame: Any) -> None:
    """Relay one waterfall row to every app-channel client.

    The app channel rather than the session channel, for two reasons.
    Tuning happens before a session exists -- the waterfall is how the
    operator finds the signal -- and the app channel is unbuffered, which
    is right here: a frame describes the band *now*, so replaying a stale
    row to a reconnecting client would draw a picture of the past.

    Never raises. A client disconnecting mid-send must not take the decode
    down with it.
    """
    try:
        await websocket_manager.broadcast_app(spectrum_frame_to_event(frame))
    except Exception as exc:
        logger.warning("Spectrum broadcast failed: %s", exc)


class DSPManager:
    """Manages DSP module lifecycle and wiring to API sessions.

    Responsibilities:
    - Create and manage RXManager/TXManager instances
    - Wire DSP progress callbacks to WebSocket events
    - Update session state based on DSP progress
    - Handle completion and cleanup
    - Manage shared audio infrastructure
    """

    def __init__(self, db_session_factory: sessionmaker[Session] | None = None):
        # Shared audio infrastructure. The device manager is created lazily:
        # constructing it queries PortAudio, and this class is instantiated
        # as a module-level singleton -- eager construction made `import
        # sstv_core.api.dsp_manager` itself fail on hosts with no audio
        # stack (a stated headless operating situation), so the server could
        # never even start to report the problem.
        self._device_manager_instance: AudioDeviceManager | None = None
        self._stream_manager = AudioStreamManager()

        # Database session factory (for creating database records)
        self._db_session_factory = db_session_factory

        # Active RX/TX instances (session_id -> manager instance)
        self._rx_managers: dict[UUID, RXManager] = {}
        self._tx_managers: dict[UUID, TXManager] = {}

        # Background tasks (session_id -> asyncio.Task)
        self._decode_tasks: dict[UUID, asyncio.Task] = {}
        self._transmit_tasks: dict[UUID, asyncio.Task] = {}

        # Track image paths for transmit operations (needed for database records)
        self._transmit_image_paths: dict[UUID, Path] = {}

        # Wall-clock start per session, for honest duration_seconds in
        # completion events (previously hardcoded `timestamp: 0  # TODO`).
        self._session_started: dict[UUID, float] = {}
        # Highest scanline whose pixels have been sent, per session. The
        # next event carries everything after it, so the every-fifth-line
        # throttle drops no pixels (#55).
        self._last_scanline_sent: dict[UUID, int] = {}

        # Accessibility guidance player per decode session (absent = disabled).
        self._guidance_players: dict[UUID, GuidancePlayer] = {}

        # SpyServer source per decode session (absent = sound card). Kept
        # so completion can read the stream's latched failure: a stream
        # that died and a band with no SSTV on it both end with no image,
        # and only the source can tell them apart.
        self._sdr_sources: dict[UUID, SpyServerSource] = {}

        # Where each decode session is listening, written onto the image
        # row at completion (#69). Fixed at start: whether a receiver is
        # the operator's own is a fact about when the picture was heard,
        # and a later config change must not rewrite it.
        self._provenance: dict[UUID, dict[str, Any]] = {}
        self._evidence_candidates: dict[UUID, str] = {}
        self._continuous_sessions: set[UUID] = set()

        logger.info(
            "DSPManager initialized (database: %s)",
            "enabled" if db_session_factory else "disabled",
        )

    @property
    def _device_manager(self) -> AudioDeviceManager:
        if self._device_manager_instance is None:
            self._device_manager_instance = AudioDeviceManager()
        return self._device_manager_instance

    def _resolve_device_index(self, device_id: str | None) -> int | None:
        """Translate a public device ID into a sounddevice index.

        Device IDs from GET /devices/audio are strings like "ca_USB_Audio"
        (macOS) or "hw:1,0" (Linux). Until 2026-08-07 this class only
        accepted bare integers, so every real ID silently fell through to
        None -- the default device -- and the user's selection was ignored.

        Raises:
            ValueError: If the ID matches no known device. Silently using
                the default device instead would transmit through the wrong
                hardware.

        """
        if not device_id:
            return None
        if device_id.isdigit():
            return int(device_id)
        index = self._device_manager.get_device_index(device_id)
        if index is None:
            raise ValueError(
                f"I can't find an audio device with ID '{device_id}'. "
                "Ask GET /devices/audio for the current list."
            )
        return int(index)

    def get_session_audio(self, session_id: UUID) -> "np.ndarray | None":
        """Recent raw audio from an active decode session, or None."""
        rx_mgr = self._rx_managers.get(session_id)
        if rx_mgr is None:
            return None
        audio = rx_mgr.get_recent_audio()
        return audio if len(audio) else None

    async def _build_guidance_player(self) -> "GuidancePlayer | None":
        """Guidance playback for this decode, when enabled in config.

        Eyes-free operation (PRODUCT.md) hangs off this: the operator hears
        the lock chime when VIS is found and a double chime on completion.
        """
        session_factory = self._db_session_factory
        if session_factory is None:
            return None

        def read() -> "GuidancePlayer | None":
            from sstv_core.config.manager import ConfigManager

            with session_factory() as db_session:
                guidance_config = ConfigManager(db_session).get_guidance_config()
            if not guidance_config.enabled:
                return None
            return GuidancePlayer(guidance_config)

        loop = asyncio.get_event_loop()
        try:
            return await loop.run_in_executor(None, read)
        except Exception as exc:
            logger.warning("Guidance unavailable: %s", exc)
            return None

    async def _read_decode_config(self) -> dict:
        """Read AFC/squelch/slant settings; documented defaults without a DB."""
        defaults = {
            "auto_afc": True,
            "afc_range_hz": 100.0,
            "auto_squelch": True,
            "squelch_threshold_db": -40.0,
            "image_save_directory": str(Path.home() / ".ssteve" / "images"),
            # Off, matching RXManager's own default. See the measurement
            # recorded at its call site: on the reference corpus Hough
            # correction lowered SSIM on 5 of 9 files, reporting -13 to -15
            # degrees of slant on pictures that had none.
            "decoder.slant_auto_correct": False,
        }
        # Where /config stores each one (routes/config.py _FIELD_TO_MANAGER_KEY).
        # This read the flat names until 2026-09-11, and no flat
        # "auto_squelch" exists in storage -- so every saved squelch and AFC
        # setting silently fell back to the defaults above, and an operator
        # could not turn squelch off for a decode at all.
        storage_keys = {
            "auto_afc": "decoder.afc_enabled",
            "afc_range_hz": "decoder.afc_range_hz",
            "auto_squelch": "audio.auto_squelch",
            "squelch_threshold_db": "audio.squelch_threshold_db",
            "image_save_directory": "image_save_directory",
            "decoder.slant_auto_correct": "decoder.slant_auto_correct",
        }
        session_factory = self._db_session_factory
        if session_factory is None:
            return defaults

        def read() -> dict:
            from sstv_core.config.manager import ConfigManager

            with session_factory() as db_session:
                config = ConfigManager(db_session)
                return {
                    key: config.get(storage_keys[key], default)
                    for key, default in defaults.items()
                }

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, read)

    async def _read_ptt_config(self) -> dict:
        """Read PTT settings from the configuration database.

        Falls back to the documented defaults when no database is wired.
        Until 2026-08-07 start_transmit never read config at all, so a
        DTR-keyed rig could never key regardless of what the user saved.
        """
        defaults = {
            "ptt_method": "vox",
            "ptt_serial_port": None,
            "ptt_serial_signal": "RTS",
            "ptt_pre_delay_ms": 500,
            "ptt_post_delay_ms": 200,
            "vox_preamble_ms": 500,
        }
        session_factory = self._db_session_factory
        if session_factory is None:
            return defaults

        def read() -> dict:
            from sstv_core.config.manager import ConfigManager

            with session_factory() as db_session:
                config = ConfigManager(db_session)
                return {
                    key: config.get(key, default)
                    for key, default in defaults.items()
                }

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, read)

    async def _read_spyserver_config(self) -> dict:
        """Read the saved SpyServer settings; documented defaults without a DB."""
        from sstv_core.config.manager import SpyServerSettings

        defaults = SpyServerSettings().model_dump()
        session_factory = self._db_session_factory
        if session_factory is None:
            return defaults

        def read() -> dict:
            from sstv_core.config.manager import ConfigManager

            with session_factory() as db_session:
                config = ConfigManager(db_session)
                return {
                    key: config.get(f"spyserver.{key}", default)
                    for key, default in defaults.items()
                }

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, read)

    async def _resolve_spyserver_target(
        self, band: str | None, frequency_hz: int | None
    ) -> dict:
        """Return the saved SpyServer settings, tuned as the request asked.

        The same precedence as the CLI: an exact frequency, else a band's
        calling frequency, else the saved frequency. Host, port, gain and
        stall timeout only come from config -- the shell saves a server
        once rather than sending it with every start.

        Raises:
            DecodeSourceError: Nothing to connect to, or nothing tunable.

        """
        target = await self._read_spyserver_config()

        if band is not None and frequency_hz is not None:
            raise DecodeSourceError(
                f"You gave me both a band ({band}) and a frequency "
                f"({frequency_hz} Hz), and I don't know which you meant.",
                suggested_action="Send band or frequency_hz, not both.",
            )
        if frequency_hz is not None:
            target["frequency_hz"] = frequency_hz
        elif band is not None:
            name = band.lower()
            hf_bands = ", ".join(sorted(BAND_PRESETS))
            if name in FM_BANDS:
                raise DecodeSourceError(
                    f"I can't listen on {band} yet -- it's FM, and I only "
                    "demodulate SSB.",
                    suggested_action=f"Use an HF band for now: {hf_bands}.",
                )
            if name not in BAND_PRESETS:
                raise DecodeSourceError(
                    f"I don't know a calling frequency for '{band}'.",
                    suggested_action=(
                        f"Try one of: {hf_bands} -- or send frequency_hz."
                    ),
                )
            target["frequency_hz"] = BAND_PRESETS[name]

        if not target["host"]:
            raise DecodeSourceError(
                "I don't know which SpyServer to connect to.",
                suggested_action=(
                    "Save one first: PATCH /config with spyserver_host "
                    "(and spyserver_port if it isn't 5555)."
                ),
            )
        return target

    def _build_ptt_controller(
        self,
        ptt_config: dict,
        serial_port: str | None,
        vox_enabled: bool,
    ) -> PTTController:
        """Construct a PTTController from request overrides plus saved config.

        Explicit request values (serial_port, vox_enabled) pick the method;
        everything else -- RTS-vs-DTR signal, delays, VOX preamble length --
        comes from configuration.
        """
        if serial_port:
            method = PTTMethod.SERIAL
            port = serial_port
        elif vox_enabled:
            method = PTTMethod.VOX
            port = None
        else:
            method = {
                "serial": PTTMethod.SERIAL,
                "vox": PTTMethod.VOX,
            }.get(str(ptt_config["ptt_method"]), PTTMethod.NONE)
            port = ptt_config["ptt_serial_port"]

        return PTTController(
            method=method,
            serial_port=port,
            serial_signal=str(ptt_config["ptt_serial_signal"]),
            pre_delay_ms=int(ptt_config["ptt_pre_delay_ms"]),
            post_delay_ms=int(ptt_config["ptt_post_delay_ms"]),
            vox_preamble_ms=int(ptt_config["vox_preamble_ms"]),
        )

    async def start_decode(
        self,
        session_id: UUID,
        mode: str | None,
        auto_detect: bool,
        timeout_seconds: float,
        save_image: bool,
        callsign: str | None,
        device_id: str | None,
        source: str = "audio",
        band: str | None = None,
        frequency_hz: int | None = None,
        file_path: str | None = None,
        preserve_evidence: bool = False,
        capture_directory: str | None = None,
        segment_seconds: float = 900.0,
    ) -> None:
        """Start real decode operation for a session.

        Args:
            session_id: UUID of the decode session
            mode: SSTV mode (e.g., "ScottieS1") or None for auto-detect
            auto_detect: Whether to auto-detect mode from VIS code
            timeout_seconds: Timeout for VIS detection
            save_image: Whether to save decoded image to disk
            callsign: Optional callsign for filename
            device_id: Audio input device ID as returned by GET /devices/audio
            source: "audio" (sound card) or "spyserver" (saved server)
            band: SpyServer only -- tune this band's calling frequency
            frequency_hz: SpyServer only -- tune this exact frequency
            file_path: File only -- the recording to replay
            preserve_evidence: SpyServer only -- retain continuous WAV evidence
            capture_directory: Optional destination for the evidence package
            segment_seconds: Maximum duration of one evidence WAV segment

        Raises:
            ValueError: If device_id matches no known audio device
            DecodeSourceError: If the SpyServer target can't be resolved

        """
        logger.info(
            "Starting decode session %s: mode=%s, auto_detect=%s, source=%s, "
            "device=%s, band=%s, frequency_hz=%s",
            session_id,
            mode,
            auto_detect,
            source,
            device_id,
            band,
            frequency_hz,
        )

        # Resolve the source BEFORE creating any state, so an unknown device
        # or an untunable band fails the request instead of silently opening
        # the default device or starting a session that can't hear anything.
        sdr_source: SpyServerSource | None = None
        file_source: FileSource | None = None
        if preserve_evidence and source != "spyserver":
            raise DecodeSourceError(
                "Continuous evidence capture needs a SpyServer source.",
                suggested_action="Send source: spyserver, or turn off preserve_evidence.",
            )
        if file_path is not None and source not in {"file", "sample"}:
            raise DecodeSourceError(
                "A file_path only means something when decoding a recording.",
                suggested_action="Send source: file, or drop file_path.",
            )
        device_index: int | None = None
        if source == "spyserver":
            target = await self._resolve_spyserver_target(band, frequency_hz)
            sdr_source = SpyServerSource(
                host=str(target["host"]),
                port=int(target["port"]),
                frequency_hz=int(target["frequency_hz"]),
                gain=None if target["gain"] is None else int(target["gain"]),
                stall_timeout_sec=float(target["stall_timeout_sec"]),
                capture_dir=(
                    capture_directory
                    or str(
                        Path.home()
                        / ".ssteve"
                        / "captures"
                        / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{session_id}"
                    )
                    if preserve_evidence
                    else None
                ),
                segment_seconds=segment_seconds,
            )
            receiver = station_key(f"{target['host']}:{target['port']}")
            own = {station_key(s) for s in target["my_stations"]}
            provenance: dict[str, Any] = {
                "source": "spyserver",
                "receiver": receiver,
                # Remote unless the operator named this server as theirs.
                # Being wrong in this direction only withholds an export.
                "heard_at": "my_station" if receiver in own else "remote",
                "frequency_hz": int(target["frequency_hz"]),
            }
        elif band is not None or frequency_hz is not None:
            raise DecodeSourceError(
                "Band and frequency only mean something for a SpyServer "
                "-- a sound card or a recording hears whatever it was tuned to.",
                suggested_action=(
                    "Send source: spyserver, or drop band/frequency_hz."
                ),
            )
        elif source in {"file", "sample"}:
            if not file_path:
                raise DecodeSourceError(
                    "I need a recording to decode.",
                    suggested_action="Send file_path along with source: file.",
                )
            try:
                file_source = FileSource(Path(file_path).expanduser())
            except (OSError, RuntimeError, ValueError) as exc:
                # soundfile raises LibsndfileError (a RuntimeError) for a
                # missing file and an unreadable one alike.
                raise DecodeSourceError(
                    f"I couldn't read {file_path} as audio.",
                    suggested_action=(
                        "Check the path on the server, and that it's a WAV, "
                        "FLAC or OGG recording."
                    ),
                ) from exc
            # The listen phase ends with the recording rather than sitting
            # on silence until the request's timeout.
            timeout_seconds = min(timeout_seconds, file_source.duration_sec + 2.0)
            # Where a recording was heard is not something the file says.
            # Unknown, never guessed.
            provenance = {
                "source": source,
                "receiver": None,
                "heard_at": None,
                "frequency_hz": None,
            }
        else:
            device_index = self._resolve_device_index(device_id)
            # A sound card is the operator's own radio. PRODUCT.md exists
            # partly to kill the virtual-cable chain that would make this
            # untrue (a WebSDR piped into an input), so it is not guarded.
            provenance = {
                "source": "audio",
                "receiver": None,
                "heard_at": "my_station",
                "frequency_hz": None,
            }

        # Create RX manager with the user's AFC/squelch settings -- these
        # knobs were stored and served by /config but consumed by nothing
        # until 2026-08-08.
        decode_config = await self._read_decode_config()
        guidance_player = await self._build_guidance_player()
        if guidance_player is not None:
            self._guidance_players[session_id] = guidance_player
        # Save where the user configured -- one directory, watched by the
        # library watcher and written by the decoder. (Previously hardcoded
        # here while the watcher watched the CONFIGURED directory, so
        # decoded images could land outside the library.)
        save_directory = Path(
            decode_config["image_save_directory"]
            or (Path.home() / ".ssteve" / "images")
        ).expanduser()
        rx_mgr = RXManager(
            # RXManager starts and stops whichever source it is given; the
            # SpyServer and file sources both deliver the same 48 kHz.
            stream_manager=sdr_source or file_source or self._stream_manager,
            sample_rate=48000,
            save_directory=save_directory,
            auto_afc=bool(decode_config["auto_afc"]),
            afc_range_hz=float(decode_config["afc_range_hz"]),
            # Open for SpyServer, as in the CLI -- the path every live decode
            # came through. The threshold is absolute, and SpyServer audio
            # sits wherever the receiver's gain puts it: two raw 20m
            # captures (KD2TT, VA2PGB) median -42 dB, and a -40 dB squelch
            # cut VIS detection to 2/10 and 8/10 from 10/10 open, because
            # skipped chunks also break the correlator's continuity. Those
            # captures are recordings, so a file replay is open for the same
            # reason: the squelch is a sound-card setting. Still
            # live-adjustable through PATCH /decode/{id}.
            auto_squelch=(
                bool(decode_config["auto_squelch"])
                and sdr_source is None
                and file_source is None
            ),
            squelch_threshold_db=float(decode_config["squelch_threshold_db"]),
            slant_correction=bool(decode_config["decoder.slant_auto_correct"]),
        )

        # Wire progress callback
        def on_spectrum(frame: Any) -> None:
            """Relay a waterfall row to the app channel.

            Fire-and-forget like on_progress: rx_manager calls this from
            the decode loop and must not wait on a socket.
            """
            _task = asyncio.create_task(  # noqa: RUF006
                broadcast_spectrum_frame(frame)
            )

        # getattr, not a direct call: the waterfall is an optional display,
        # and rx_manager itself treats it as off unless something asks. An
        # RX implementation without a spectrum producer must still decode
        # rather than fail at wiring time.
        set_spectrum = getattr(rx_mgr, "set_spectrum_callback", None)
        if set_spectrum is not None:
            set_spectrum(on_spectrum)

        stream_ended = False

        def on_progress(progress: RXProgress):
            """Relay rx_manager progress updates to the event loop."""
            nonlocal stream_ended
            # A dead stream ends the session now, not at the timeout. The
            # client latches the failure the moment it happens, but the
            # listen loop has no reason to look -- the CLI once spent 3.5
            # hours listening to a frozen buffer that way (#124). The
            # listening heartbeat is the tick that notices; completion then
            # reports it, because it can still tell a stall from a drop.
            if (
                sdr_source is not None
                and not stream_ended
                and sdr_source.stream_failure is not None
            ):
                stream_ended = True
                _cancel = asyncio.create_task(rx_mgr.cancel())  # noqa: RUF006
                return
            if progress.state == RXState.VIS_DETECTED and preserve_evidence:
                recorder = sdr_source.audio_recorder if sdr_source is not None else None
                if (
                    isinstance(recorder, SegmentedAudioRecorder)
                    and session_id not in self._evidence_candidates
                ):
                    self._evidence_candidates[session_id] = (
                        recorder.manifest.begin_candidate(
                            start_sample=max(
                                0, recorder.current_sample - 2 * recorder.sample_rate
                            ),
                            mode=progress.mode,
                            vis_confidence=progress.mode_confidence,
                            sync_evidence={"detector": "correlation_vis"},
                        )
                    )
            # Fire-and-forget by design: task lifetime is tied to the running loop.
            _task = asyncio.create_task(  # noqa: RUF006
                self._handle_rx_progress(session_id, progress)
            )

        rx_mgr.set_progress_callback(on_progress)
        self._rx_managers[session_id] = rx_mgr
        if sdr_source is not None:
            self._sdr_sources[session_id] = sdr_source
        self._provenance[session_id] = provenance
        self._session_started[session_id] = time.time()

        # Start decode as background task
        decode_task: asyncio.Task[Path | None]
        if preserve_evidence:
            self._continuous_sessions.add(session_id)
            decode_task = asyncio.create_task(
                self._receive_continuously(
                    session_id,
                    rx_mgr,
                    sdr_source,
                    device_index,
                    mode if not auto_detect else None,
                    timeout_seconds,
                    save_image,
                    callsign,
                )
            )
        else:
            decode_task = asyncio.create_task(
                rx_mgr.receive(
                    input_device_index=device_index,
                    mode=mode if not auto_detect else None,
                    timeout_sec=timeout_seconds,
                    save_image=save_image,
                    callsign=callsign,
                )
            )
        self._decode_tasks[session_id] = decode_task

        # Handle completion
        if preserve_evidence:
            decode_task.add_done_callback(
                lambda t: asyncio.create_task(
                    self._handle_continuous_complete(session_id, t)
                )
            )
        else:
            decode_task.add_done_callback(
                lambda t: asyncio.create_task(
                    self._handle_decode_complete(session_id, t)
                )
            )

        logger.info("Decode task started for session %s", session_id)

    def _finish_evidence_candidate(
        self,
        session_id: UUID,
        recorder: SegmentedAudioRecorder | None,
        status: str,
        **facts: Any,
    ) -> None:
        """Give the current candidate one terminal classification."""
        candidate_id = self._evidence_candidates.pop(session_id, None)
        if candidate_id is None or recorder is None:
            return
        recorder.manifest.finish_candidate(
            candidate_id,
            status,
            end_sample=recorder.current_sample,
            **facts,
        )

    async def _announce_continuous_image(
        self,
        session_id: UUID,
        result: Path,
        rx_mgr: RXManager,
        recorder: SegmentedAudioRecorder | None,
    ) -> None:
        """Save, account for and emit one image without ending the day."""
        metrics = rx_mgr.get_decode_metrics()
        fskid = rx_mgr.get_fskid_result()
        rsv_report = (
            RSVCalculator().calculate(metrics).to_string()
            if metrics is not None
            else None
        )
        image_id = None
        if self._db_session_factory:
            db_image_id = await self._create_image_record(
                session_id, result, metrics, fskid
            )
            if db_image_id is not None:
                image_id = str(db_image_id_to_uuid(db_image_id))
        session_data = await session_manager.get_decode_session(session_id)
        mode_str = session_data.metadata.get("mode") if session_data else None
        await session_manager.update_decode_state(
            session_id,
            DecodeState.LISTENING,
            {"filepath": str(result), "image_id": image_id},
        )
        await websocket_manager.broadcast(
            session_id,
            DecodeCompleteEvent(
                image_id=UUID(image_id) if image_id else None,
                filepath=str(result),
                mode=self._mode_enum(mode_str),
                duration_seconds=self._session_duration(session_id),
                rsv_report=rsv_report,
                fskid_detected=fskid is not None,
                fskid_checksum_valid=(
                    bool(fskid.checksum_valid) if fskid is not None else None
                ),
                listening_continues=True,
            ).model_dump(mode="json"),
        )
        self._finish_evidence_candidate(
            session_id,
            recorder,
            "decoded",
            image_id=image_id,
            image_path=str(result),
            mode=mode_str,
            rsv=rsv_report,
            snr_db=getattr(metrics, "snr_db", None),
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

    async def _receive_continuously(
        self,
        session_id: UUID,
        rx_mgr: RXManager,
        source: SpyServerSource | None,
        device_index: int | None,
        mode: str | None,
        timeout_seconds: float,
        save_image: bool,
        callsign: str | None,
    ) -> None:
        """Keep one radio stream and ledger alive across every picture."""
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        try:
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                if source is not None and source.stream_failure is not None:
                    break
                result = await rx_mgr.receive(
                    input_device_index=device_index,
                    mode=mode,
                    timeout_sec=remaining,
                    save_image=save_image,
                    callsign=callsign,
                )
                recorder = source.audio_recorder if source is not None else None
                segmented = (
                    recorder if isinstance(recorder, SegmentedAudioRecorder) else None
                )
                if result is not None:
                    await self._announce_continuous_image(
                        session_id, result, rx_mgr, segmented
                    )
                    continue
                unsupported = rx_mgr.get_unsupported_mode()
                if unsupported:
                    self._finish_evidence_candidate(
                        session_id,
                        segmented,
                        "unsupported_mode",
                        mode=unsupported,
                        detail=f"No production decoder for {unsupported}.",
                    )
                    continue
                if source is not None and source.stream_failure is not None:
                    self._finish_evidence_candidate(
                        session_id,
                        segmented,
                        "stream_failure",
                        detail=source.stream_failure.message,
                    )
                    break
                self._finish_evidence_candidate(
                    session_id,
                    segmented,
                    "incomplete_signal",
                    detail="The signal ended before a complete image was decoded.",
                )
                break
        except asyncio.CancelledError:
            recorder = source.audio_recorder if source is not None else None
            segmented = recorder if isinstance(recorder, SegmentedAudioRecorder) else None
            self._finish_evidence_candidate(
                session_id, segmented, "incomplete_signal", detail="Session stopped."
            )
            raise
        except Exception as exc:
            recorder = source.audio_recorder if source is not None else None
            segmented = recorder if isinstance(recorder, SegmentedAudioRecorder) else None
            self._finish_evidence_candidate(
                session_id, segmented, "decoder_failure", detail=str(exc)
            )
            raise
        finally:
            if source is not None:
                source.close_recording()

    async def _handle_continuous_complete(
        self, session_id: UUID, task: asyncio.Task
    ) -> None:
        """End a day with exactly one truthful terminal event."""
        source = self._sdr_sources.get(session_id)
        try:
            task.result()
            failure = source.stream_failure if source is not None else None
            if failure is not None:
                stalled = isinstance(failure, StreamStalledError)
                event = ErrorEvent(
                    error_code="STREAM_STALLED" if stalled else "STREAM_LOST",
                    message=failure.message,
                    recoverable=True,
                    suggested_action=failure.suggested_action or None,
                ).model_dump(mode="json")
                await session_manager.finalize_decode_state(
                    session_id,
                    DecodeState.FAILED,
                    {"error": failure.message},
                    lambda: websocket_manager.broadcast(session_id, event),
                )
            else:
                event = ErrorEvent(
                    error_code="CAPTURE_COMPLETE",
                    message="The unattended capture window is complete.",
                    recoverable=True,
                    suggested_action="Review and verify the evidence report.",
                ).model_dump(mode="json")
                await session_manager.finalize_decode_state(
                    session_id,
                    DecodeState.STOPPED,
                    {},
                    lambda: websocket_manager.broadcast(session_id, event),
                )
        except asyncio.CancelledError:
            await session_manager.update_decode_state(session_id, DecodeState.STOPPED)
        except Exception as exc:
            event = ErrorEvent(
                error_code="DECODE_ERROR", message=str(exc), recoverable=False
            ).model_dump(mode="json")
            await session_manager.finalize_decode_state(
                session_id,
                DecodeState.FAILED,
                {"error": str(exc)},
                lambda: websocket_manager.broadcast(session_id, event),
            )
        finally:
            self._rx_managers.pop(session_id, None)
            self._decode_tasks.pop(session_id, None)
            self._sdr_sources.pop(session_id, None)
            self._provenance.pop(session_id, None)
            self._session_started.pop(session_id, None)
            self._guidance_players.pop(session_id, None)
            self._evidence_candidates.pop(session_id, None)
            self._continuous_sessions.discard(session_id)

    async def stop_decode(self, session_id: UUID) -> None:
        """Stop active decode operation.

        Args:
            session_id: UUID of the decode session to stop

        """
        logger.info("Stopping decode session %s", session_id)

        # Cancel RX manager
        rx_mgr = self._rx_managers.get(session_id)
        if rx_mgr:
            await rx_mgr.cancel()

        # Cancel background task
        task = self._decode_tasks.get(session_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self._rx_managers.pop(session_id, None)
        self._decode_tasks.pop(session_id, None)
        self._sdr_sources.pop(session_id, None)
        self._provenance.pop(session_id, None)
        self._evidence_candidates.pop(session_id, None)
        self._continuous_sessions.discard(session_id)

        logger.info("Decode session %s stopped", session_id)

    async def start_transmit(
        self,
        session_id: UUID,
        image_path: str,
        mode: str,
        device_id: str | None,
        vox_enabled: bool,
        serial_port: str | None,
        callsign: str | None = None,
    ) -> None:
        """Start real transmit operation for a session.

        Args:
            session_id: UUID of the transmit session
            image_path: Path to image file to transmit
            mode: SSTV mode (e.g., "ScottieS1")
            device_id: Audio output device ID (string integer)
            vox_enabled: Whether to use VOX (voice-activated) PTT
            serial_port: Serial port for PTT control (e.g., "/dev/ttyUSB0")
            callsign: Optional operator callsign to overlay on the image

        Raises:
            RuntimeError: If audio device or PTT device not found

        """
        logger.info(
            "Starting transmit session %s: mode=%s, device=%s, vox=%s, port=%s",
            session_id,
            mode,
            device_id,
            vox_enabled,
            serial_port,
        )

        # Map public API values explicitly so unsupported modes cannot be sent
        # with a mismatched VIS header and scanline encoder.
        from sstv_core.encode.vis_generator import SSTVMode

        mode_map = {
            "ScottieS1": SSTVMode.SCOTTIE_S1,
            "MartinM1": SSTVMode.MARTIN_M1,
            "Robot36": SSTVMode.ROBOT_36,
        }
        try:
            sstv_mode = mode_map[mode]
        except KeyError as exc:
            supported = ", ".join(mode_map)
            raise ValueError(
                f"Unsupported transmit mode {mode!r}; implemented modes: {supported}"
            ) from exc

        # Resolve the device BEFORE creating any state, so an unknown ID
        # fails the request instead of silently keying the default device.
        device_index = self._resolve_device_index(device_id)

        # PTT: the request picks the method; RTS-vs-DTR, delays, and VOX
        # preamble come from saved configuration.
        ptt_config = await self._read_ptt_config()
        ptt = self._build_ptt_controller(ptt_config, serial_port, vox_enabled)
        logger.info(
            "PTT: method=%s signal=%s pre=%dms post=%dms",
            ptt.method.name,
            ptt_config["ptt_serial_signal"],
            int(ptt_config["ptt_pre_delay_ms"]),
            int(ptt_config["ptt_post_delay_ms"]),
        )

        # Create TX manager
        tx_mgr = TXManager(
            stream_manager=self._stream_manager,
            ptt_controller=ptt,
            sample_rate=48000,
        )

        # Wire progress callback
        def on_progress(progress: TXProgress):
            """Relay tx_manager progress updates to the event loop."""
            # Fire-and-forget by design: task lifetime is tied to the running loop.
            _task = asyncio.create_task(  # noqa: RUF006
                self._handle_tx_progress(session_id, progress)
            )

        tx_mgr.set_progress_callback(on_progress)
        self._tx_managers[session_id] = tx_mgr

        # Store image path for later database record creation
        self._transmit_image_paths[session_id] = Path(image_path)
        self._session_started[session_id] = time.time()

        # Start transmit as background task
        transmit_task = asyncio.create_task(
            tx_mgr.transmit(
                image_source=Path(image_path),
                mode=sstv_mode,
                output_device_index=device_index,
                callsign=callsign,
            )
        )
        self._transmit_tasks[session_id] = transmit_task

        # Handle completion
        transmit_task.add_done_callback(
            lambda t: asyncio.create_task(
                self._handle_transmit_complete(session_id, t)
            )
        )

        logger.info("Transmit task started for session %s", session_id)

    async def stop_transmit(self, session_id: UUID) -> None:
        """Stop active transmit operation.

        Args:
            session_id: UUID of the transmit session to stop

        """
        logger.info("Stopping transmit session %s", session_id)

        # Cancel TX manager
        tx_mgr = self._tx_managers.get(session_id)
        if tx_mgr:
            await tx_mgr.cancel()

        # Cancel background task
        task = self._transmit_tasks.get(session_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self._tx_managers.pop(session_id, None)
        self._transmit_tasks.pop(session_id, None)
        self._transmit_image_paths.pop(session_id, None)

        logger.info("Transmit session %s stopped", session_id)

    async def shutdown(self) -> None:
        """Stop every active operation. Called from the API lifespan on exit.

        Transmits go first: a decode left running leaks an input stream, but a
        transmit left running can leave the radio keyed (RTS/DTR still
        asserted) after the process is gone. Shutdown is time-bounded by
        SIGTERM, so the hazard gets the guaranteed slot.

        Each stop is isolated -- one session failing must not strand the rest,
        since the whole point is that nothing is left keyed. Session IDs are
        snapshotted because stop_* mutates the dicts we would be iterating.
        """
        transmit_ids = list(self._transmit_tasks.keys())
        decode_ids = list(self._decode_tasks.keys())
        if not transmit_ids and not decode_ids:
            return

        logger.info(
            "Shutdown: stopping %d transmit and %d decode session(s)",
            len(transmit_ids),
            len(decode_ids),
        )
        for session_id in transmit_ids:
            try:
                await self.stop_transmit(session_id)
            except Exception as e:
                logger.error(
                    "Shutdown: failed to stop transmit session %s: %s",
                    session_id,
                    e,
                    exc_info=True,
                )
        for session_id in decode_ids:
            try:
                await self.stop_decode(session_id)
            except Exception as e:
                logger.error(
                    "Shutdown: failed to stop decode session %s: %s",
                    session_id,
                    e,
                    exc_info=True,
                )

    @staticmethod
    def _mode_enum(mode: str | None) -> SSTVMode | None:
        """Public mode string to enum; None when unknown rather than a guess."""
        if not mode:
            return None
        try:
            return SSTVMode(mode)
        except ValueError:
            return None

    def _session_duration(self, session_id: UUID) -> float:
        started = self._session_started.get(session_id)
        return max(0.0, time.time() - started) if started else 0.0

    async def _handle_rx_progress(
        self, session_id: UUID, progress: RXProgress
    ) -> None:
        """Handle decode progress updates and emit WebSocket events.

        Args:
            session_id: UUID of the decode session
            progress: RXProgress object from rx_manager

        """
        # Update session metadata
        rx_mgr = self._rx_managers.get(session_id)
        live_snr = rx_mgr.current_snr_db if rx_mgr else None
        metadata = {
            "mode": progress.mode,
            "mode_confidence": progress.mode_confidence,
            "progress_percent": progress.percent_complete,
            "scanlines_received": progress.current_line,
            "signal_quality": progress.signal_quality,
            "snr_db": live_snr,
            # total_lines is 0 before a decoder is chosen; report null rather
            # than a zero the client would render as a real scanline count.
            "total_scanlines": progress.total_lines or None,
            "vis_detected": progress.state
            not in (RXState.IDLE, RXState.LISTENING),
        }

        # AFC lock, so the operator can verify it (PRODUCT.md #5). The
        # measured offset is reported even when auto_afc is off and nothing
        # was corrected -- knowing you are 40 Hz out is the point.
        rx_mgr = self._rx_managers.get(session_id)
        if rx_mgr is not None:
            afc_locked, afc_offset_hz, afc_applied_hz = rx_mgr.get_afc_state()
            metadata["afc_locked"] = afc_locked
            metadata["afc_correction_applied_hz"] = afc_applied_hz
            if afc_offset_hz is not None:
                metadata["frequency_offset_hz"] = afc_offset_hz

        # Emit audio levels event (mono monitoring - single channel)
        # Audio levels are calculated by AudioStreamManager and passed via progress
        # Emit at 10Hz rate (throttled in rx_manager to avoid spam)
        audio_levels = getattr(progress, "audio_levels", None)
        if audio_levels:
            # Convert linear RMS/peak to dB for display
            rms_db = 20.0 * np.log10(audio_levels.rms + 1e-10) if audio_levels.rms > 0 else -120.0
            peak_db = (
                20.0 * np.log10(audio_levels.peak + 1e-10) if audio_levels.peak > 0 else -120.0
            )

            await websocket_manager.broadcast(
                session_id,
                AudioLevelsEvent(
                    left_db=rms_db,
                    right_db=rms_db,  # Mono = same left/right
                    peak_db=peak_db,
                    is_clipping=bool(audio_levels.is_clipping),
                ).model_dump(mode="json"),
            )

        # Map RX state to API state
        state_map = {
            RXState.LISTENING: DecodeState.LISTENING,
            RXState.VIS_DETECTED: DecodeState.LISTENING,
            RXState.DECODING: DecodeState.DECODING,
            RXState.SAVING: DecodeState.DECODING,
            RXState.COMPLETE: DecodeState.COMPLETED,
            RXState.STOPPED: DecodeState.STOPPED,
            # Do not expose a terminal error state from progress.  The
            # completed-task handler has the typed stream failure and emits
            # its final event together with the state transition.  Publishing
            # FAILED here let a client observe failure before it could learn
            # whether the stream stalled, disconnected, or the decoder erred.
            RXState.ERROR: DecodeState.LISTENING,
        }
        api_state = state_map.get(progress.state, DecodeState.LISTENING)
        if session_id in self._continuous_sessions and progress.state in {
            RXState.COMPLETE,
            RXState.STOPPED,
        }:
            # One picture ended, not the unattended receive session.
            api_state = DecodeState.LISTENING

        # Update session state
        try:
            await session_manager.update_decode_state(session_id, api_state, metadata)
        except ValueError as e:
            logger.warning("Failed to update session state: %s", e)

        # Emit WebSocket events
        if progress.state == RXState.VIS_DETECTED:
            player = self._guidance_players.get(session_id)
            if player is not None:
                player.play_lock_chime()
            mode_enum = self._mode_enum(progress.mode)
            if mode_enum is not None:
                await websocket_manager.broadcast(
                    session_id,
                    VISDetectedEvent(
                        mode=mode_enum,
                        confidence=progress.mode_confidence,
                    ).model_dump(mode="json"),
                )
            logger.info(
                "VIS detected for session %s: %s (%.2f confidence)",
                session_id,
                progress.mode,
                progress.mode_confidence,
            )

        elif progress.state == RXState.DECODING:
            # Every fifth line, as before -- but carrying the pixels for
            # every line *since* the last event rather than only the
            # fifth. The old throttle simply dropped four lines in five,
            # which was fine for an event of numbers and would paint the
            # canvas in visible chunks now that pixels ride along.
            # PRODUCT.md #6 asks for no buffering delay; batching keeps
            # the event rate and loses no pixel.
            if (
                progress.current_line % 5 == 0
                or progress.current_line == progress.total_lines
            ):
                sent_through = self._last_scanline_sent.get(session_id, 0)
                rows, first_row = self._rows_since(
                    session_id, sent_through, progress.current_line
                )
                frequency_offset = metadata.get("frequency_offset_hz")
                afc_correction = metadata.get("afc_correction_applied_hz")
                await websocket_manager.broadcast(
                    session_id,
                    ScanlineUpdateEvent(
                        scanline_number=progress.current_line,
                        total_scanlines=max(1, progress.total_lines),
                        progress_percent=min(100.0, max(0.0, progress.percent_complete)),
                        signal_quality=min(1.0, max(0.0, progress.signal_quality)),
                        snr_db=live_snr,
                        frequency_offset_hz=(
                            float(frequency_offset)
                            if isinstance(frequency_offset, int | float)
                            else None
                        ),
                        afc_locked=bool(metadata.get("afc_locked", False)),
                        afc_correction_applied_hz=(
                            float(afc_correction)
                            if isinstance(afc_correction, int | float)
                            else None
                        ),
                        rgb_rows=rows,
                        first_row=first_row,
                    ).model_dump(mode="json"),
                )
                self._last_scanline_sent[session_id] = progress.current_line

    def _rows_since(
        self, session_id: UUID, sent_through: int, current_line: int
    ) -> tuple[list[list[int]] | None, int | None]:
        """Pixels for the lines decoded since the last event.

        Reads the decoder's own partial buffer rather than keeping a
        second copy: the decoder writes each row as it finishes it, so
        the buffer already holds exactly what has been decoded.

        Returns (None, None) when there is nothing new or no buffer to
        read -- a headless decode has no canvas, and an event carrying a
        kilobyte nothing reads is waste.
        """
        rx_mgr = self._rx_managers.get(session_id)
        decoder = getattr(rx_mgr, "active_decoder", None) if rx_mgr else None
        buffer = getattr(decoder, "image_buffer", None) if decoder else None
        if buffer is None:
            return None, None
        start = max(0, sent_through)
        end = max(start, min(int(current_line), len(buffer)))
        if end <= start:
            return None, None
        rows = rows_to_rgb_payload(buffer[start:end])
        if not rows:
            return None, None
        # The cap keeps the newest rows, so the first one is not
        # necessarily at `start`.
        return rows, end - len(rows)

    def get_rx_manager(self, session_id: UUID) -> Any | None:
        """Return the RXManager for a live session, or None (#56).

        The live-adjust route needs the running decoder itself, not the
        stored config: changing config affects the next session, and the
        whole point is to reach the one already in progress.
        """
        return self._rx_managers.get(session_id)

    async def _handle_decode_complete(
        self, session_id: UUID, task: asyncio.Task
    ) -> None:
        """Handle decode completion or error.

        Args:
            session_id: UUID of the decode session
            task: Completed asyncio.Task from rx_manager.receive()

        """
        logger.info("Decode task completed for session %s", session_id)

        try:
            result = task.result()  # Path to saved image or None

            if result:
                # Decode succeeded
                logger.info("Decode succeeded: %s", result)
                player = self._guidance_players.get(session_id)
                if player is not None:
                    player.play_complete_chime()

                # Read metrics/FSKID before the DB branch: the completion
                # event should carry the RSV report and FSKID outcome even
                # when the database is disabled and no record is written.
                rx_mgr = self._rx_managers.get(session_id)
                metrics = rx_mgr.get_decode_metrics() if rx_mgr else None
                fskid = rx_mgr.get_fskid_result() if rx_mgr else None
                rsv_report = (
                    RSVCalculator().calculate(metrics).to_string()
                    if metrics is not None
                    else None
                )

                # Create database record if database is enabled
                image_id = None
                if self._db_session_factory:
                    db_image_id = await self._create_image_record(
                        session_id, result, metrics, fskid
                    )
                    if db_image_id is not None:
                        image_id = str(db_image_id_to_uuid(db_image_id))

                await session_manager.update_decode_state(
                    session_id,
                    DecodeState.COMPLETED,
                    {
                        "filepath": str(result),
                        "image_id": image_id,
                    },
                )

                session_data = await session_manager.get_decode_session(session_id)
                mode_str = (
                    session_data.metadata.get("mode") if session_data else None
                )
                await websocket_manager.broadcast(
                    session_id,
                    DecodeCompleteEvent(
                        image_id=UUID(image_id) if image_id else None,
                        filepath=str(result),
                        mode=self._mode_enum(mode_str),
                        duration_seconds=self._session_duration(session_id),
                        rsv_report=rsv_report,
                        fskid_detected=fskid is not None,
                        fskid_checksum_valid=(
                            bool(fskid.checksum_valid) if fskid is not None else None
                        ),
                    ).model_dump(mode="json"),
                )
            else:
                # Decode failed or cancelled
                rx_mgr = self._rx_managers.get(session_id)
                sdr_source = self._sdr_sources.get(session_id)
                failure = sdr_source.stream_failure if sdr_source else None
                unsupported = rx_mgr.get_unsupported_mode() if rx_mgr else None
                # The stream first. A stream that died also returns no
                # image, and checking anything else before it would report
                # a dead link as a quiet band -- the one thing this path
                # must never do.
                if failure is not None:
                    stalled = isinstance(failure, StreamStalledError)
                    cause = (
                        "that's the server or the radio"
                        if stalled
                        else "that's the network"
                    )
                    logger.warning(
                        "Session %s: stream %s: %s",
                        session_id,
                        "stalled" if stalled else "lost",
                        failure.message,
                    )
                    event = ErrorEvent(
                        error_code="STREAM_STALLED" if stalled else "STREAM_LOST",
                        message=(
                            f"{failure.message} I stopped listening -- "
                            f"{cause}, not a weak signal."
                        ),
                        recoverable=True,
                        suggested_action=failure.suggested_action or None,
                    ).model_dump(mode="json")
                    await session_manager.finalize_decode_state(
                        session_id,
                        DecodeState.FAILED,
                        {"error": failure.message},
                        lambda: websocket_manager.broadcast(session_id, event),
                    )
                elif unsupported:
                    # VIS identified the mode; we have no decoder for it yet.
                    # A clean stop with an explanation, not a FAILED session --
                    # nothing broke, the operator just needs to know why.
                    # Import the class here rather than using the module-level
                    # RXManager name: what SSTeVe can decode is a fact about
                    # the decoder, and reading it through a rebindable global
                    # lets a substituted RXManager change what we claim.
                    from sstv_core.decode.rx_manager import (
                        RXManager as _RXManager,
                    )

                    supported = ", ".join(_RXManager.DECODABLE_MODES)
                    logger.info(
                        "Session %s stopped: %s detected, no decoder available",
                        session_id,
                        unsupported,
                    )
                    await session_manager.update_decode_state(
                        session_id,
                        DecodeState.STOPPED,
                        {"unsupported_mode": unsupported},
                    )
                    await websocket_manager.broadcast(
                        session_id,
                        ErrorEvent(
                            error_code="UNSUPPORTED_MODE",
                            message=(
                                f"I heard {unsupported}, but I can't decode it "
                                f"yet -- I only have decoders for {supported}."
                            ),
                            recoverable=True,
                            suggested_action=(
                                f"Ask your correspondent to send in one of: "
                                f"{supported}."
                            ),
                        ).model_dump(mode="json"),
                    )
                else:
                    # A listen that heard no transmission. Not a failure --
                    # the band is silent 97.4% of the time -- but the
                    # operator is owed which kind of silence it was: a quiet
                    # band and a deaf receiver produce identical output and
                    # call for opposite responses. The CLI has said so since
                    # #90; over the API the session simply stopped, and the
                    # window had nothing to show.
                    loudest = (
                        rx_mgr.get_loudest_listening_rms()
                        if rx_mgr is not None
                        and hasattr(rx_mgr, "get_loudest_listening_rms")
                        else 0.0
                    )
                    message, detail, action = nothing_heard(loudest)
                    logger.info(
                        "Session %s heard nothing (loudest %.6f RMS)",
                        session_id,
                        loudest,
                    )
                    await session_manager.update_decode_state(
                        session_id,
                        DecodeState.STOPPED,
                        {"nothing_heard": message, "loudest_rms": loudest},
                    )
                    await websocket_manager.broadcast(
                        session_id,
                        ErrorEvent(
                            error_code="NOTHING_HEARD",
                            message=f"{message} {detail}",
                            recoverable=True,
                            suggested_action=action,
                        ).model_dump(mode="json"),
                    )

        except asyncio.CancelledError:
            logger.info("Decode cancelled for session %s", session_id)
            await session_manager.update_decode_state(
                session_id,
                DecodeState.STOPPED,
            )

        except SpyServerError as e:
            # Raised while opening the stream -- unreachable host, a
            # protocol mismatch, a gain past this device's ladder. The
            # source already wrote copy for the operator; use it rather
            # than a bare DECODE_ERROR with no way forward.
            logger.warning("Session %s: SpyServer unavailable: %s", session_id, e.message)
            await session_manager.update_decode_state(
                session_id,
                DecodeState.FAILED,
                {"error": e.message},
            )
            await websocket_manager.broadcast(
                session_id,
                ErrorEvent(
                    error_code="SPYSERVER_UNAVAILABLE",
                    message=e.message,
                    recoverable=True,
                    suggested_action=e.suggested_action or None,
                ).model_dump(mode="json"),
            )

        except Exception as e:
            logger.error(
                "Decode error for session %s: %s", session_id, e, exc_info=True
            )
            await session_manager.update_decode_state(
                session_id,
                DecodeState.FAILED,
                {"error": str(e)},
            )

            await websocket_manager.broadcast(
                session_id,
                ErrorEvent(
                    error_code="DECODE_ERROR",
                    message=str(e),
                ).model_dump(mode="json"),
            )

        finally:
            # Cleanup
            self._rx_managers.pop(session_id, None)
            self._decode_tasks.pop(session_id, None)
            self._sdr_sources.pop(session_id, None)
            self._provenance.pop(session_id, None)
            self._session_started.pop(session_id, None)
            self._guidance_players.pop(session_id, None)
            logger.info("Decode resources cleaned up for session %s", session_id)

    async def _create_image_record(
        self,
        session_id: UUID,
        filepath: Path,
        metrics: "DecodeMetrics | None" = None,
        fskid: "FSKIDResult | None" = None,
    ) -> int | None:
        """Create database record for decoded image.

        Args:
            session_id: UUID of the decode session
            filepath: Path to saved image file
            metrics: Measured decode metrics for Auto-RSV (None = not collected)
            fskid: FSKID decode result, if a callsign ID followed the image

        Returns:
            Database ID of created record, or None if failed

        """
        session_factory = self._db_session_factory
        if session_factory is None:
            logger.info("Database disabled; skipping record for image %s", filepath)
            return None

        try:
            # Get session metadata
            session_data = await session_manager.get_decode_session(session_id)
            if not session_data:
                logger.warning("Session %s not found for database record creation", session_id)
                return None

            metadata = session_data.metadata
            mode = metadata.get("mode", "Unknown")
            callsign = metadata.get("callsign")
            signal_quality = metadata.get("signal_quality", 0.0)
            # Absent only for a session this manager didn't start, which
            # leaves the row's provenance NULL -- unknown, never guessed.
            provenance = self._provenance.get(session_id, {})

            # Create database record in thread pool (SQLAlchemy is synchronous)
            from sstv_core.database.models import SSTVImage

            def create_record() -> int:
                """Create the database record synchronously."""
                with session_factory() as db_session:
                    # Extract filename from path
                    filename = filepath.name

                    # Measured signal metrics + Auto-RSV report, when the
                    # decode collected them. Absent metrics stay NULL --
                    # never fabricated.
                    rsv_kwargs = {}
                    if metrics is not None:
                        report = RSVCalculator().calculate(metrics)
                        rsv_kwargs = {
                            "rx_snr_db": round(metrics.snr_db, 1)
                            if metrics.noise_floor > 0
                            else None,
                            "rx_peak_amplitude": metrics.peak_amplitude or None,
                            "rx_noise_floor": metrics.noise_floor or None,
                            "rsv_readability": report.readability,
                            "rsv_signal": report.signal,
                            "rsv_video": report.video,
                            "rsv_report": report.to_string(),
                            "decode_metrics_json": metrics.to_json(),
                        }

                    # FSKID: store the detection outcome; adopt the decoded
                    # callsign only when the checksum validated and the user
                    # didn't supply one themselves.
                    fskid_kwargs = {}
                    record_callsign = callsign
                    if fskid is not None:
                        fskid_kwargs = {
                            "fskid_detected": True,
                            "fskid_confidence": float(fskid.confidence),
                            "fskid_checksum_valid": bool(fskid.checksum_valid),
                        }
                        if fskid.checksum_valid and not record_callsign:
                            record_callsign = fskid.callsign

                    # Create record
                    db_image = SSTVImage(
                        filename=filename,
                        filepath=str(filepath),
                        mode=mode,
                        callsign=record_callsign,
                        rx_quality_score=signal_quality,
                        is_received=True,  # This is a received image
                        source=provenance.get("source"),
                        receiver=provenance.get("receiver"),
                        heard_at=provenance.get("heard_at"),
                        frequency_hz=provenance.get("frequency_hz"),
                        **rsv_kwargs,
                        **fskid_kwargs,
                    )

                    db_session.add(db_image)
                    db_session.commit()

                    image_id = db_image.id
                    logger.info(
                        "Created database record for image: id=%d, path=%s",
                        image_id,
                        filepath,
                    )
                    return image_id

            # Run in thread pool to avoid blocking
            loop = asyncio.get_event_loop()
            image_id = await loop.run_in_executor(None, create_record)
            return image_id

        except Exception as e:
            logger.error(
                "Failed to create database record for image %s: %s",
                filepath,
                e,
                exc_info=True,
            )
            return None

    async def _create_transmit_image_record(
        self, session_id: UUID, filepath: Path
    ) -> int | None:
        """Create database record for transmitted image.

        Args:
            session_id: UUID of the transmit session
            filepath: Path to transmitted image file

        Returns:
            Database ID of created record, or None if failed

        """
        session_factory = self._db_session_factory
        if session_factory is None:
            logger.info("Database disabled; skipping record for image %s", filepath)
            return None

        try:
            # Get session metadata
            session_data = await session_manager.get_transmit_session(session_id)
            if not session_data:
                logger.warning("Session %s not found for database record creation", session_id)
                return None

            metadata = session_data.metadata
            mode = metadata.get("mode", "Unknown")
            callsign = metadata.get("callsign")

            # Create database record in thread pool (SQLAlchemy is synchronous)
            from sstv_core.database.models import SSTVImage

            def create_record() -> int:
                """Create the database record synchronously."""
                with session_factory() as db_session:
                    # Extract filename from path
                    filename = filepath.name

                    # Create record
                    db_image = SSTVImage(
                        filename=filename,
                        filepath=str(filepath),
                        mode=mode,
                        callsign=callsign,
                        is_received=False,  # This is a transmitted image
                    )

                    db_session.add(db_image)
                    db_session.commit()

                    image_id = db_image.id
                    logger.info(
                        "Created database record for transmitted image: id=%d, path=%s",
                        image_id,
                        filepath,
                    )
                    return image_id

            # Run in thread pool to avoid blocking
            loop = asyncio.get_event_loop()
            image_id = await loop.run_in_executor(None, create_record)
            return image_id

        except Exception as e:
            logger.error(
                "Failed to create database record for transmitted image %s: %s",
                filepath,
                e,
                exc_info=True,
            )
            return None

    async def _handle_tx_progress(
        self, session_id: UUID, progress: TXProgress
    ) -> None:
        """Handle transmit progress updates and emit WebSocket events.

        Args:
            session_id: UUID of the transmit session
            progress: TXProgress object from tx_manager

        """
        # Update session metadata
        metadata = {
            "progress_percent": progress.percent_complete,
            "scanlines_transmitted": progress.current_line,
            "elapsed_seconds": progress.elapsed_sec,
        }

        # Map TX state to API state
        state_map = {
            TXState.PREPARING: TransmitState.PENDING,
            TXState.KEYING: TransmitState.PTT_ENGAGED,
            TXState.TRANSMITTING: TransmitState.TRANSMITTING,
            TXState.UNKEYING: TransmitState.TRANSMITTING,
            TXState.COMPLETE: TransmitState.COMPLETED,
            TXState.ERROR: TransmitState.FAILED,
        }
        api_state = state_map.get(progress.state, TransmitState.PENDING)

        # Update session state
        try:
            await session_manager.update_transmit_state(
                session_id, api_state, metadata
            )
        except ValueError as e:
            logger.warning("Failed to update transmit session state: %s", e)

        # Emit WebSocket events (throttle to every 10% progress)
        if progress.percent_complete % 10 < 1 or progress.state == TXState.COMPLETE:
            await websocket_manager.broadcast(
                session_id,
                TransmitProgressEvent(
                    progress_percent=min(100.0, max(0.0, progress.percent_complete)),
                    current_scanline=max(0, progress.current_line),
                    time_remaining_seconds=max(0.0, progress.remaining_sec),
                ).model_dump(mode="json"),
            )

    async def _handle_transmit_complete(
        self, session_id: UUID, task: asyncio.Task
    ) -> None:
        """Handle transmit completion or error.

        Args:
            session_id: UUID of the transmit session
            task: Completed asyncio.Task from tx_manager.transmit()

        """
        logger.info("Transmit task completed for session %s", session_id)

        try:
            success = task.result()  # Boolean

            if success:
                logger.info("Transmit succeeded for session %s", session_id)

                # Create database record if database is enabled and we have the image path
                image_id = None
                if self._db_session_factory and session_id in self._transmit_image_paths:
                    filepath = self._transmit_image_paths[session_id]
                    db_image_id = await self._create_transmit_image_record(session_id, filepath)
                    if db_image_id is not None:
                        image_id = str(db_image_id_to_uuid(db_image_id))

                await session_manager.update_transmit_state(
                    session_id,
                    TransmitState.COMPLETED,
                    {
                        "image_id": image_id,
                    },
                )

                session_data = await session_manager.get_transmit_session(session_id)
                mode_str = (
                    session_data.metadata.get("mode") if session_data else None
                )
                await websocket_manager.broadcast(
                    session_id,
                    TransmitCompleteEvent(
                        tx_id=session_id,
                        mode=self._mode_enum(mode_str),
                        duration_seconds=self._session_duration(session_id),
                    ).model_dump(mode="json"),
                )
            else:
                logger.warning("Transmit failed for session %s", session_id)
                await session_manager.update_transmit_state(
                    session_id,
                    TransmitState.FAILED,
                )

        except asyncio.CancelledError:
            logger.info("Transmit cancelled for session %s", session_id)
            await session_manager.update_transmit_state(
                session_id,
                TransmitState.CANCELLED,
            )

        except Exception as e:
            logger.error(
                "Transmit error for session %s: %s", session_id, e, exc_info=True
            )
            await session_manager.update_transmit_state(
                session_id,
                TransmitState.FAILED,
                {"error": str(e)},
            )

            await websocket_manager.broadcast(
                session_id,
                ErrorEvent(
                    error_code="TRANSMIT_ERROR",
                    message=str(e),
                ).model_dump(mode="json"),
            )

        finally:
            # Cleanup
            self._tx_managers.pop(session_id, None)
            self._transmit_tasks.pop(session_id, None)
            self._transmit_image_paths.pop(session_id, None)
            self._session_started.pop(session_id, None)
            logger.info("Transmit resources cleaned up for session %s", session_id)


# Global singleton instance (session factory will be set during app startup)
dsp_manager = DSPManager()
