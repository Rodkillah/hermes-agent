"""The bot's browser on its Bot Desktop: one executable, one persistent user-data-dir per profile.

The agent drives Chromium through agent-browser; a human who takes over clicks the dock's Browser
icon. Both must be THE SAME browser — same binary, same ``--user-data-dir`` — or the human logs in
to a jar the bot never sees. Chromium's singleton makes a second launch on the same user-data-dir
open a window in the running instance, which is exactly the hand-over we want — in ONE direction. When the
human's dock instance is already up, agent-browser's own launch is forwarded to it and dies without a
DevTools endpoint, so the dock exposes a debugging port and the agent ATTACHES to it (see
:func:`running_instance_cdp_port`) instead of launching.
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
from pathlib import Path
from typing import Optional, Tuple

from tools.bot_desktop import runtime

DISK_CACHE_BYTES = 256 * 1024 * 1024

_SYSTEM_BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")


def profile_dir() -> Path:
    """User-data-dir the bot's browser uses on this profile's screen. ``AGENT_BROWSER_PROFILE`` pins your own:
    ``~`` expands, and a relative path is anchored at this profile's HERMES_HOME (where the rest of the screen's
    state lives), so ``pin`` means ``<HERMES_HOME>/pin`` and two profiles never share one jar by accident."""
    override = os.path.expanduser(os.environ.get("AGENT_BROWSER_PROFILE", "").strip())
    if override:
        return Path(override) if os.path.isabs(override) else runtime.get_hermes_home() / override
    return runtime.state_dir() / "browser-profile"


def executable() -> Optional[str]:
    """The Chromium agent-browser launches: an explicit ``AGENT_BROWSER_EXECUTABLE_PATH``, else the newest
    Playwright Chromium it bundles, else a system Chrome/Chromium. ``None`` when there is none.

    Non-root under ``kernel.apparmor_restrict_unprivileged_userns=1`` (Ubuntu 23.10+) flips the order:
    Playwright's bundle has no setuid ``chrome_sandbox`` and dies 'FATAL: No usable sandbox!' there, while
    a distro chromium ships the helper. The bundle stays the answer when it is the only browser — a dock
    icon that fails loudly beats a non-root ``--no-sandbox``.
    """
    explicit = os.environ.get("AGENT_BROWSER_EXECUTABLE_PATH", "").strip()
    if explicit and os.access(explicit, os.X_OK) and not _is_headless_shell(explicit):
        return explicit
    finders = [_managed_executable, _system_executable]
    if not _is_root() and _userns_restricted():
        finders.reverse()
    return next((exe for find in finders if (exe := find())), None)


def _managed_executable() -> Optional[str]:
    from hermes_cli.browser_runtime import chromium_executable

    exe = chromium_executable(allow_override=False)
    return exe if exe and os.access(exe, os.X_OK) and not _is_headless_shell(exe) else None


def _is_headless_shell(exe: str) -> bool:
    """Playwright's ``chrome-headless-shell`` can drive pages but cannot open a window. The image's boot
    hook exports it as ``AGENT_BROWSER_EXECUTABLE_PATH`` (it is the only build the unsuffixed tags carry,
    and the lighter one everywhere), so trusting that override blindly would pin a windowless binary to
    the dock's Browser icon."""
    return "headless" in os.path.basename(exe).lower() or "headless_shell" in exe


def _system_executable() -> Optional[str]:
    return next((shutil.which(name) for name in _SYSTEM_BROWSERS if shutil.which(name)), None)


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _userns_restricted() -> bool:
    from tools.browser_tool_session import apparmor_restricts_unprivileged_userns
    return apparmor_restricts_unprivileged_userns()


def dock_launch() -> Optional[tuple[str, str]]:
    """``(executable, user_data_dir)`` for the dock's Browser icon, or ``None`` when no Chromium exists."""
    exe = executable()
    return (exe, str(profile_dir())) if exe else None


def dock_argv(exe: str, user_data_dir: str, *, sandbox_bypass: Optional[bool] = None) -> list[str]:
    """Command the dock's Browser icon runs. ``--remote-debugging-port=0`` makes a human-started
    instance attachable (Chromium writes the chosen port to ``<user-data-dir>/DevToolsActivePort``);
    first-run / default-browser dialogs would sit between the human and the bot's tabs."""
    # --test-type hides the "Chrome for Testing is only for automated testing" and unsupported-flag
    # (--no-sandbox as root) infobars, which otherwise sit at the top of the human's takeover view.
    # The same sandbox policy agent-browser starts this binary with (root, Docker, AppArmor userns): the
    # human's Browser is the bot's browser, in the same container; a stricter rule here just made the dock
    # icon die with 'No usable sandbox!' in the official image while the agent's own Chromium ran fine.
    from tools.browser_tool_session import CHROMIUM_SANDBOX_BYPASS_ARGS, _needs_chromium_sandbox_bypass
    # The profile is persistent by design (logins survive handoffs); its HTTP cache is not worth a
    # gateway's disk: uncapped it grows for months toward a hosted instance's 6 GB.
    return [exe, f"--user-data-dir={user_data_dir}", "--remote-debugging-port=0", "--no-first-run",
            "--no-default-browser-check", "--test-type", f"--disk-cache-size={DISK_CACHE_BYTES}",
            *(CHROMIUM_SANDBOX_BYPASS_ARGS if (_needs_chromium_sandbox_bypass() if sandbox_bypass is None
                                              else sandbox_bypass) else ())]


def dock_exec_line(exe: str, user_data_dir: str, *, sandbox_bypass: Optional[bool] = None) -> str:
    """The ``Exec=`` line of the dock's ``.desktop`` entry. Every argument is double-quoted per the
    Desktop Entry spec (a browser under ``/opt/Google Chrome/`` or a profile under a spaced HERMES_HOME
    otherwise splits into garbage): inside the quotes ``" ` $ \\`` are backslash-escaped, and because the
    value is itself a string field, each of those backslashes is escaped once more."""
    def quote(arg: str) -> str:
        quoted = "".join("\\" + ch if ch in '"`$\\' else ch for ch in arg)
        return '"' + quoted.replace("\\", "\\\\") + '"'
    return "Exec=" + " ".join(quote(arg) for arg in dock_argv(exe, user_data_dir, sandbox_bypass=sandbox_bypass))


def running_instance_cdp_port(user_data_dir: str, *, exclude_session: Optional[str] = None) -> Optional[int]:
    """DevTools port of a Chromium currently running on ``user_data_dir``, or ``None``.

    Both files outlive a crashed or closed Chromium: ``SingletonLock`` is a symlink to ``host-pid`` and
    ``DevToolsActivePort`` keeps the last port, so the pid must be alive AND the port must accept a
    connection before it is trusted. An instance agent-browser launched for ``exclude_session`` itself is
    reported as ``None``: its daemon already owns that browser, and handing it ``--cdp`` would make it
    close the browser as a config change and then attach to the port that just died with it.
    """
    try:
        target = os.readlink(os.path.join(user_data_dir, "SingletonLock"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError("Cannot verify shared browser ownership; preserving instance") from exc
    host, _, pid_text = target.rpartition("-")
    if host != socket.gethostname() or not pid_text.isdigit():
        raise RuntimeError("Unverified shared browser lock; refusing launch or attach")
    if not _pid_alive(int(pid_text)):
        return None
    provenance = _shared_browser_owner(int(pid_text), user_data_dir)
    if provenance is None:
        raise RuntimeError("Unverified shared browser owner; refusing launch or attach")
    owner, started = provenance
    if exclude_session and owner == exclude_session:
        # The daemon retains its own CDP transport even when Chrome's
        # portfile disappeared. Never switch it to attach mode mid-session.
        return None
    try:
        portfile = os.path.join(user_data_dir, "DevToolsActivePort")
        fd = os.open(portfile, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8-sig") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise RuntimeError("Untrusted shared browser portfile; preserving instance")
            port_line = fh.readline().strip()
    except OSError as exc:
        raise RuntimeError("Live shared browser has no DevTools port; preserving instance") from exc
    if not port_line.isdigit() or not 0 < int(port_line) < 65536:
        raise RuntimeError("Invalid shared browser DevTools port; preserving instance")
    port = int(port_line)
    if not _owns_cdp_listener(int(pid_text), port, started):
        raise RuntimeError("Shared browser does not own the DevTools listener; preserving instance")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            pass
    except OSError as exc:
        raise RuntimeError("Shared browser DevTools port is unavailable; preserving instance") from exc
    return port


def _owns_cdp_listener(pid: int, port: int, expected_start: float) -> bool:
    """A stale/substituted portfile must not attach us to another process."""
    import psutil
    try:
        proc = psutil.Process(pid)
        if proc.create_time() != expected_start:
            return False
        owns = any(c.status == "LISTEN" and c.laddr == ("127.0.0.1", port)
                   for c in proc.net_connections(kind="tcp"))
        return owns and proc.is_running() and proc.create_time() == expected_start
    except (psutil.Error, OSError, ValueError):
        return False


def _shared_browser_owner(chromium_pid: int, user_data_dir: str) -> Optional[tuple[str, float]]:
    """(Native session or dock, start time) on this exact profile; None means unknown."""
    import psutil
    from tools.browser_daemon_identity import bound_session
    try:
        child = psutil.Process(chromium_pid)
        started = child.create_time()
        exe = executable()
        if (not hasattr(os, "getuid") or not exe or child.uids().real != os.getuid()
                or child.exe() != os.path.realpath(exe)):
            return None
        argv = child.cmdline()
        # Check the complete profile argument, never a path substring (another
        # served profile's browser must not be adopted).
        profiles = [a.split("=", 1)[1] for a in argv if a.startswith("--user-data-dir=")]
        if profiles != [user_data_dir] or "--remote-debugging-port=0" not in argv:
            return None
        parent = child.parent()
        if parent is None or parent.create_time() > started:
            return None
        binding = bound_session(parent)
        if not child.is_running() or child.create_time() != started:
            return None
        if binding:
            return binding[0], started
        # A failed daemon proof is NOT proof of a human. The dock has its own
        # exact argv contract, unlike agent-browser's automation launch flags.
        for bypass in (False, True):
            if argv == dock_argv(exe, user_data_dir, sandbox_bypass=bypass):
                return "dock", started
        return None
    except (psutil.Error, OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    import psutil
    return psutil.pid_exists(pid)


def env_for_agent(env: dict) -> dict:
    """Pin agent-browser to the screen's browser identity unless the user pinned their own.

    A headless-shell pin is replaced, not kept: the image's boot hook exports one for ordinary browsing,
    and leaving it would put the agent and the dock on different binaries over one ``--user-data-dir``,
    where Chromium's singleton swallows the dock's launch into the windowless process. Only runs while a
    screen is up (:func:`runtime.desktop_env`), so the heavier build is pinned just when it is the point.
    """
    env.setdefault("AGENT_BROWSER_PROFILE", str(profile_dir()))
    exe = executable()
    if exe:
        pinned = env.get("AGENT_BROWSER_EXECUTABLE_PATH", "").strip()
        if not pinned or _is_headless_shell(pinned):
            env["AGENT_BROWSER_EXECUTABLE_PATH"] = exe
    return env
