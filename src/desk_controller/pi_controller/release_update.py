"""Pi web update requests and durable restart handoff.

The web service chooses a fixed GitHub Release and records intent. It never
installs code itself: systemd runs the stable pre-start installer after the
controller exits, and starts either the verified new version or the old one.
"""

import hmac
import json
import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from packaging.version import Version

try:
    import fcntl  # POSIX-only; the desktop agent and Windows CI import the web module too.
except ImportError:
    fcntl = None

from desk_controller import __version__, source_version
from desk_controller.pi_controller import release_source

logger = logging.getLogger(__name__)

_ACTIVE_STATES = {"requested", "staging", "switching", "awaiting_health"}


class UpdateConflict(Exception):
    """An update is already active or the installed source is not safe to replace."""


class PiReleaseUpdate:
    """Server-owned release selection, request/status storage and health ack."""

    def __init__(self, project_root: Path, restart: Callable[[], None]):
        self.root = Path(project_root).resolve()
        self.restart = restart
        self.state_dir = self.root / "config" / ".update"
        self.status_path = self.state_dir / "status.json"
        self.lock_path = self.state_dir / "install.lock"
        self._etag: str | None = None
        self._logged_failed_commit: str | None = None

    @contextmanager
    def _lock(self) -> Iterator[None]:
        if fcntl is None:
            raise OSError("Pi release installation requires POSIX file locks")
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict[str, Any]:
        if not self.status_path.exists():
            return {"state": "idle", "message": "No update has been requested."}
        data = json.loads(self.status_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise UpdateConflict(
                "Unknown update status format; manual recovery required"
            )
        return data

    def _write(self, state: dict[str, Any]) -> None:
        state = {
            **state,
            "schema": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".status-", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(state, out)
                out.write("\n")
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.status_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def authenticate(self, credential: str) -> bool:
        """Allow an SSH-provisioned secret, never a setting editable in the LAN UI."""
        if not isinstance(credential, str) or not 1 <= len(credential) <= 200:
            return False
        path = self.state_dir / "admin-token"
        try:
            if path.is_symlink() or path.stat().st_mode & 0o077:
                return False
            expected = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return False
        return hmac.compare_digest(credential, expected)

    def status(self) -> dict[str, Any]:
        """Return persistent public progress, never filesystem or auth details."""
        state = self._read()
        return {
            key: state.get(key)
            for key in ("state", "tag", "commit", "message", "updated_at")
            if key in state
        }

    def availability(self) -> dict[str, Any]:
        """Only a newer Pi-capable release can be offered in the menu."""
        installed = source_version.RUNNING_SOURCE
        if not installed.get("commit") or installed.get("dirty") is not False:
            return {
                "available": False,
                "reason": "Installed source cannot be verified; use SSH deployment.",
            }
        try:
            release = release_source.discover_latest()
        except release_source.UnsupportedRelease:
            return {
                "available": False,
                "reason": "The latest release has no Pi update package.",
            }
        except release_source.ReleaseSourceError:
            return {
                "available": False,
                "reason": "Could not verify the latest GitHub release.",
            }
        if (
            Version(str(release.version)) <= Version(__version__)
            or release.commit == installed["commit"]
        ):
            return {
                "available": False,
                "reason": "This Pi already runs the latest Pi release.",
            }
        return {
            "available": True,
            "tag": release.tag,
            "commit": release.commit,
            "release_url": release.release_url,
        }

    def request_latest(self) -> dict[str, Any]:
        """Record a server-chosen release, then ask systemd to restart."""
        installed = source_version.RUNNING_SOURCE
        if not installed.get("commit") or installed.get("dirty") is not False:
            raise UpdateConflict(
                "Installed source cannot be verified; use SSH deployment"
            )
        release = release_source.discover_latest()
        if (
            Version(str(release.version)) <= Version(__version__)
            or release.commit == installed["commit"]
        ):
            raise UpdateConflict("There is no newer Pi release to install")
        try:
            with self._lock():
                if (self.state_dir / "manual-deploy.lock").exists():
                    raise UpdateConflict(
                        "An SSH deployment is in progress; try again after it completes"
                    )
                previous = self._read()
                if previous["state"] in _ACTIVE_STATES:
                    raise UpdateConflict("An update is already in progress")
                self._write(
                    {
                        "state": "requested",
                        "tag": release.tag,
                        "commit": release.commit,
                        "release_id": release.release_id,
                        "previous_commit": installed["commit"],
                        "message": f"Preparing {release.tag}; the controller will restart.",
                    }
                )
        except BlockingIOError as exc:
            raise UpdateConflict("Another deployment is in progress") from exc
        self.restart()
        return {"status": "accepted", "tag": release.tag, "commit": release.commit}

    def check_and_schedule_auto_update(self) -> dict[str, Any]:
        """Automatically schedule a verified newer Pi release, skipping failed ones."""
        installed = source_version.RUNNING_SOURCE
        if not installed.get("commit") or installed.get("dirty") is not False:
            return {"action": "skipped", "reason": "unverified source"}
        if (self.state_dir / "manual-deploy.lock").exists():
            return {"action": "skipped", "reason": "ssh deployment active"}
        try:
            release, self._etag = release_source.discover_latest_if_newer(
                __version__,
                self._etag,
            )
        except release_source.UnsupportedRelease:
            return {"action": "skipped", "reason": "release has no Pi assets"}
        except release_source.ReleaseSourceError as exc:
            logger.debug("Auto-update release check failed: %s", exc)
            return {"action": "error", "reason": str(exc)}
        if release is None or release.commit == installed["commit"]:
            return {"action": "up_to_date"}

        try:
            with self._lock():
                if (self.state_dir / "manual-deploy.lock").exists():
                    return {"action": "skipped", "reason": "ssh deployment active"}
                previous = self._read()
                if previous["state"] in _ACTIVE_STATES:
                    return {"action": "skipped", "reason": "update already active"}
                if previous["state"] == "failed" and (
                    previous.get("commit") == release.commit
                    or previous.get("tag") == release.tag
                ):
                    if self._logged_failed_commit != release.commit:
                        logger.warning(
                            "Skipping auto-update to %s (%s): previous attempt "
                            "failed and rolled back; waiting for a newer release",
                            release.tag,
                            release.commit[:12],
                        )
                        self._logged_failed_commit = release.commit
                    return {
                        "action": "skipped_failed",
                        "tag": release.tag,
                        "commit": release.commit,
                    }
                self._write(
                    {
                        "state": "requested",
                        "tag": release.tag,
                        "commit": release.commit,
                        "release_id": release.release_id,
                        "previous_commit": installed["commit"],
                        "message": (
                            f"Auto-updating to {release.tag}; "
                            "the controller will restart."
                        ),
                    }
                )
        except (BlockingIOError, UpdateConflict, OSError, ValueError) as exc:
            logger.warning("Could not schedule auto-update: %s", exc)
            return {"action": "error", "reason": str(exc)}

        logger.info(
            "Auto-update scheduled for %s (%s); restarting controller",
            release.tag,
            release.commit[:12],
        )
        self.restart()
        return {"action": "scheduled", "tag": release.tag, "commit": release.commit}

    def _prune_old_releases(self, state: dict[str, Any]) -> None:
        """Keep the active release slot and one rollback target to bound disk use."""
        releases_dir = self.state_dir / "releases"
        if not releases_dir.is_dir():
            return
        keep = set()
        try:
            active_venv = (self.root / "venv").resolve()
            if active_venv.parent.parent == releases_dir.resolve():
                keep.add(active_venv.parent.name)
        except OSError:
            pass
        previous_venv = state.get("previous_venv")
        if isinstance(previous_venv, dict) and previous_venv.get("kind") == "symlink":
            target = previous_venv.get("target")
            if isinstance(target, str) and target:
                try:
                    prev_path = Path(target)
                    if not prev_path.is_absolute():
                        prev_path = self.root / prev_path
                    prev_resolved = prev_path.resolve()
                    if prev_resolved.parent.parent == releases_dir.resolve():
                        keep.add(prev_resolved.parent.name)
                except OSError:
                    pass
        entries = sorted(
            (p for p in releases_dir.iterdir() if p.is_dir() and not p.is_symlink()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for entry in entries:
            if entry.name in keep:
                continue
            if len(keep) < 2:
                keep.add(entry.name)
                continue
            shutil.rmtree(entry, ignore_errors=True)

    def mark_healthy(self) -> bool:
        """A new process confirms it survived startup on the requested commit."""
        try:
            with self._lock():
                state = self._read()
                if state.get("state") != "awaiting_health":
                    return False
                if (
                    source_version.RUNNING_SOURCE.get("commit") != state.get("commit")
                    or source_version.RUNNING_SOURCE.get("dirty") is not False
                ):
                    return False
                self._write(
                    {
                        **state,
                        "state": "completed",
                        "message": f"Installed {state['tag']} successfully.",
                    }
                )
                self._prune_old_releases(state)
                return True
        except BlockingIOError:
            return False
