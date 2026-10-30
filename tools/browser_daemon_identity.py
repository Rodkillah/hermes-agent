"""Bounded daemon identity checks; no process environment or host-wide discovery."""

import os
import re
import socket
import stat
import struct
from dataclasses import dataclass
from pathlib import Path


def _inode(info):
    return info.st_dev, info.st_ino


def _private_directory(directory: Path):
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or not directory.is_absolute() or directory.resolve() != directory):
        raise ValueError('unsafe daemon control directory')
    return info


def _pid_record(path: Path):
    # Never follow a planted PID-file symlink while capturing/revalidating.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'r') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('unsafe daemon pid file')
        pid = int(source.read(32))
        if pid <= 0:
            raise ValueError('invalid daemon pid')
        return pid, _inode(info)


@dataclass(frozen=True)
class DaemonIdentity:
    pid: int
    started: float
    session: str
    directory: str
    directory_inode: tuple[int, int]
    socket_inode: tuple[int, int]
    pid_inode: tuple[int, int]


def capture(socket_dir: str, session: str) -> DaemonIdentity | None:
    """Remember a live, bound generation before its graceful exit removes evidence."""
    import psutil
    try:
        directory = Path(socket_dir)
        endpoint = directory / f'{session}.sock'
        before = _private_directory(directory)
        pid, pid_inode = _pid_record(directory / f'{session}.pid')
        proc = psutil.Process(pid)
        started = proc.create_time()
        if isinstance(started, bool) or not isinstance(started, (int, float)) or started <= 0:
            return None
        socket_info = _private_socket(endpoint)
        if (socket_info is None or bound_session(proc) != (session, str(directory))
                or proc.create_time() != started or _inode(directory.lstat()) != _inode(before)
                or _inode(endpoint.lstat()) != _inode(socket_info)
                or _pid_record(directory / f'{session}.pid') != (pid, pid_inode)):
            return None
        return DaemonIdentity(pid, started, session, str(directory), _inode(before),
                              _inode(socket_info), pid_inode)
    except (psutil.Error, OSError, ValueError, AttributeError):
        return None


def _unchanged_control(proof: DaemonIdentity) -> bool:
    directory = Path(proof.directory)
    current = _private_directory(directory)
    if _inode(current) != proof.directory_inode:
        return False
    try:
        if _pid_record(directory / f'{proof.session}.pid') != (proof.pid, proof.pid_inode):
            return False
    except FileNotFoundError:
        pass  # absence is allowed here, but never establishes process death
    try:
        endpoint = (directory / f'{proof.session}.sock').lstat()
        if (not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != os.getuid()
                or endpoint.st_mode & 0o022 or _inode(endpoint) != proof.socket_inode):
            return False
    except FileNotFoundError:
        pass
    return True


def exited(proof: DaemonIdentity | None, socket_dir: str, session: str) -> bool:
    """Confirm disappearance of an observed generation, never infer death from missing files.

    PID reuse, access denial and replaced control evidence all fail closed. No
    signal is sent to the old PID or its possible successor by this check.
    """
    import psutil
    if not isinstance(proof, DaemonIdentity) or (proof.directory, proof.session) != (socket_dir, session):
        return False
    try:
        if not _unchanged_control(proof):
            return False
        try:
            # A fresh lookup is essential: is_running() on the old Process alone
            # can report False after PID reuse, which must remain a refusal here.
            proc = psutil.Process(proof.pid)
            proc.create_time()
            return False  # live, recycled or not yet reaped: not confirmed absent
        except psutil.ZombieProcess:
            return False
        except psutil.NoSuchProcess:
            return _unchanged_control(proof)
    except (psutil.Error, OSError, ValueError, AttributeError):
        return False


def _daemon_argv(proc) -> bool:
    argv = proc.cmdline()
    exe = Path(proc.exe())
    if not argv or Path(os.path.realpath(argv[0])) != exe:
        return False
    # 0.26 uses a native Rust daemon (upstream daemon.rs). Match
    # PM's executable names, never an argument mentioning the package.
    return bool(re.fullmatch(r"agent-browser(?:-(?:linux|darwin|win32)-(?:arm64|x64))?(?:\.exe)?", exe.name))


def _private_socket(path: Path):
    directory = path.parent.lstat()
    endpoint = path.lstat()
    uid = os.getuid()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != uid or directory.st_mode & 0o077
            or not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != uid or endpoint.st_mode & 0o022
            or path.parent.resolve() != path.parent):
        return None
    return endpoint


def _socket_peer_matches(path: Path, proc) -> bool:
    """A pathname in net_connections is stale after unlink/rebind; verify its peer too."""
    if not hasattr(socket, "SO_PEERCRED"):
        return False
    before = _private_socket(path)
    if before is None:
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(0.5)
        peer.connect(str(path))
        pid, uid, _gid = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    after = _private_socket(path)
    return (pid == proc.pid and uid == os.getuid() and after is not None
            and (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino))


def bound_session(proc) -> tuple[str, str] | None:
    """Prove one same-user daemon's private session socket; unknown fails closed.

    Only the supplied PID is queried. Peer credentials currently qualify Linux;
    unsupported/inaccessible socket APIs never become an ownership assertion.
    """
    import psutil

    try:
        started = proc.create_time()
        if not hasattr(os, "getuid") or proc.uids().real != os.getuid() or not _daemon_argv(proc):
            return None
        sessions = set()
        for conn in proc.net_connections(kind="unix"):
            if not conn.laddr:
                continue
            path = Path(conn.laddr)
            session = path.parent.name.removeprefix("agent-browser-")
            # Hermes supplies the private directory; upstream daemon.rs uses
            # exactly <session>.sock inside AGENT_BROWSER_SOCKET_DIR.
            if (not path.is_absolute() or not path.parent.name.startswith("agent-browser-")
                    or not session or path.name != f"{session}.sock"):
                continue
            if _socket_peer_matches(path, proc):
                sessions.add((session, str(path.parent)))
        if not proc.is_running() or proc.create_time() != started:
            return None
        return next(iter(sessions)) if len(sessions) == 1 else None
    except (psutil.Error, OSError, ValueError):
        return None
