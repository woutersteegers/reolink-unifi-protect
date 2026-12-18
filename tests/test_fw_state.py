"""An adopted firmware version must survive a restart.

Protect pushes an update whenever the advertised version is behind the
latest release. The proxy adopts the pushed version, but only in memory: a
nightly container restart went back to --fw-version, so Protect showed an
update and pushed it again every day.
"""

import argparse
import asyncio
import logging

import pytest

from unifi import fw_state
from unifi.cams.rtsp import RTSPCam

LOG = logging.getLogger("test")
LEGACY = "UVC.S2L.v4.23.8.67.0eba6e3.200526.1046"
URI = "https://192.0.2.1:7444/internal/update/sav837gw/uvc/firmware/5.6.29/AABBCC00C129"


def test_no_state_file_configured_keeps_the_flag():
    assert fw_state.newest("5.5.45", None, LOG) == "5.5.45"


def test_missing_state_file_keeps_the_flag(tmp_path):
    assert fw_state.newest("5.5.45", tmp_path / "fw", LOG) == "5.5.45"


def test_saved_newer_version_is_used(tmp_path):
    path = tmp_path / "fw"
    fw_state.save(path, "5.6.29", LOG)
    assert path.read_text() == "5.6.29\n"
    assert fw_state.newest("5.5.45", path, LOG) == "5.6.29"


def test_versions_compare_numerically_not_as_text(tmp_path):
    path = tmp_path / "fw"
    fw_state.save(path, "5.10.2", LOG)
    assert fw_state.newest("5.9.30", path, LOG) == "5.10.2"


@pytest.mark.parametrize("flag", ["5.6.29", "5.7.0"])
def test_flag_wins_once_it_catches_up(tmp_path, flag):
    path = tmp_path / "fw"
    fw_state.save(path, "5.6.29", LOG)
    assert fw_state.newest(flag, path, LOG) == flag


def test_legacy_long_versions_compare_on_their_numbers(tmp_path):
    path = tmp_path / "fw"
    newer = "UVC.S2L.v4.30.0.67.0eba6e3.200526.1046"
    fw_state.save(path, newer, LOG)
    assert fw_state.newest(LEGACY, path, LOG) == newer


@pytest.mark.parametrize(
    "junk", ["", "\n", "not a version", "5.6.29\x00\x07", "9" * 200]
)
def test_junk_in_the_state_file_is_ignored(tmp_path, junk):
    path = tmp_path / "fw"
    path.write_text(junk)
    assert fw_state.newest("5.5.45", path, LOG) == "5.5.45"


def test_unreadable_state_file_is_ignored(tmp_path):
    assert fw_state.newest("5.5.45", tmp_path, LOG) == "5.5.45"  # a directory


def test_save_failure_is_not_fatal(tmp_path):
    fw_state.save(tmp_path / "missing-dir" / "fw", "5.6.29", LOG)


def test_save_leaves_no_temporary_files(tmp_path):
    fw_state.save(tmp_path / "fw", "5.6.29", LOG)
    fw_state.save(tmp_path / "fw", "5.7.1", LOG)
    assert [p.name for p in tmp_path.iterdir()] == ["fw"]
    assert (tmp_path / "fw").read_text() == "5.7.1\n"


def make_cam(**args):
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = argparse.Namespace(
        fw_version="5.5.45", sysid="0xa598", host="192.0.2.1", **args
    )
    cam.logger = LOG
    return cam


def test_pushed_version_is_saved_and_survives_a_restart(tmp_path):
    path = tmp_path / "fw"
    cam = make_cam(fw_state_file=path)
    asyncio.run(cam.process_upgrade({"payload": {"uri": URI}}))
    assert cam.args.fw_version == "5.6.29"
    # The next process starts from the compose file's --fw-version again.
    assert fw_state.newest("5.5.45", path, LOG) == "5.6.29"


def test_push_without_state_file_still_adopts_in_memory(tmp_path):
    cam = make_cam()
    asyncio.run(cam.process_upgrade({"payload": {"uri": URI}}))
    assert cam.args.fw_version == "5.6.29"


def test_ignored_push_does_not_write_state(tmp_path):
    path = tmp_path / "fw"
    cam = make_cam(fw_state_file=path)
    bad = "https://192.0.2.1:7444/internal/update/sav837gw/uvc/firmware/latest"
    asyncio.run(cam.process_upgrade({"payload": {"uri": bad}}))
    assert cam.args.fw_version == "5.5.45"
    assert not path.exists()
