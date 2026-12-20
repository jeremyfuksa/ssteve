# Off-air development set

Twenty clips from unattended 20 m runs on 14.230 MHz (SpyServer, `--gain 8`):

- one from the first v0.1.0 day capture on 2026-09-15
- nineteen from five 6-hour runs, 2026-11-15 to 2026-11-19

Every other clip from those runs was deleted. Renders are in
`../../images/offair_dev/`, under the same names. That folder also holds two
live decodes from 2026-09-13 (`*_live_noaudio.png`) whose audio was never
recorded: KG5JJ/VA2PGB is clean, and KG5JJ/VA2BBW is noisy below the header.

**No test gates these files.** They are development material, and most of them
fail today. The gated corpus is `../offair/`, so don't move these into it until
they decode.

## Why they were kept

Every clip was scored straight from the audio: the longest unbroken stretch of
1100–2300 Hz energy at least 6 dB over the adjacent noise, set against the
mode's nominal image time. That measurement and the decoder's verdict disagree
on most of these clips, which is why they are worth keeping.

| category | count | what it shows |
|---|---|---|
| `decoder_miss` | 8 | A full transmission at 13–20 dB. The decoder said `incomplete_signal`. |
| `decoded_truncated` | 6 | Marked `decoded`, but the render stops partway down, even though the audio is complete. |
| `partial` | 2 | The signal itself stops early. One is the best Scottie S1 of the week (no S1 decoded all week); the other is the 2026-09-15 M1, about 44 s of 114. |
| `unsupported_mode` | 2 | PD120 and Robot72 VIS headers only, 8 s each. |
| `weak` | 1 | Fades out after about 23 s at about 9 dB. |
| `overrun` | 1 | M2 with about 95 s of signal against 58 s nominal: back-to-back or QRM. |

`decoded_truncated` and `partial` look the same as images. Only the audio tells
them apart: in the first the signal is complete, in the second it isn't.

On 2026-11-27, re-decoding `20261119_55d150fc` found 15 of 256 line syncs, and
`20261118_a3e25e02` found 81 of 256.

## Format

These match `../offair/`: mono 16-bit at 11,025 Hz, cut from 2 s before VIS to
6 s past the end of the signal. They were resampled down from 48 kHz.
`manifest.json` records the original status, VIS confidence, the measured
signal length and in-band SNR, plus the source capture and candidate IDs and
the SHA-256 of the 48 kHz original. The originals no longer exist.

These are other operators' transmissions, received over the air. The capture
tooling labelled them `license_status: private`.
