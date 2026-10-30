"""agent-browser and everything it forks must not inherit a group-writable umask.

``browser_daemon_identity`` refuses a daemon whose session socket or pid file is group- or world-writable
(``st_mode & 0o022``) and ``running_instance_cdp_port`` refuses a group-writable ``DevToolsActivePort``.
Under a user-private-group host umask (0o002, the Debian / Raspberry Pi OS default) the daemon's socket is
0o775 and its pid file / Chromium's portfile are 0o664, so a browser Hermes had just launched was refused on
the very next command (``browser_ownership_unverified``). The spawn site pins the umask the whole
agent-browser subtree inherits.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

import pytest

from tools import browser_daemon_identity as ident
from tools import browser_tool_session as session

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX umask semantics")


@pytest.fixture
def user_private_group_umask():
    previous = os.umask(0o002)
    try:
        yield
    finally:
        os.umask(previous)


def test_agent_browser_child_runs_with_a_private_umask(tmp_path, user_private_group_umask):
    proc = session._popen_agent_browser(
        [sys.executable, "-c", "import os, sys; sys.stdout.write('%o' % os.umask(0))"],
        dict(os.environ), str(tmp_path), "umask")
    proc.wait(timeout=30)
    assert (tmp_path / "_stdout_umask").read_text(encoding="utf-8") == "22"


def test_socket_a_spawned_daemon_binds_passes_the_identity_privacy_check(user_private_group_umask):
    # A short path: AF_UNIX caps sun_path at 107 bytes and pytest's tmp_path is already close to it.
    base = tempfile.mkdtemp(prefix="ab-")
    try:
        session_dir = os.path.join(base, "agent-browser-s1")
        os.mkdir(session_dir, 0o700)
        endpoint = os.path.join(session_dir, "s1.sock")
        proc = session._popen_agent_browser(
            [sys.executable, "-c",
             "import socket, sys, time; s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(1); time.sleep(30)",
             endpoint],
            dict(os.environ), base, "daemon")
        try:
            deadline = time.monotonic() + 15
            while not os.path.exists(endpoint) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert os.path.exists(endpoint), "the stand-in daemon never bound its socket"
            from pathlib import Path
            assert ident._private_socket(Path(endpoint)) is not None, \
                "socket mode %o is group-writable" % (os.lstat(endpoint).st_mode & 0o777)
        finally:
            proc.kill()
            proc.wait(timeout=10)
    finally:
        shutil.rmtree(base, ignore_errors=True)
