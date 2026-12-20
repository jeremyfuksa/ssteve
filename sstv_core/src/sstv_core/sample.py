"""The bundled first-run transmission used by the real receive pipeline."""

from pathlib import Path


def bundled_sample_path() -> Path:
    """Find the packaged sample, with the source-tree location for development."""
    packaged = Path(__file__).resolve().parent / "samples" / "first-decode.wav"
    if packaged.exists():
        return packaged
    source_tree = (
        Path(__file__).resolve().parents[2]
        / "tests"
        / "reference"
        / "audio"
        / "offair"
        / "cap1_010666s_martin_m2.wav"
    )
    if source_tree.exists():
        return source_tree
    raise FileNotFoundError("This build is missing its first-run sample recording.")
