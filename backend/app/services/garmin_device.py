from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote

from defusedxml import ElementTree as ET

from .. import config
from ..errors import DomainError

logger = logging.getLogger(__name__)

GARMIN_CONNECT_COURSES_URL = "https://connect.garmin.com/modern/courses"
GARMIN_EXPLORE_URL = "https://explore.garmin.com/"

DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3


def _find_child_ci(parent: Path, target_lower: str) -> Path | None:
    try:
        for entry in parent.iterdir():
            if entry.name.lower() == target_lower:
                return entry
    except OSError:
        return None
    return None


def _parse_garmin_device_name(garmin_dir: Path, fallback: str) -> str:
    xml_path = _find_child_ci(garmin_dir, "garmindevice.xml")
    if not xml_path or not xml_path.is_file():
        return fallback
    try:
        raw = xml_path.read_bytes()[: 2 * 1024 * 1024]
        root = ET.fromstring(raw.decode("utf-8", errors="replace"))
        for el in root.iter():
            if el.tag.split("}")[-1].lower() == "model":
                for child in el:
                    if child.tag.split("}")[-1].lower() == "description" and child.text and child.text.strip():
                        return child.text.strip()
    except Exception as exc:
        logger.debug("Could not parse GarminDevice.xml in %s: %s", garmin_dir, exc)
    return fallback


def is_running_in_docker() -> bool:
    """Return True when the backend process appears to run inside a Docker container."""
    return Path("/.dockerenv").exists() or os.environ.get("RUNNING_IN_DOCKER", "").strip().lower() in ("1", "true", "yes")


def _inspect_candidate_root(
    root_path: Path,
    *,
    explicit: bool = False,
    require_device_xml: bool = False,
) -> dict[str, str] | None:
    try:
        if not root_path.exists() or not root_path.is_dir():
            return None
    except OSError:
        return None

    # Allow explicit override pointing directly to NEWFILES or GPX or GARMIN
    if explicit:
        lname = root_path.name.lower()
        if lname in ("newfiles", "gpx"):
            parent_garmin = root_path.parent
            label = _parse_garmin_device_name(parent_garmin, f"Garmin ({root_path.name})")
            resolved = str(root_path.resolve())
            return {
                "id": hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:12],
                "name": label,
                "mount_path": str(parent_garmin.resolve()),
                "target_dir": resolved,
                "kind": "newfiles" if lname == "newfiles" else "gpx",
            }

    garmin_dir = root_path if root_path.name.lower() == "garmin" else _find_child_ci(root_path, "garmin")
    if not garmin_dir or not garmin_dir.is_dir():
        return None

    newfiles_dir = _find_child_ci(garmin_dir, "newfiles")
    gpx_dir = _find_child_ci(garmin_dir, "gpx")
    has_device_xml = _find_child_ci(garmin_dir, "garmindevice.xml") is not None
    if require_device_xml and not has_device_xml:
        return None

    if newfiles_dir and newfiles_dir.is_dir():
        target_dir = newfiles_dir
        kind = "newfiles"
    elif gpx_dir and gpx_dir.is_dir():
        target_dir = gpx_dir
        kind = "gpx"
    elif has_device_xml:
        target_dir = garmin_dir / "NewFiles"
        kind = "newfiles"
    else:
        return None

    fallback = f"Garmin USB ({root_path.name or str(root_path).rstrip(os.sep)})"
    name = _parse_garmin_device_name(garmin_dir, fallback)
    resolved = str(target_dir.resolve())
    return {
        "id": hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:12],
        "name": name,
        "mount_path": str(root_path.resolve()),
        "target_dir": resolved,
        "kind": kind,
    }


def _candidate_mount_roots() -> list[Path]:
    roots: list[Path] = []
    if sys.platform == "win32":
        get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        for code in range(ord("D"), ord("Z") + 1):
            drive = f"{chr(code)}:\\"
            try:
                dtype = get_drive_type(drive)
            except Exception:
                continue
            if dtype in (DRIVE_REMOVABLE, DRIVE_FIXED):
                roots.append(Path(drive))
    elif sys.platform == "darwin":
        vol = Path("/Volumes")
        if vol.is_dir():
            roots.extend(p for p in vol.iterdir() if p.is_dir())
    else:
        for base in (Path("/media"), Path("/run/media"), Path("/mnt")):
            if not base.is_dir():
                continue
            try:
                for child in base.iterdir():
                    if not child.is_dir():
                        continue
                    roots.append(child)
                    try:
                        for sub in child.iterdir():
                            if sub.is_dir():
                                roots.append(sub)
                    except OSError:
                        pass
            except OSError:
                pass
    return roots


def _is_windows_fixed_drive(root: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        return ctypes.windll.kernel32.GetDriveTypeW(str(root)) == DRIVE_FIXED
    except Exception:
        return False


def discover_garmin_usb_devices() -> list[dict[str, str]]:
    """Discover connected Garmin USB devices exposing GARMIN/NEWFILES or GARMIN/GPX."""
    found: list[dict[str, str]] = []
    seen: set[str] = set()

    configured = (config.settings.garmin_device_path or "").strip()
    if configured:
        dev = _inspect_candidate_root(Path(configured), explicit=True)
        if dev and dev["target_dir"] not in seen:
            seen.add(dev["target_dir"])
            found.append(dev)

    for root in _candidate_mount_roots():
        require_xml = _is_windows_fixed_drive(root)
        dev = _inspect_candidate_root(root, explicit=False, require_device_xml=require_xml)
        if dev and dev["target_dir"] not in seen:
            seen.add(dev["target_dir"])
            found.append(dev)

    return found


_TRANSLIT_TABLE = str.maketrans({
    "æ": "ae",
    "Æ": "Ae",
    "ø": "o",
    "Ø": "O",
    "å": "a",
    "Å": "A",
    "ä": "a",
    "Ä": "A",
    "ö": "o",
    "Ö": "O",
    "ü": "u",
    "Ü": "U",
    "ß": "ss",
})


def sanitize_gpx_filename_stem(route_name: str) -> str:
    translit = (route_name or "").translate(_TRANSLIT_TABLE)
    ascii_str = unicodedata.normalize("NFKD", translit).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9_-]+", "_", ascii_str).strip("_")[:64] or "route"


_sanitize_gpx_stem = sanitize_gpx_filename_stem


def build_gpx_content_disposition(route_name: str) -> str:
    """Build an RFC 5987 Content-Disposition header with ASCII fallback and UTF-8 filename*."""
    raw_name = (route_name or "").strip() or "route"
    ascii_stem = sanitize_gpx_filename_stem(raw_name)
    cleaned = "".join(ch for ch in raw_name if unicodedata.category(ch) not in ("Cc", "Cf"))
    safe_utf8_stem = re.sub(r'[\\/:*?"<>|]+', "_", cleaned).strip(" ._")[:96].strip(" ._") or "route"
    encoded = quote(f"{safe_utf8_stem}.gpx", safe="")
    return f'attachment; filename="{ascii_stem}.gpx"; filename*=UTF-8\'\'{encoded}'


def write_gpx_to_garmin_device(target_dir_str: str, route_name: str, gpx_xml: str) -> dict[str, Any]:
    """Write a GPX file into a verified connected Garmin USB device directory without overwriting existing files."""
    requested = str(Path(target_dir_str).resolve())
    devices = discover_garmin_usb_devices()
    matched = next((d for d in devices if d["target_dir"] == requested), None)
    if not matched:
        raise DomainError(
            "GARMIN_DEVICE_NOT_FOUND",
            "Garmin USB device is not connected or unavailable.",
            status_code=404,
        )

    target_dir = Path(matched["target_dir"])
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = _sanitize_gpx_stem(route_name)

    payload = gpx_xml.encode("utf-8")
    suffix = 1
    while True:
        filename = f"{safe_stem}.gpx" if suffix == 1 else f"{safe_stem}_{suffix}.gpx"
        dest = target_dir / filename
        try:
            with dest.open("xb") as fh:
                fh.write(payload)
            break
        except FileExistsError:
            suffix += 1
            if suffix > 999:
                raise OSError("Too many colliding route files on Garmin device.")

    return {
        "ok": True,
        "device_name": matched["name"],
        "filename": filename,
        "file_path": str(dest),
        "target_dir": matched["target_dir"],
        "kind": matched["kind"],
    }
