/** AFC is evidence from the engine, not a decorative local toggle. */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import App from "./App";
import type { SessionEvent } from "./core";

let deliver: ((event: SessionEvent) => void) | undefined;

vi.mock("./Canvas", () => ({ Canvas: () => <div data-testid="canvas" /> }));
vi.mock("./Waterfall", () => ({ Waterfall: () => <div data-testid="waterfall" /> }));
vi.mock("./core", async (load) => {
  const actual = await load<typeof import("./core")>();
  return {
    ...actual,
    locateEngine: vi.fn().mockResolvedValue("http://localhost"),
    engineProblem: vi.fn().mockResolvedValue(null),
    getConfig: vi.fn().mockResolvedValue({
      spyserver_host: "airspy.local",
      spyserver_port: 5555,
      spyserver_frequency_hz: 14_230_000,
      spyserver_gain: 8,
      spyserver_my_stations: ["airspy.local:5555"],
      auto_squelch: false,
      auto_afc: true,
      afc_range_hz: 100,
    }),
    listImages: vi.fn().mockResolvedValue({ images: [], total: 0 }),
    getPropagation: vi.fn().mockResolvedValue({
      band: "20m",
      state: "OPEN",
      condition: "open",
      time_of_day: "day",
      explanation: "Supported now.",
      solar_flux: "100",
      k_index: "1",
      a_index: "",
      sunspots: "",
      xray: "",
      updated: "now",
      source_errors: [],
    }),
    watchApp: vi.fn(() => () => undefined),
    startSpyServerDecode: vi.fn().mockResolvedValue({ session_id: "session-1" }),
    watchSession: vi.fn((_id, callback) => {
      deliver = callback;
      return () => undefined;
    }),
    decodeStatus: vi.fn().mockResolvedValue({
      session_id: "session-1",
      state: "listening",
      mode: null,
      image_id: null,
      error: null,
      progress_percent: 0,
      scanlines_received: 0,
      total_scanlines: null,
      vis_detected: false,
      frequency_offset_hz: null,
      afc_locked: false,
      afc_correction_applied_hz: null,
    }),
    adjustDecode: vi.fn().mockImplementation(async (_id, changes) => ({
      session_id: "session-1",
      applied: changes,
    })),
    testSpyServer: vi.fn().mockResolvedValue({
      success: true,
      receiver_identity: "type 1, serial 42",
      sample_rate: 96_000,
      can_control: true,
      minimum_frequency_hz: 1_000,
      maximum_frequency_hz: 31_000_000,
      maximum_gain_index: 8,
      samples_received: 64,
    }),
    patchConfig: vi.fn().mockImplementation(async (changes) => ({
      spyserver_host: "airspy.local",
      spyserver_port: 5555,
      spyserver_frequency_hz: 14_230_000,
      spyserver_gain: null,
      spyserver_my_stations: [],
      ...changes,
    })),
  };
});

describe("first run", () => {
  it("opens receiver setup and proves the connection before enabling save", async () => {
    const core = await import("./core");
    vi.mocked(core.getConfig).mockResolvedValueOnce({
      spyserver_host: "",
      spyserver_port: 5555,
      spyserver_frequency_hz: 14_230_000,
      spyserver_gain: null,
      spyserver_my_stations: [],
    });

    render(<App />);
    const host = await screen.findByLabelText("SpyServer host");
    const save = screen.getByRole("button", { name: "Save receiver" });
    expect(save).toBeDisabled();

    fireEvent.change(host, { target: { value: "airspy.local" } });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));

    expect(
      await screen.findByText(/tuned, controllable, and receiving samples/),
    ).toBeInTheDocument();
    expect(save).toBeEnabled();
    expect(core.testSpyServer).toHaveBeenCalledWith(
      expect.objectContaining({ host: "airspy.local", frequency_hz: 14_230_000 }),
    );
  });
});

describe("primary AFC controls", () => {
  beforeEach(() => {
    deliver = undefined;
  });

  it("shows the measured lock from a real scanline event", async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    await waitFor(() => expect(deliver).toBeDefined());

    act(() => {
      deliver?.({
        event_type: "scanline_update",
        scanline_number: 5,
        total_scanlines: 256,
        progress_percent: 2,
        signal_quality: 0.8,
        snr_db: 12,
        rgb_rows: null,
        first_row: null,
        frequency_offset_hz: 18.5,
        afc_locked: true,
        afc_correction_applied_hz: 18.5,
      });
    });

    expect(screen.getByText(/AFC 1218\.5 Hz · \+18\.5 applied/)).toBeInTheDocument();
  });

  it("sends a manual override to the live decode", async () => {
    const core = await import("./core");
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "Listen" }));
    await waitFor(() => expect(deliver).toBeDefined());

    fireEvent.click(screen.getByLabelText("Auto AFC"));

    await waitFor(() =>
      expect(core.adjustDecode).toHaveBeenCalledWith("session-1", { auto_afc: false }),
    );
  });
});
