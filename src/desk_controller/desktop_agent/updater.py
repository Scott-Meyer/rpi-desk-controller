"""Verified GitHub Releases update checks and rollback-safe self-updates."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

import requests
from packaging.version import InvalidVersion, Version

from desk_controller import __version__
from desk_controller.config import user_config_path

logger = logging.getLogger(__name__)

_TAG_PATTERN = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.]+)?$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_MAX_METADATA_BYTES = 256 * 1024
_MAX_CHECKSUMS_BYTES = 64 * 1024
_MAX_ASSET_BYTES = 256 * 1024 * 1024
_HEALTH_TIMEOUT_SECONDS = 45

_MACOS_APPLY_SCRIPT = r"""#!/bin/sh
set -eu
OLD_PID="$1"
APP_PATH="$2"
NEW_PATH="$3"
BAK_PATH="$4"
STATE_FILE="$5"
TAG="$6"
PREV_VERSION="$7"
HEALTH_TIMEOUT="$8"

i=0
while kill -0 "$OLD_PID" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -eq 20 ]; then
        kill -TERM "$OLD_PID" 2>/dev/null || true
    elif [ "$i" -ge 36 ]; then
        kill -KILL "$OLD_PID" 2>/dev/null || true
        break
    fi
    sleep 0.5
done

rm -rf "$BAK_PATH"
mv "$APP_PATH" "$BAK_PATH"
if ! mv "$NEW_PATH" "$APP_PATH"; then
    mv "$BAK_PATH" "$APP_PATH" || true
    exit 1
fi

/usr/bin/open -n "$APP_PATH"

elapsed=0
healthy=0
while [ "$elapsed" -lt "$HEALTH_TIMEOUT" ]; do
    if [ -f "$STATE_FILE" ] && grep -Eq '"state"[[:space:]]*:[[:space:]]*"completed"' "$STATE_FILE" 2>/dev/null && grep -Eq "\"tag\"[[:space:]]*:[[:space:]]*\"$TAG\"" "$STATE_FILE" 2>/dev/null; then
        healthy=1
        break
    fi
    sleep 1
    elapsed=$((elapsed + 1))
done

if [ "$healthy" -eq 1 ]; then
    rm -rf "$BAK_PATH"
    exit 0
fi

# Roll back if the new version crashed or failed to confirm health in time.
/usr/bin/pkill -f "$APP_PATH/Contents/MacOS/" 2>/dev/null || true
sleep 1
rm -rf "$APP_PATH"
mv "$BAK_PATH" "$APP_PATH"
printf '{"schema":1,"state":"failed","tag":"%s","previous_version":"%s","message":"Update failed health check and rolled back."}\n' "$TAG" "$PREV_VERSION" > "${STATE_FILE}.tmp"
mv "${STATE_FILE}.tmp" "$STATE_FILE"
/usr/bin/open -n "$APP_PATH"
exit 1
"""

_WINDOWS_APPLY_SCRIPT = r"""param(
    [string]$OldPids,
    [string]$ExePath,
    [string]$NewPath,
    [string]$BakPath,
    [string]$StateFile,
    [string]$Tag,
    [string]$PrevVersion,
    [int]$HealthTimeout
)

$ErrorActionPreference = "Stop"
$pids = @()
foreach ($part in $OldPids.Split(",")) {
    $parsed = 0
    if ([int]::TryParse($part.Trim(), [ref]$parsed) -and $parsed -gt 0) {
        $pids += $parsed
    }
}

for ($i = 0; $i -lt 50; $i++) {
    $alive = @()
    foreach ($p in $pids) {
        if (Get-Process -Id $p -ErrorAction SilentlyContinue) {
            $alive += $p
        }
    }
    if ($alive.Count -eq 0) { break }
    if ($i -eq 24) {
        foreach ($p in $alive) {
            Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Milliseconds 500
}

if (Test-Path -LiteralPath $BakPath) {
    Remove-Item -LiteralPath $BakPath -Force -ErrorAction SilentlyContinue
}

$swapped = $false
for ($attempt = 0; $attempt -lt 15; $attempt++) {
    try {
        Move-Item -LiteralPath $ExePath -Destination $BakPath -Force
        Move-Item -LiteralPath $NewPath -Destination $ExePath -Force
        $swapped = $true
        break
    } catch {
        Start-Sleep -Milliseconds 500
    }
}

if (-not $swapped) {
    if ((Test-Path -LiteralPath $BakPath) -and (-not (Test-Path -LiteralPath $ExePath))) {
        Move-Item -LiteralPath $BakPath -Destination $ExePath -Force -ErrorAction SilentlyContinue
    }
    exit 1
}

Start-Process -FilePath $ExePath

$healthy = $false
for ($elapsed = 0; $elapsed -lt $HealthTimeout; $elapsed++) {
    if (Test-Path -LiteralPath $StateFile) {
        try {
            $st = Get-Content -LiteralPath $StateFile -Raw | ConvertFrom-Json
            if ($st.state -eq "completed" -and $st.tag -eq $Tag) {
                $healthy = $true
                break
            }
        } catch {}
    }
    Start-Sleep -Seconds 1
}

if ($healthy) {
    Remove-Item -LiteralPath $BakPath -Force -ErrorAction SilentlyContinue
    exit 0
}

# Roll back if the new version crashed or failed to confirm health in time.
Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -eq $ExePath
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2

for ($attempt = 0; $attempt -lt 10; $attempt++) {
    try {
        if (Test-Path -LiteralPath $ExePath) {
            Remove-Item -LiteralPath $ExePath -Force
        }
        Move-Item -LiteralPath $BakPath -Destination $ExePath -Force
        break
    } catch {
        Start-Sleep -Milliseconds 500
    }
}

$failObj = @{
    schema = 1
    state = "failed"
    tag = $Tag
    previous_version = $PrevVersion
    message = "Update failed health check and rolled back."
} | ConvertTo-Json -Compress
$tmpState = "$StateFile.tmp"
Set-Content -LiteralPath $tmpState -Value $failObj -Encoding UTF8
Move-Item -LiteralPath $tmpState -Destination $StateFile -Force
Start-Process -FilePath $ExePath
exit 1
"""


class GitHubReleaseUpdater:
    REPO_OWNER = "Scott-Meyer"
    REPO_NAME = "rpi-desk-controller"
    CURRENT_VERSION = f"v{__version__}"
    API_URL = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/releases/latest"

    def __init__(self, update_dir: Optional[Path] = None):
        self._update_dir = (
            Path(update_dir)
            if update_dir is not None
            else user_config_path().parent / ".update"
        )
        self._state_path = self._update_dir / "state.json"
        self._etag: Optional[str] = None
        self._logged_failed_tag: Optional[str] = None
        self._lock = threading.Lock()

    @classmethod
    def release_url(cls, tag: str) -> str:
        safe_tag = quote(tag, safe="")
        return (
            f"https://github.com/{cls.REPO_OWNER}/{cls.REPO_NAME}/"
            f"releases/tag/{safe_tag}"
        )

    @staticmethod
    def _platform_asset_name() -> Optional[str]:
        if sys.platform == "darwin":
            return "DeskAgent-macOS.dmg"
        if sys.platform == "win32":
            return "DeskAgent-Windows.exe"
        return None

    @staticmethod
    def install_target() -> Optional[Path]:
        """Return the writable frozen bundle/executable path, or None if ineligible."""
        if not getattr(sys, "frozen", False):
            return None
        exe = Path(sys.executable).resolve()
        if sys.platform == "darwin":
            if (
                exe.parent.name == "MacOS"
                and exe.parent.parent.name == "Contents"
                and exe.parent.parent.parent.suffix == ".app"
            ):
                app_bundle = exe.parent.parent.parent
                if app_bundle.is_dir() and os.access(app_bundle.parent, os.W_OK):
                    return app_bundle
            return None
        if sys.platform == "win32":
            if exe.is_file() and exe.suffix.lower() == ".exe":
                if os.access(exe.parent, os.W_OK):
                    return exe
            return None
        return None

    def _read_state(self) -> dict[str, Any]:
        if not self._state_path.is_file():
            return {"state": "idle"}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {"state": "idle"}
        return data if isinstance(data, dict) else {"state": "idle"}

    def _write_state(self, state: dict[str, Any]) -> None:
        self._update_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            **state,
            "schema": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".state-", dir=self._update_dir)
        tmp_path = Path(tmp_name)
        try:
            if os.name != "nt":
                os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self._state_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def mark_healthy(self) -> bool:
        """Confirm this desktop agent version started cleanly after an update."""
        with self._lock:
            state = self._read_state()
            if state.get("state") != "awaiting_health":
                return False
            if state.get("tag") != self.CURRENT_VERSION:
                return False
            self._write_state(
                {
                    **state,
                    "state": "completed",
                    "message": f"Updated to {self.CURRENT_VERSION} successfully.",
                }
            )
            logger.info("Desktop update to %s confirmed healthy", self.CURRENT_VERSION)
            return True

    @classmethod
    def check_for_updates(cls, etag: Optional[str] = None) -> dict[str, Any]:
        """Return update metadata without downloading or executing code."""
        headers = {"Accept": "application/vnd.github+json"}
        if etag:
            headers["If-None-Match"] = etag
        try:
            response = requests.get(
                cls.API_URL,
                headers=headers,
                timeout=10,
            )
            if response.status_code == 304:
                return {
                    "update_available": False,
                    "not_modified": True,
                    "etag": etag,
                }
            if response.status_code != 200:
                logger.warning(
                    "GitHub Releases check returned status %s",
                    response.status_code,
                )
                return {"update_available": False, "etag": etag}
            if len(response.content) > _MAX_METADATA_BYTES:
                logger.warning("GitHub Releases response exceeded size limit")
                return {"update_available": False, "etag": etag}

            new_etag = response.headers.get("ETag") or etag
            data = response.json()
            if data.get("draft") or data.get("prerelease"):
                return {"update_available": False, "etag": new_etag}
            latest_tag = str(data.get("tag_name", "")).strip()
            if not _TAG_PATTERN.fullmatch(latest_tag):
                raise ValueError(f"Unexpected release tag: {latest_tag!r}")
            current = Version(cls.CURRENT_VERSION.lstrip("v"))
            latest = Version(latest_tag.lstrip("v"))
        except (InvalidVersion, TypeError, ValueError):
            logger.exception("GitHub returned an invalid release version")
            return {"update_available": False, "etag": etag}
        except requests.RequestException:
            logger.exception("GitHub release check failed")
            return {"update_available": False, "etag": etag}

        if latest <= current:
            return {
                "update_available": False,
                "latest_version": latest_tag,
                "etag": new_etag,
            }

        assets: dict[str, str] = {}
        for asset in data.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            name = asset.get("name")
            asset_url = asset.get("url")
            if (
                isinstance(name, str)
                and isinstance(asset_url, str)
                and asset_url.startswith(
                    f"https://api.github.com/repos/{cls.REPO_OWNER}/{cls.REPO_NAME}/releases/assets/"
                )
            ):
                assets[name] = asset_url

        return {
            "update_available": True,
            "latest_version": latest_tag,
            "release_notes": data.get("body", ""),
            "release_url": cls.release_url(latest_tag),
            "assets": assets,
            "etag": new_etag,
        }

    @staticmethod
    def _download_asset(
        url: str,
        destination: Path,
        max_bytes: int,
    ) -> str:
        """Stream-download a GitHub release asset and return its SHA-256 hex digest."""
        digest = hashlib.sha256()
        received = 0
        response = requests.get(
            url,
            headers={"Accept": "application/octet-stream"},
            timeout=(10, 120),
            stream=True,
        )
        try:
            response.raise_for_status()
            length = response.headers.get("Content-Length")
            if length is not None and int(length) > max_bytes:
                raise ValueError("Release asset exceeds maximum allowed size")
            with destination.open("wb") as out:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    received += len(chunk)
                    if received > max_bytes:
                        raise ValueError("Release asset exceeds maximum allowed size")
                    digest.update(chunk)
                    out.write(chunk)
        finally:
            response.close()
        return digest.hexdigest()

    @staticmethod
    def _parse_checksum(checksums_text: str, asset_name: str) -> str:
        for line in checksums_text.splitlines():
            parts = line.strip().split()
            if len(parts) == 2:
                digest, filename = parts
                filename = filename.lstrip("*")
                if filename == asset_name and _SHA256_PATTERN.fullmatch(digest.lower()):
                    return digest.lower()
        raise ValueError(
            f"SHA-256 checksum for {asset_name} not found in SHA256SUMS.txt"
        )

    def _download_verified_asset(
        self,
        info: dict[str, Any],
        staging_dir: Path,
    ) -> Path:
        asset_name = self._platform_asset_name()
        if not asset_name:
            raise RuntimeError(f"Self-update is not supported on {sys.platform}")
        assets = info.get("assets") or {}
        asset_url = assets.get(asset_name)
        checksums_url = assets.get("SHA256SUMS.txt")
        if not asset_url or not checksums_url:
            raise RuntimeError(
                f"Release {info.get('latest_version')} is missing {asset_name} or SHA256SUMS.txt"
            )

        checksums_path = staging_dir / "SHA256SUMS.txt"
        self._download_asset(checksums_url, checksums_path, _MAX_CHECKSUMS_BYTES)
        expected_sha256 = self._parse_checksum(
            checksums_path.read_text(encoding="utf-8"),
            asset_name,
        )

        asset_path = staging_dir / asset_name
        actual_sha256 = self._download_asset(asset_url, asset_path, _MAX_ASSET_BYTES)
        if not hmac.compare_digest(actual_sha256, expected_sha256):
            raise RuntimeError(f"SHA-256 verification failed for {asset_name}")
        return asset_path

    def _stage_and_launch_macos(
        self,
        dmg_path: Path,
        app_target: Path,
        tag: str,
    ) -> None:
        mount_dir = dmg_path.parent / "mnt"
        mount_dir.mkdir(parents=True, exist_ok=True)
        new_path = app_target.parent / f".{app_target.name}.new"
        bak_path = app_target.parent / f".{app_target.name}.bak"
        if new_path.exists():
            shutil.rmtree(new_path)

        subprocess.run(
            [
                "/usr/bin/hdiutil",
                "attach",
                str(dmg_path),
                "-nobrowse",
                "-readonly",
                "-mountpoint",
                str(mount_dir),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        try:
            source_app = mount_dir / "DeskAgent-macOS.app"
            if not (source_app / "Contents" / "MacOS" / "DeskAgent-macOS").is_file():
                raise RuntimeError(
                    "Downloaded DMG does not contain DeskAgent-macOS.app"
                )
            shutil.copytree(source_app, new_path, symlinks=True)
        finally:
            subprocess.run(
                ["/usr/bin/hdiutil", "detach", str(mount_dir), "-quiet"],
                check=False,
                capture_output=True,
                timeout=30,
            )

        subprocess.run(
            ["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(new_path)],
            check=False,
            capture_output=True,
            timeout=15,
        )

        self._write_state(
            {
                "state": "awaiting_health",
                "tag": tag,
                "previous_version": self.CURRENT_VERSION,
                "message": f"Installing {tag}; verifying startup.",
            }
        )

        helper_path = self._update_dir / "apply-update.sh"
        helper_path.write_text(_MACOS_APPLY_SCRIPT, encoding="utf-8")
        os.chmod(helper_path, 0o700)

        subprocess.Popen(
            [
                "/bin/sh",
                str(helper_path),
                str(os.getpid()),
                str(app_target),
                str(new_path),
                str(bak_path),
                str(self._state_path),
                tag,
                self.CURRENT_VERSION,
                str(_HEALTH_TIMEOUT_SECONDS),
            ],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @staticmethod
    def _windows_wait_pids(exe_target: Path) -> str:
        """Include both worker PID and PyInstaller --onefile parent bootloader PID."""
        pids = [os.getpid()]
        parent_pid = os.getppid()
        if parent_pid and parent_pid not in pids:
            try:
                import psutil

                parent = psutil.Process(parent_pid)
                if Path(parent.exe()).resolve() == exe_target:
                    pids.append(parent_pid)
            except Exception:
                pass
        return ",".join(str(pid) for pid in pids)

    def _stage_and_launch_windows(
        self,
        downloaded_exe: Path,
        exe_target: Path,
        tag: str,
    ) -> None:
        new_path = exe_target.parent / f"{exe_target.name}.new"
        bak_path = exe_target.parent / f"{exe_target.name}.bak"
        shutil.copy2(downloaded_exe, new_path)

        self._write_state(
            {
                "state": "awaiting_health",
                "tag": tag,
                "previous_version": self.CURRENT_VERSION,
                "message": f"Installing {tag}; verifying startup.",
            }
        )

        helper_path = self._update_dir / "apply-update.ps1"
        helper_path.write_text(_WINDOWS_APPLY_SCRIPT, encoding="utf-8")

        base_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(helper_path),
            self._windows_wait_pids(exe_target),
            str(exe_target),
            str(new_path),
            str(bak_path),
            str(self._state_path),
            tag,
            self.CURRENT_VERSION,
            str(_HEALTH_TIMEOUT_SECONDS),
        ]
        try:
            subprocess.Popen(
                cmd,
                creationflags=base_flags | breakaway,
                close_fds=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            subprocess.Popen(
                cmd,
                creationflags=base_flags,
                close_fds=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def install_update(
        self,
        info: dict[str, Any],
        on_ready_to_restart: Callable[[], None],
    ) -> bool:
        """Download, verify, stage, and hand off a release update with rollback."""
        target = self.install_target()
        if target is None:
            return False
        tag = str(info.get("latest_version") or "").strip()
        if not _TAG_PATTERN.fullmatch(tag):
            return False

        self._update_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="stage-",
            dir=self._update_dir,
        ) as temp_dir:
            staging_dir = Path(temp_dir)
            asset_path = self._download_verified_asset(info, staging_dir)
            if sys.platform == "darwin":
                self._stage_and_launch_macos(asset_path, target, tag)
            elif sys.platform == "win32":
                self._stage_and_launch_windows(asset_path, target, tag)
            else:
                return False

        logger.info("Staged verified desktop update %s; exiting to apply", tag)
        on_ready_to_restart()
        return True

    def auto_update_if_available(
        self,
        on_ready_to_restart: Callable[[], None],
        *,
        on_notify: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        """Check for a newer release and self-update safely, skipping failed tags."""
        with self._lock:
            if self.install_target() is None:
                return {"action": "skipped", "reason": "not a writable frozen install"}

            info = self.check_for_updates(etag=self._etag)
            self._etag = info.get("etag", self._etag)
            if not info.get("update_available"):
                return {"action": "up_to_date"}

            latest_tag = str(info.get("latest_version") or "")
            previous = self._read_state()
            if previous.get("state") == "failed" and previous.get("tag") == latest_tag:
                if self._logged_failed_tag != latest_tag:
                    logger.warning(
                        "Skipping auto-update to %s: previous attempt failed and rolled back",
                        latest_tag,
                    )
                    self._logged_failed_tag = latest_tag
                return {"action": "skipped_failed", "tag": latest_tag}

            try:
                if on_notify is not None:
                    on_notify(f"Updating Desk Agent to {latest_tag}…")
                installed = self.install_update(info, on_ready_to_restart)
            except Exception as exc:
                logger.exception("Desktop auto-update to %s failed", latest_tag)
                return {"action": "error", "tag": latest_tag, "reason": str(exc)}

            return (
                {"action": "updating", "tag": latest_tag}
                if installed
                else {"action": "skipped", "reason": "not installable"}
            )

    @classmethod
    def open_release(cls, tag: str) -> bool:
        """Open the canonical GitHub release page for manual verification."""
        if not tag:
            return False
        return bool(webbrowser.open(cls.release_url(tag)))
