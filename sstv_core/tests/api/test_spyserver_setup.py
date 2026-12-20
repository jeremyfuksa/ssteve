"""First-run receiver setup proves the whole path before saving it."""

from types import SimpleNamespace

import numpy as np
from fastapi.testclient import TestClient

from sstv_core.api.main import app
from sstv_core.api.routes import config as config_route
from sstv_core.sdr.spyserver.client import (
    ConnectionRejectedError,
    NameResolutionError,
    ProtocolMismatchError,
    StreamStalledError,
    TuningUnsupportedError,
)


class WorkingClient:
    sample_rate = 96_000
    stream_error = None
    device_info = SimpleNamespace(
        device_type=1,
        device_serial=42,
        maximum_gain_index=8,
    )
    client_sync = SimpleNamespace(
        can_control=1,
        minimum_iq_center_frequency=1_000,
        maximum_iq_center_frequency=31_000_000,
    )

    def __init__(self, *args, **kwargs):
        self.tuned = None
        self.gain = None

    def connect(self):
        pass

    def tune(self, frequency):
        self.tuned = frequency

    def start_streaming(self, callback, gain=0):
        self.gain = gain
        callback(np.zeros(64, dtype=np.complex64))

    def close(self):
        pass


def test_setup_proves_handshake_tuning_and_samples(monkeypatch) -> None:
    monkeypatch.setattr(config_route, "SpyServerClient", WorkingClient)

    response = TestClient(app).post(
        "/api/v1/config/test-spyserver",
        json={"host": "airspy.local", "port": 5555, "frequency_hz": 14_230_000},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["receiver_identity"] == "type 1, serial 42"
    assert body["samples_received"] == 64
    assert body["can_control"] is True


def test_setup_failures_keep_distinct_codes(monkeypatch) -> None:
    cases = [
        (NameResolutionError("dns", "fix dns"), "SPYSERVER_DNS_FAILED"),
        (ConnectionRejectedError("refused", "start it"), "SPYSERVER_CONNECTION_REFUSED"),
        (ProtocolMismatchError("wrong protocol", "upgrade"), "SPYSERVER_PROTOCOL_MISMATCH"),
        (TuningUnsupportedError("locked", "unlock"), "SPYSERVER_TUNING_UNSUPPORTED"),
        (StreamStalledError(), "SPYSERVER_NO_SAMPLES"),
    ]

    for failure, code in cases:
        class FailedClient(WorkingClient):
            def connect(self):
                raise failure

        monkeypatch.setattr(config_route, "SpyServerClient", FailedClient)
        response = TestClient(app).post(
            "/api/v1/config/test-spyserver",
            json={"host": "bad.test", "port": 5555},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["error"] == code
