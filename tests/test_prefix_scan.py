# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Tests for reading an EK80 channel configuration from a file's leading bytes.

The prefix scan exists so a remote survey can be scanned without transferring
every raw file whole. These cover the two things that has to get right: the
configuration a prefix yields must equal the one the whole file yields, and a
prefix too short to reach every channel's Parameter datagram must be rejected
rather than reported.
"""

import struct
from pathlib import Path

import pytest

from aa_si_calibration.calibration import (
    _channels_are_complete,
    _read_config_from_prefix,
    read_raw_file_config,
)
from aa_si_calibration.raw_reader_api import _iter_datagrams, process_raw_file, scan_ek80_file

REPO = Path(__file__).resolve().parent.parent
EK80_DIRS = [
    REPO / "notebooks" / "example_data" / "HB2407_raw_cal",
    REPO / "notebooks" / "example_data" / "ek80_CW_raw_file_input_folder",
    REPO / "notebooks" / "example_data" / "ek80_FM_raw_file_input_folder",
]

PREFIX_BYTES = 8 * 2**20


def _ek80_files():
    return [p for d in EK80_DIRS if d.exists() for p in sorted(d.glob("*.raw"))]


def _truncate(raw_path, tmp_path, n_bytes):
    prefix = tmp_path / raw_path.name
    with open(raw_path, "rb") as src:
        prefix.write_bytes(src.read(n_bytes))
    return prefix


@pytest.mark.skipif(not _ek80_files(), reason="EK80 example data not available")
@pytest.mark.parametrize("raw_path", _ek80_files(), ids=lambda p: p.name)
def test_prefix_channels_match_whole_file(raw_path, tmp_path):
    """An 8 MiB prefix yields the same channel configuration as the whole file."""
    whole = process_raw_file(raw_path, verbose=False)
    prefix = process_raw_file(_truncate(raw_path, tmp_path, PREFIX_BYTES), verbose=False)

    assert _channels_are_complete(prefix)
    assert prefix["channels"] == whole["channels"]
    assert prefix["metadata_start_time"] == whole["metadata_start_time"]
    assert prefix["first_ping_time"] == whole["first_ping_time"]


@pytest.mark.skipif(not _ek80_files(), reason="EK80 example data not available")
@pytest.mark.parametrize("raw_path", _ek80_files(), ids=lambda p: p.name)
def test_default_prefix_size_covers_these_files(raw_path, tmp_path):
    """The bytes needed to settle the configuration fit inside the default.

    FM files need the most, because their Parameter datagrams sit behind
    correspondingly larger RAW3 payloads. This is what PREFIX_BYTES is sized
    against, so a file that needed more would be worth knowing about.
    """
    size = raw_path.stat().st_size
    ladder = []
    for step in (64, 128, 256, 512, 1024, 2048, 4096, 8192):
        probe = min(step * 2**10, size)
        if probe <= PREFIX_BYTES and probe not in ladder:
            ladder.append(probe)

    needed = None
    for probe in ladder:
        config = process_raw_file(_truncate(raw_path, tmp_path, probe), verbose=False)
        if config is not None and _channels_are_complete(config):
            needed = probe
            break

    assert needed is not None, f"configuration not settled within {PREFIX_BYTES} bytes"
    assert needed <= PREFIX_BYTES


def test_configuration_only_prefix_is_rejected(tmp_path):
    """A prefix reaching the Configuration but no Parameter datagram is refused.

    80 KiB clears the Configuration datagram on these files and stops well
    before the first Parameter block, which is exactly the case that would
    otherwise report an FM channel as CW with no transmit power.
    """
    files = _ek80_files()
    if not files:
        pytest.skip("EK80 example data not available")

    config = process_raw_file(_truncate(files[0], tmp_path, 80 * 2**10), verbose=False)
    assert config is None or not _channels_are_complete(config)


def test_channels_are_complete_rejects_partial_channels():
    """The guard fails a channel missing either Parameter-derived value."""
    assert _channels_are_complete(
        {"channels": [{"transmit_duration_nominal": 0.001, "transmit_power": 2000.0}]}
    )
    assert not _channels_are_complete({"channels": []})
    assert not _channels_are_complete({"channels": [{"transmit_power": 2000.0}]})
    assert not _channels_are_complete(
        {"channels": [{"transmit_duration_nominal": 0.001, "transmit_power": None}]}
    )


@pytest.mark.skipif(not _ek80_files(), reason="EK80 example data not available")
def test_remote_prefix_scan_matches_whole_file_scan(tmp_path):
    """Over a remote URL, the prefix path reproduces the whole-file channels.

    Uses fsspec's in-memory filesystem so the remote branch runs without cloud
    credentials. read_raw_file_config sees a non-local URL and takes the same
    code path it takes for gs://.
    """
    fsspec = pytest.importorskip("fsspec")

    raw_path = _ek80_files()[0]
    url = f"memory://survey/{raw_path.name}"
    fs = fsspec.filesystem("memory")
    fs.mkdirs("/survey", exist_ok=True)
    with open(raw_path, "rb") as src, fs.open(f"/survey/{raw_path.name}", "wb") as dst:
        dst.write(src.read())

    try:
        from_prefix = _read_config_from_prefix(url, PREFIX_BYTES, None, verbose=False)
        assert from_prefix is not None

        whole = process_raw_file(raw_path, verbose=False)
        assert from_prefix["channels"] == whole["channels"]
        assert from_prefix["last_ping_time"] == whole["last_ping_time"]
        assert from_prefix["raw3_count"] is None
        assert from_prefix["gps_data"] is None

        via_op = read_raw_file_config(url, verbose=False, max_scan_bytes=PREFIX_BYTES)
        assert via_op["channels"] == from_prefix["channels"]
    finally:
        fs.rm("/survey", recursive=True)


@pytest.mark.skipif(not _ek80_files(), reason="EK80 example data not available")
def test_short_prefix_falls_back_to_whole_file(tmp_path):
    """A prefix too short to settle the configuration still returns it in full.

    The fallback is what keeps max_scan_bytes safe to set: an unusual file
    costs a whole-file read rather than a wrong answer.
    """
    fsspec = pytest.importorskip("fsspec")

    raw_path = _ek80_files()[0]
    url = f"memory://short/{raw_path.name}"
    fs = fsspec.filesystem("memory")
    fs.mkdirs("/short", exist_ok=True)
    with open(raw_path, "rb") as src, fs.open(f"/short/{raw_path.name}", "wb") as dst:
        dst.write(src.read())

    try:
        assert _read_config_from_prefix(url, 80 * 2**10, None, verbose=False) is None

        config = read_raw_file_config(url, verbose=False, max_scan_bytes=80 * 2**10)
        whole = process_raw_file(raw_path, verbose=False)
        assert config["channels"] == whole["channels"]
        assert config["raw3_count"] == whole["raw3_count"]
    finally:
        fs.rm("/short", recursive=True)


def test_prefix_ladder_doubles_up_to_the_cap():
    """The ladder doubles from the start and ends exactly on the cap."""
    from aa_si_calibration.calibration import _prefix_ladder

    assert list(_prefix_ladder(64, start=8)) == [8, 16, 32, 64]
    # A cap that is not a power-of-two multiple still ends on the cap.
    assert list(_prefix_ladder(50, start=8)) == [8, 16, 32, 50]
    # A cap below the start collapses to a single rung.
    assert list(_prefix_ladder(4, start=8)) == [4]
    assert list(_prefix_ladder(8, start=8)) == [8]


@pytest.mark.skipif(not _ek80_files(), reason="EK80 example data not available")
def test_escalates_past_a_first_rung_that_is_too_small(monkeypatch):
    """A file needing more than the first rung climbs instead of falling back.

    The first rung is forced down to 64 KiB, which reaches the Configuration
    datagram but not the Parameter datagrams, so settling the config requires
    the ladder to climb.
    """
    fsspec = pytest.importorskip("fsspec")
    from aa_si_calibration import calibration

    raw_path = _ek80_files()[0]
    url = f"memory://climb/{raw_path.name}"
    fs = fsspec.filesystem("memory")
    fs.mkdirs("/climb", exist_ok=True)
    with open(raw_path, "rb") as src, fs.open(f"/climb/{raw_path.name}", "wb") as dst:
        dst.write(src.read())

    monkeypatch.setattr(calibration, "_PREFIX_LADDER_START", 64 * 2**10)
    try:
        config = calibration._read_config_from_prefix(
            url, PREFIX_BYTES, None, verbose=False
        )
        assert config is not None, "should have climbed rather than given up"
        whole = process_raw_file(raw_path, verbose=False)
        assert config["channels"] == whole["channels"]
    finally:
        fs.rm("/climb", recursive=True)


@pytest.mark.skipif(not _ek80_files(), reason="EK80 example data not available")
def test_climbing_transfers_each_byte_once(monkeypatch):
    """Rungs fetch only the bytes beyond what is already held.

    Re-reading from zero at every rung would make a four-rung climb cost about
    twice the final prefix, which is the whole reason the local copy grows in
    place rather than being replaced.
    """
    fsspec = pytest.importorskip("fsspec")
    from aa_si_calibration import _storage, calibration, raw_file_times

    raw_path = _ek80_files()[0]
    url = f"memory://once/{raw_path.name}"
    fs = fsspec.filesystem("memory")
    fs.mkdirs("/once", exist_ok=True)
    with open(raw_path, "rb") as src, fs.open(f"/once/{raw_path.name}", "wb") as dst:
        dst.write(src.read())

    ranges = []
    real_get_fs = _storage.get_fs

    def spy_get_fs(u, so=None):
        filesystem = real_get_fs(u, so)
        real_cat = filesystem.cat_file

        def cat_file(path, start=None, end=None, **kw):
            ranges.append((start, end))
            return real_cat(path, start=start, end=end, **kw)

        monkeypatch.setattr(filesystem, "cat_file", cat_file, raising=False)
        return filesystem

    monkeypatch.setattr(_storage, "get_fs", spy_get_fs)
    monkeypatch.setattr(calibration, "_PREFIX_LADDER_START", 64 * 2**10)
    # The last ping time comes from a separate read at the end of the file.
    monkeypatch.setattr(raw_file_times, "last_ping_time", lambda *a, **k: None)
    try:
        config = calibration._read_config_from_prefix(
            url, PREFIX_BYTES, None, verbose=False
        )
        assert config is not None
    finally:
        fs.rm("/once", recursive=True)

    assert len(ranges) > 1, "expected the ladder to climb more than one rung"
    # Contiguous and non-overlapping: each rung starts where the last ended.
    for (_, prev_end), (start, _) in zip(ranges, ranges[1:]):
        assert start == prev_end
    fetched = sum(end - start for start, end in ranges)
    assert fetched == ranges[-1][1], "total fetched should equal the final prefix"


def _datagram(kind, body):
    """One Simrad datagram: size, type, NT time, body, trailing size."""
    size = 12 + len(body)
    return struct.pack("=I4sQ", size, kind, 0) + body + struct.pack("=I", size)


XML_PARAMETER = (
    b'<?xml version="1.0" encoding="utf-8"?><Parameter><Channel ChannelID="WBT 1"'
    b' PulseDuration="0.001024" TransmitPower="1000" /></Parameter>'
)


@pytest.mark.parametrize("kept", [0, 4, 40])
def test_a_datagram_cut_by_the_prefix_is_not_read(tmp_path, kept):
    """A prefix ending inside an XML0 datagram drops it instead of parsing it.

    HB2407 D20240905-T051837 has an XML0 datagram starting 20 bytes before the
    8 MiB rung, so the first prefix held 4 bytes of its body, and the parser's
    recovery returned no element at all.
    """
    whole = _datagram(b"XML0", XML_PARAMETER)
    cut = _datagram(b"XML0", XML_PARAMETER)[: 16 + kept]
    raw = tmp_path / "prefix.raw"
    raw.write_bytes(whole + cut)

    datagrams = list(_iter_datagrams(raw, read_types=(b"XML0",)))
    scan = scan_ek80_file(raw)

    assert [body for _, _, body in datagrams] == [XML_PARAMETER]
    assert len(scan["xml_dicts"]) == 1
    assert scan["xml_dicts"][0]["tag"] == "Parameter"


def test_an_unreadable_xml_datagram_is_skipped(tmp_path):
    """A whole XML0 datagram with no element in it is skipped.

    The recovering parser returns None for it rather than raising.
    """
    raw = tmp_path / "garbled.raw"
    empty = b'<?xml version="1.0" encoding="utf-8"?>'
    raw.write_bytes(_datagram(b"XML0", empty) + _datagram(b"XML0", XML_PARAMETER))

    scan = scan_ek80_file(raw)

    assert [d["tag"] for d in scan["xml_dicts"]] == ["Parameter"]
