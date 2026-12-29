#!/usr/bin/env python3
"""wh1sky's IPA Repo toolkit.

GitHub-Actions-friendly generator for an AltStore-format JSON source
(LiveContainer-compatible). IPA payloads are hosted outside the repo; only
JSON metadata, icons and small workflow files live in Git.

Commands:
  add-url     Download an IPA from an external URL, verify it and add/update an app
  build       Regenerate apps.json from repo.json + apps/*/meta.json
  validate    Check metadata, apps.json and (optionally) external download URLs
  check-urls  Lightweight reachability check for every external IPA URL
  info        Print a short summary of the repo
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APPS_DIR = ROOT / "apps"
ASSETS_DIR = ROOT / "assets"
SCRIPTS_DIR = ROOT / "scripts"
CONFIG_PATH = ROOT / "repo.json"
SOURCE_PATH = ROOT / "apps.json"

CATEGORIES = [
    "developer",
    "entertainment",
    "games",
    "lifestyle",
    "other",
    "photo-video",
    "social",
    "utilities",
]
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")

USER_AGENT = "wh1sky-ipa-repo/1.0 (+https://t.me/namae_wa_wh1sky)"
MAX_IPA_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB safety cap
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class RepoError(Exception):
    """User-facing error."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RepoError(f"missing file: {rel(path)}")
    except json.JSONDecodeError as exc:
        raise RepoError(f"invalid JSON in {rel(path)}: {exc}")


def write_text(path: Path, text: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def write_json(path: Path, data) -> bool:
    return write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def sha256_file(path: Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def human_size(num) -> str:
    try:
        value = float(num)
    except (TypeError, ValueError):
        return str(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            if unit == "GB":
                return f"{value:.2f} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1000.0
    return f"{num} B"


def hex_no_hash(value: str) -> str:
    if not isinstance(value, str) or not HEX_RE.match(value.strip()):
        raise RepoError(f"invalid hex color: {value!r}")
    return value.strip().lstrip("#").lower()


def normalize_tint(value: str) -> str:
    return "#" + hex_no_hash(value).upper()


def valid_date(value) -> bool:
    if not isinstance(value, str) or not DATE_RE.match(value):
        return False
    try:
        dt.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def is_http_url(value) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def is_placeholder_url(value) -> bool:
    if not isinstance(value, str):
        return False
    lowered = value.lower()
    if "replace-me" in lowered or "your-url-here" in lowered:
        return True
    try:
        host = (urllib.parse.urlparse(value).hostname or "").lower()
    except ValueError:
        return False
    return host.endswith(".invalid") or host in (
        "example.com",
        "www.example.com",
        "example.org",
        "www.example.org",
    )


def url_host(value: str) -> str:
    try:
        return urllib.parse.urlparse(value).hostname or value
    except ValueError:
        return value


def resolve_url(value: str, base_url: str) -> str:
    """Resolve value against base_url when base_url is set, else keep it as-is."""
    if is_http_url(value) or not base_url:
        return value
    return urllib.parse.urljoin(base_url, value.lstrip("/"))


def normalize_base_url(base_url: str) -> str:
    base_url = (base_url or "").strip()
    if not base_url:
        return ""
    if not is_http_url(base_url):
        raise RepoError(f"--base-url must be an http(s) URL, got {base_url!r}")
    if not base_url.endswith("/"):
        base_url += "/"
    return base_url


def sort_apps(apps, config):
    order = {bid: idx for idx, bid in enumerate(config.get("featuredApps", []))}
    return sorted(
        apps,
        key=lambda app: (
            order.get(app.get("bundleIdentifier"), len(order)),
            app.get("name", "").lower(),
        ),
    )


def find_apps():
    apps = []
    if not APPS_DIR.is_dir():
        return apps
    for folder in sorted(APPS_DIR.iterdir()):
        if not folder.is_dir():
            continue
        meta_path = folder / "meta.json"
        if not meta_path.exists():
            continue
        meta = load_json(meta_path)
        meta["_dir"] = folder.name
        meta["_path"] = meta_path
        apps.append(meta)
    return apps


def load_config():
    config = load_json(CONFIG_PATH)
    if not isinstance(config, dict):
        raise RepoError("repo.json must contain a JSON object")
    return config


def unique(items):
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# External HTTP helpers
# ---------------------------------------------------------------------------


def _request(url: str, method: str = "GET", headers=None, timeout: int = 60):
    merged = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        merged.update(headers)
    request = urllib.request.Request(url, method=method, headers=merged)
    return urllib.request.urlopen(request, timeout=timeout)


def download_url(url: str, dest: Path, expected_sha256=None):
    """Stream url to dest. Returns (size, sha256). Never stores anything in Git."""
    if not is_http_url(url):
        raise RepoError(f"download URL must be http(s): {url!r}")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    next_report = 50 * 1000 * 1000
    try:
        with _request(url, timeout=120) as response, open(dest, "wb") as output:
            status = getattr(response, "status", 200)
            if status not in (200, 206):
                raise RepoError(f"download failed: HTTP {status} for {url}")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_IPA_BYTES:
                    raise RepoError(
                        f"file exceeds the {human_size(MAX_IPA_BYTES)} safety cap: {url}"
                    )
                digest.update(chunk)
                output.write(chunk)
                if total >= next_report:
                    print(f"  ... {human_size(total)} downloaded", flush=True)
                    next_report += 50 * 1000 * 1000
    except urllib.error.HTTPError as exc:
        raise RepoError(f"download failed: HTTP {exc.code} {exc.reason} for {url}")
    except urllib.error.URLError as exc:
        raise RepoError(f"download failed: {exc.reason} ({url})")
    except OSError as exc:
        raise RepoError(f"download failed: {exc}")

    if total == 0:
        raise RepoError(f"download returned 0 bytes: {url}")
    sha = digest.hexdigest()
    if expected_sha256 and sha != expected_sha256:
        raise RepoError(
            f"sha256 mismatch: expected {expected_sha256}, downloaded {sha}"
        )
    return total, sha


def _content_length(headers):
    value = headers.get("Content-Length") if headers else None
    if value and str(value).strip().isdigit():
        return int(str(value).strip())
    return None


def check_url(url: str):
    """HEAD with a ranged-GET fallback.

    Returns (ok, status, total_size_or_None, error_or_None). Hosts that reject
    HEAD (403/405/501) are retried with `Range: bytes=0-1023`.
    """
    head_error = None
    try:
        with _request(url, method="HEAD", timeout=30) as response:
            status = getattr(response, "status", 200)
            length = _content_length(response.headers)
            if 200 <= status < 400 and length != 0:
                return True, status, length, None
            head_error = f"HEAD returned HTTP {status}"
    except urllib.error.HTTPError as exc:
        if exc.code not in (400, 403, 405, 501):
            return False, exc.code, None, f"HTTP {exc.code} {exc.reason}"
        head_error = f"HEAD returned HTTP {exc.code}"
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        head_error = str(getattr(exc, "reason", exc))

    try:
        with _request(
            url, headers={"Range": "bytes=0-1023"}, timeout=30
        ) as response:
            status = getattr(response, "status", 200)
            data = response.read(1024)
            if not data:
                return False, status, None, "empty response body"
            total = None
            content_range = response.headers.get("Content-Range")
            if content_range and "/" in content_range:
                tail = content_range.rsplit("/", 1)[-1].strip()
                if tail.isdigit():
                    total = int(tail)
            if total is None and status == 200:
                total = _content_length(response.headers)
            return True, status, total, None
    except urllib.error.HTTPError as exc:
        return (
            False,
            exc.code,
            None,
            f"GET range failed: HTTP {exc.code} {exc.reason} (after {head_error})",
        )
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        reason = str(getattr(exc, "reason", exc))
        return False, None, None, f"GET range failed: {reason} (after {head_error})"


# ---------------------------------------------------------------------------
# IPA inspection
# ---------------------------------------------------------------------------


def read_ipa_info(path: Path):
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            plist_names = [
                name
                for name in names
                if name.startswith("Payload/")
                and name.endswith(".app/Info.plist")
                and name.count("/") == 2
            ]
            if not plist_names:
                raise RepoError(
                    "not a valid IPA: missing Payload/<Name>.app/Info.plist"
                )
            if len(plist_names) > 1:
                raise RepoError(
                    "IPA contains multiple app bundles: " + ", ".join(plist_names)
                )
            plist_name = plist_names[0]
            app_dir = plist_name.rsplit("/", 1)[0]
            info = plistlib.loads(archive.read(plist_name))
    except zipfile.BadZipFile as exc:
        raise RepoError(f"not a zip/IPA file: {exc}")
    except OSError as exc:
        raise RepoError(f"cannot read IPA: {exc}")

    missing = [
        key
        for key in ("CFBundleIdentifier", "CFBundleShortVersionString", "CFBundleVersion")
        if not info.get(key)
    ]
    if missing:
        raise RepoError("Info.plist is missing: " + ", ".join(missing))

    app_name = app_dir.rsplit("/", 1)[-1][:-4]
    return {
        "app_dir": app_dir,
        "app_name": app_name,
        "info": info,
        "bundle_id": str(info["CFBundleIdentifier"]),
        "version": str(info["CFBundleShortVersionString"]),
        "build_version": str(info["CFBundleVersion"]),
        "min_os": str(info.get("MinimumOSVersion") or "0.0"),
        "display_name": str(
            info.get("CFBundleDisplayName") or info.get("CFBundleName") or app_name
        ),
        "executable": str(info.get("CFBundleExecutable") or ""),
    }


def find_icon_bytes(ipa_path: Path, ipa_info):
    info = ipa_info["info"]
    app_dir = ipa_info["app_dir"]
    with zipfile.ZipFile(ipa_path) as archive:
        names = set(archive.namelist())
        for artwork in ("iTunesArtwork@3x", "iTunesArtwork@2x", "iTunesArtwork"):
            if artwork in names:
                return archive.read(artwork)

        preferred = []
        for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
            icons = info.get(key) or {}
            if not isinstance(icons, dict):
                continue
            primary = icons.get("CFBundlePrimaryIcon") or {}
            if isinstance(primary, dict):
                preferred.extend(primary.get("CFBundleIconFiles") or [])
        icon_name = info.get("CFBundleIconName") or ""
        depth = app_dir.count("/") + 1
        candidates = []
        for name in names:
            if not name.startswith(app_dir + "/"):
                continue
            if name.count("/") != depth or not name.lower().endswith(".png"):
                continue
            base = name.rsplit("/", 1)[-1]
            score = 0
            if icon_name and icon_name in base:
                score += 100
            if "AppIcon" in base:
                score += 60
            if any(base.startswith(prefix) for prefix in preferred):
                score += 40
            if "60x60" in base or "1024" in base:
                score += 20
            size = archive.getinfo(name).file_size
            candidates.append((score, size, name))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return archive.read(candidates[0][2])


def save_png_icon(image_bytes: bytes, out_path: Path, size: int = 512):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sips = shutil.which("sips")
    magick = shutil.which("magick") or shutil.which("convert")
    if not sips and not magick:
        if image_bytes.startswith(PNG_MAGIC):
            out_path.write_bytes(image_bytes)
            return
        raise RepoError(
            "icon is not PNG and neither sips nor ImageMagick is available; "
            "commit a PNG icon manually at apps/<slug>/icon.png"
        )

    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as tmp:
        tmp.write(image_bytes)
        tmp_name = tmp.name
    try:
        if sips:
            command = [
                sips,
                "-s",
                "format",
                "png",
                "-z",
                str(size),
                str(size),
                tmp_name,
                "--out",
                str(out_path),
            ]
        else:
            command = [
                magick,
                tmp_name,
                "-resize",
                f"{size}x{size}!",
                "-strip",
                f"PNG:{out_path}",
            ]
        result = subprocess.run(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        if result.returncode != 0 or not out_path.exists():
            raise RepoError(
                "could not convert the icon to PNG: "
                + result.stderr.decode("utf-8", "replace").strip()
            )
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def extract_privacy(info) -> dict:
    privacy = {}
    for key in sorted(info):
        value = info[key]
        if key.endswith("UsageDescription") and isinstance(value, str):
            privacy[key] = value
    return privacy


# ---------------------------------------------------------------------------
# Source JSON
# ---------------------------------------------------------------------------


def build_source(config, apps, base_url: str = ""):
    base_url = normalize_base_url(base_url)
    featured = [
        bid
        for bid in config.get("featuredApps", [])
        if any(app.get("bundleIdentifier") == bid for app in apps)
    ]
    if not featured:
        featured = [app["bundleIdentifier"] for app in apps[:5]]

    source_apps = []
    for app in apps:
        slug = app["slug"]
        icon_path = app.get("icon", "icon.png")
        icon_url = icon_path if is_http_url(icon_path) else f"apps/{slug}/{icon_path}"
        icon_url = resolve_url(icon_url, base_url)

        versions_out = []
        for version in app.get("versions", []):
            download = version.get("downloadURL")
            if not download:
                raise RepoError(
                    f"apps/{slug}: version {version.get('version', '?')} has no downloadURL"
                )
            build_version = str(version.get("buildVersion", ""))
            versions_out.append(
                {
                    "version": str(version["version"]),
                    "buildVersion": build_version,
                    "buildNumber": build_version,
                    "date": version["date"],
                    "localizedDescription": version.get("localizedDescription", ""),
                    "downloadURL": resolve_url(download, base_url),
                    "size": int(version["size"]),
                    "minOSVersion": str(version.get("minOSVersion", "")),
                }
            )
        if not versions_out:
            continue
        latest = versions_out[0]

        screenshots = [
            resolve_url(item, base_url) for item in app.get("screenshotURLs", [])
        ]
        permissions = app.get("appPermissions") or {}

        source_apps.append(
            {
                "beta": bool(app.get("beta", False)),
                "name": app["name"],
                "bundleIdentifier": app["bundleIdentifier"],
                "developerName": app["developerName"],
                "subtitle": app["subtitle"],
                "version": latest["version"],
                "versionDate": latest["date"],
                "versionDescription": latest["localizedDescription"],
                "downloadURL": latest["downloadURL"],
                "localizedDescription": app["localizedDescription"],
                "iconURL": icon_url,
                "tintColor": hex_no_hash(app["tintColor"]),
                "category": app["category"],
                "size": latest["size"],
                "screenshotURLs": screenshots,
                "appPermissions": {
                    "entitlements": list(permissions.get("entitlements", [])),
                    "privacy": dict(permissions.get("privacy", {})),
                },
                "versions": versions_out,
            }
        )

    news_out = []
    for item in config.get("news", []):
        news_item = {
            "title": item["title"],
            "identifier": item["identifier"],
            "caption": item.get("caption", item.get("text", "")),
            "date": item["date"],
            "tintColor": hex_no_hash(item.get("tintColor", config["tintColor"])),
            "notify": bool(item.get("notify", False)),
        }
        for optional in ("appID", "imageURL", "url"):
            if item.get(optional):
                news_item[optional] = resolve_url(item[optional], base_url)
        news_out.append(news_item)

    source = {"name": config["name"], "identifier": config["identifier"]}
    if config.get("website"):
        source["website"] = resolve_url(config["website"], base_url)
    source.update(
        {
            "subtitle": config["subtitle"],
            "description": config["description"],
            "tintColor": hex_no_hash(config["tintColor"]),
            "iconURL": resolve_url(config["icon"], base_url),
            "headerURL": resolve_url(config["header"], base_url),
            "apps": source_apps,
            "news": news_out,
        }
    )
    return source


def build_all(base_url: str = ""):
    config = load_config()
    apps = sort_apps(find_apps(), config)
    source = build_source(config, apps, base_url)
    source_text = json.dumps(source, ensure_ascii=False, indent=4) + "\n"
    return config, apps, source, source_text


def cmd_build(args):
    base_url = normalize_base_url(
        args.base_url or os.environ.get("REPO_BASE_URL", "")
    )
    config, apps, source, source_text = build_all(base_url)
    if args.check:
        if not SOURCE_PATH.exists() or SOURCE_PATH.read_text(encoding="utf-8") != source_text:
            print(
                "apps.json is out of date (run: python3 scripts/repo.py build)",
                file=sys.stderr,
            )
            return 1
        print(
            f"build check OK: {len(apps)} apps, apps.json up to date"
        )
        return 0
    changed = write_text(SOURCE_PATH, source_text)
    print(
        f"built {len(apps)} apps -> apps.json ({'updated' if changed else 'unchanged'})"
    )
    return 0


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_meta(app, errors, warnings, require_urls: bool):
    slug = app.get("slug", "?")
    prefix = f"apps/{app.get('_dir', slug)}: "
    if app.get("slug") != app.get("_dir"):
        errors.append(prefix + f"slug {app.get('slug')!r} does not match folder name")
    if not SLUG_RE.match(str(app.get("slug", ""))):
        errors.append(prefix + "slug must be lowercase letters, digits and dashes")
    for key in (
        "name",
        "bundleIdentifier",
        "developerName",
        "subtitle",
        "localizedDescription",
        "category",
        "tintColor",
        "icon",
        "versions",
    ):
        if key not in app or app[key] in ("", None, []):
            errors.append(prefix + f"missing field {key!r}")
    if app.get("category") not in CATEGORIES:
        errors.append(prefix + f"invalid category {app.get('category')!r}")
    try:
        hex_no_hash(app.get("tintColor", ""))
    except RepoError:
        errors.append(prefix + f"invalid tintColor {app.get('tintColor')!r}")

    icon = app.get("icon", "icon.png")
    if isinstance(icon, str) and not is_http_url(icon):
        icon_path = APPS_DIR / str(slug) / icon
        if not icon_path.is_file() or icon_path.stat().st_size == 0:
            errors.append(prefix + f"missing icon file {rel(icon_path)}")
        elif not icon_path.read_bytes()[:8] == PNG_MAGIC:
            errors.append(prefix + f"icon is not a PNG: {rel(icon_path)}")

    permissions = app.get("appPermissions")
    if permissions is not None and not isinstance(permissions, dict):
        errors.append(prefix + "appPermissions must be an object")

    versions = app.get("versions")
    if not isinstance(versions, list):
        errors.append(prefix + "versions must be a list")
        return
    if not versions:
        errors.append(prefix + "versions must not be empty")
        return

    seen_version_keys = set()
    previous_date = None
    for index, version in enumerate(versions):
        vprefix = prefix + f"versions[{index}]: "
        if not isinstance(version, dict):
            errors.append(vprefix + "must be an object")
            continue
        for key in (
            "version",
            "buildVersion",
            "date",
            "minOSVersion",
            "localizedDescription",
            "downloadURL",
            "size",
            "sha256",
        ):
            if key not in version or version[key] in ("", None):
                errors.append(vprefix + f"missing field {key!r}")
        if not valid_date(version.get("date")):
            errors.append(vprefix + f"invalid date {version.get('date')!r}")
        else:
            if previous_date is not None and version["date"] > previous_date:
                errors.append(vprefix + "versions must be newest first (date order)")
            previous_date = version["date"]
        if not isinstance(version.get("sha256"), str) or not SHA_RE.match(
            version.get("sha256", "")
        ):
            errors.append(vprefix + "sha256 must be 64 lowercase hex characters")
        if not isinstance(version.get("size"), int) or version.get("size", 0) <= 0:
            errors.append(vprefix + "size must be a positive integer")
        if not version.get("version") or not version.get("buildVersion"):
            errors.append(vprefix + "version and buildVersion must not be empty")
        if not version.get("minOSVersion") or not re.match(
            r"^\d+(\.\d+){0,2}$", str(version.get("minOSVersion"))
        ):
            errors.append(vprefix + "minOSVersion must look like 15.0 / 18.2")
        key = (str(version.get("version")), str(version.get("buildVersion")))
        if key in seen_version_keys:
            errors.append(vprefix + f"duplicate version/build {key}")
        seen_version_keys.add(key)

        url = version.get("downloadURL")
        if not is_http_url(url):
            errors.append(vprefix + f"downloadURL must be an absolute http(s) URL: {url!r}")
        elif is_placeholder_url(url):
            message = vprefix + f"placeholder downloadURL ({url}) — run the Publish app workflow"
            if require_urls:
                errors.append(message)
            else:
                warnings.append(message)
        elif url.startswith("http://"):
            warnings.append(vprefix + f"downloadURL uses plain http:// ({url})")


def validate_source_schema(source, errors):
    """Mirror the fields LiveContainer's AltStore source parser needs."""
    if not isinstance(source, dict):
        errors.append("apps.json: root must be an object")
        return
    if not source.get("name"):
        errors.append("apps.json: missing top-level 'name' (LiveContainer rejects this)")
    for key in ("identifier", "subtitle", "description", "iconURL", "tintColor", "apps"):
        if key not in source:
            errors.append(f"apps.json: missing top-level {key!r}")
    apps = source.get("apps")
    if not isinstance(apps, list) or not apps:
        errors.append("apps.json: 'apps' must be a non-empty list")
        return

    bundles = set()
    base = "https://repo.invalid/apps.json"
    for index, app in enumerate(apps):
        prefix = f"apps.json: apps[{index}] ({app.get('name', '?')}): "
        if not app.get("name") or not app.get("bundleIdentifier"):
            errors.append(prefix + "name and bundleIdentifier are required by LiveContainer")
            continue
        bundle = app["bundleIdentifier"]
        if bundle in bundles:
            errors.append(prefix + f"duplicate bundleIdentifier {bundle!r}")
        bundles.add(bundle)

        versions = app.get("versions")
        if not isinstance(versions, list) or not versions:
            errors.append(prefix + "versions must be a non-empty list")
            continue
        for vindex, version in enumerate(versions):
            vprefix = prefix + f"versions[{vindex}]: "
            if not version.get("version"):
                errors.append(vprefix + "missing version")
            dl = version.get("downloadURL")
            if not dl:
                errors.append(vprefix + "missing downloadURL")
            else:
                resolved = urllib.parse.urljoin(base, dl)
                if not is_http_url(resolved):
                    errors.append(vprefix + f"downloadURL is not http(s): {dl!r}")
                elif not is_http_url(dl):
                    # Relative download URLs would point at the JSON host; IPAs live elsewhere.
                    errors.append(vprefix + f"downloadURL must be absolute (IPA is hosted externally): {dl!r}")
            if not valid_date(version.get("date")):
                errors.append(
                    vprefix + f"date not parseable by LiveContainer: {version.get('date')!r}"
                )
            if "buildNumber" not in version:
                errors.append(
                    vprefix + "missing 'buildNumber' (LiveContainer reads buildVersion from this key)"
                )
            if not isinstance(version.get("size"), int) or version.get("size", 0) <= 0:
                errors.append(vprefix + "size must be a positive integer")

        latest = versions[0]
        if app.get("version") != latest.get("version"):
            errors.append(prefix + "legacy 'version' must match versions[0]")
        if app.get("downloadURL") != latest.get("downloadURL"):
            errors.append(prefix + "legacy 'downloadURL' must match versions[0]")
        if app.get("size") != latest.get("size"):
            errors.append(prefix + "legacy 'size' must match versions[0]")
        if app.get("versionDate") != latest.get("date"):
            errors.append(prefix + "legacy 'versionDate' must match versions[0]")
        if "appPermissions" not in app:
            errors.append(prefix + "missing appPermissions")
        if "screenshotURLs" not in app:
            errors.append(prefix + "missing screenshotURLs")
        for url_key in ("iconURL",):
            value = app.get(url_key)
            if value:
                resolved = urllib.parse.urljoin(base, value)
                if not resolved.startswith(("http://", "https://")):
                    errors.append(prefix + f"{url_key} is not a valid URL: {value!r}")


def verify_remote_version(app, version, temp_dir: Path):
    """Download an external IPA and check size, sha256 and Info.plist."""
    url = version["downloadURL"]
    slug = app["slug"]
    temp_path = temp_dir / f"{slug}-{version['version']}.ipa"
    try:
        size, _sha = download_url(url, temp_path, version.get("sha256"))
        if size != version.get("size"):
            raise RepoError(
                f"size mismatch: metadata {version.get('size')} != downloaded {size}"
            )
        ipa_info = read_ipa_info(temp_path)
        if ipa_info["bundle_id"] != app["bundleIdentifier"]:
            raise RepoError(
                f"bundle ID mismatch: metadata {app['bundleIdentifier']} != IPA {ipa_info['bundle_id']}"
            )
        if ipa_info["version"] != str(version["version"]):
            raise RepoError(
                f"version mismatch: metadata {version['version']} != IPA {ipa_info['version']}"
            )
        if ipa_info["build_version"] != str(version["buildVersion"]):
            raise RepoError(
                f"build mismatch: metadata {version['buildVersion']} != IPA {ipa_info['build_version']}"
            )
        return size
    finally:
        try:
            temp_path.unlink()
        except OSError:
            pass


def cmd_validate(args):
    errors = []
    warnings = []
    base_url = normalize_base_url(
        args.base_url or os.environ.get("REPO_BASE_URL", "")
    )

    config = load_config()
    for key in (
        "name",
        "identifier",
        "subtitle",
        "description",
        "tintColor",
        "icon",
        "header",
        "featuredApps",
        "news",
    ):
        if key not in config:
            errors.append(f"repo.json: missing {key!r}")
    for key in ("icon", "header"):
        value = config.get(key)
        if isinstance(value, str) and not is_http_url(value):
            path = ROOT / value
            if not path.is_file():
                errors.append(f"repo.json: missing asset {value!r}")
        elif value:
            errors.append(f"repo.json: {key} must be a local path for this repo")

    apps = find_apps()
    if not apps:
        errors.append("no apps found under apps/*/meta.json")
    seen_slugs = set()
    seen_bundles = set()
    for app in apps:
        slug = app.get("slug")
        if slug in seen_slugs:
            errors.append(f"duplicate slug {slug!r}")
        seen_slugs.add(slug)
        bundle = app.get("bundleIdentifier")
        if bundle in seen_bundles:
            errors.append(f"duplicate bundle ID {bundle!r}")
        seen_bundles.add(bundle)
        validate_meta(app, errors, warnings, require_urls=args.require_urls)

    featured = config.get("featuredApps", [])
    if len(set(featured)) != len(featured):
        errors.append("repo.json: duplicate entries in featuredApps")
    for bundle in featured:
        if bundle not in seen_bundles:
            errors.append(f"repo.json: featuredApps references unknown bundle {bundle!r}")

    for index, item in enumerate(config.get("news", [])):
        for key in ("title", "identifier", "date"):
            if not item.get(key):
                errors.append(f"repo.json: news[{index}] missing {key!r}")
        if not valid_date(item.get("date")):
            errors.append(f"repo.json: news[{index}] has invalid date {item.get('date')!r}")

    # Source JSON -----------------------------------------------------------
    expected_source = None
    try:
        expected_source = build_source(config, sort_apps(apps, config), base_url)
    except RepoError as exc:
        errors.append(str(exc))

    source = None
    if not SOURCE_PATH.exists():
        errors.append("apps.json is missing (run: python3 scripts/repo.py build)")
    else:
        try:
            source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"apps.json is invalid JSON: {exc}")
    if source is not None:
        validate_source_schema(source, errors)
        if expected_source is not None and source != expected_source:
            errors.append(
                "apps.json is out of date with apps/*/meta.json or repo.json "
                "(run: python3 scripts/repo.py build)"
            )

    # Optional network checks ----------------------------------------------
    checked_urls = 0
    verified_ipas = 0
    temp_dir = None
    if args.verify_remote:
        temp_dir = tempfile.TemporaryDirectory(prefix="verify-ipa-")
    try:
        for app in apps:
            for version in app.get("versions", []):
                url = version.get("downloadURL")
                if not is_http_url(url):
                    continue
                label = f"{app.get('slug')} {version.get('version')}"
                if is_placeholder_url(url):
                    # validate_meta already warned (or errored with --require-urls).
                    continue
                if args.check_urls:
                    checked_urls += 1
                    ok, status, size, error = check_url(url)
                    if not ok:
                        errors.append(f"URL check failed for {label}: {error or status} ({url})")
                    elif (
                        size is not None
                        and isinstance(version.get("size"), int)
                        and size != version["size"]
                    ):
                        warnings.append(
                            f"Content-Length {size} != metadata size {version['size']} for {label}"
                        )
                if args.verify_remote and temp_dir is not None:
                    verified_ipas += 1
                    print(f"verifying remote {label} ...", flush=True)
                    try:
                        verify_remote_version(app, version, Path(temp_dir.name))
                    except RepoError as exc:
                        errors.append(f"remote verification failed for {label}: {exc}")
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()

    warnings = unique(warnings)
    for warning in warnings:
        print(f"warning: {warning}")
    if errors:
        for error in unique(errors):
            print(f"error: {error}", file=sys.stderr)
        print(
            f"\nFAILED: {len(unique(errors))} error(s), {len(warnings)} warning(s)",
            file=sys.stderr,
        )
        return 1

    total_versions = sum(len(app.get("versions", [])) for app in apps)
    total_bytes = sum(
        int(version["size"])
        for app in apps
        for version in app.get("versions", [])
        if isinstance(version.get("size"), int)
    )
    placeholders = sum(
        1
        for app in apps
        for version in app.get("versions", [])
        if is_placeholder_url(version.get("downloadURL"))
    )
    print(
        f"OK: {len(apps)} apps, {total_versions} version(s), {human_size(total_bytes)} total"
    )
    print(
        f"  apps.json     valid AltStore/LiveContainer source ({len(source['apps'])} apps)"
    )
    print(
        f"  external URLs {total_versions - placeholders}/{total_versions} set"
        + (f", {placeholders} placeholder(s)" if placeholders else "")
    )
    if args.check_urls:
        print(f"  URL checks    {checked_urls} checked")
    if args.verify_remote:
        print(f"  remote IPAs   {verified_ipas} downloaded and verified")
    return 0


# ---------------------------------------------------------------------------
# Add / update an app from an external IPA URL
# ---------------------------------------------------------------------------


def cmd_add_url(args):
    url = (args.url or "").strip()
    if not is_http_url(url):
        raise RepoError("URL must be a direct http(s) link to an .ipa file")
    if is_placeholder_url(url):
        raise RepoError("that is a placeholder URL; pass the real external IPA URL")

    slug = (args.slug or "").strip()
    if not SLUG_RE.match(slug):
        raise RepoError("--slug must be lowercase letters, digits and dashes")

    meta_path = APPS_DIR / slug / "meta.json"
    existing = load_json(meta_path) if meta_path.exists() else None
    if existing is None:
        missing = [
            flag
            for flag, value in (
                ("--name", args.name),
                ("--subtitle", args.subtitle),
                ("--description", args.description),
            )
            if not value
        ]
        if missing:
            raise RepoError(
                f"slug {slug!r} is new; pass " + ", ".join(missing)
            )
    if args.category is not None and args.category not in CATEGORIES:
        raise RepoError(
            f"invalid category {args.category!r}; choose from {', '.join(CATEGORIES)}"
        )
    if args.tint is not None:
        normalize_tint(args.tint)
    if args.date is not None and not valid_date(args.date):
        raise RepoError(f"--date must be YYYY-MM-DD, got {args.date!r}")
    expected_sha = None
    if args.expected_sha256:
        expected_sha = args.expected_sha256.strip().lower()
        if not SHA_RE.match(expected_sha):
            raise RepoError("--expected-sha256 must be 64 hex characters")

    with tempfile.TemporaryDirectory(prefix="ipa-download-") as tmp:
        ipa_path = Path(tmp) / "download.ipa"
        print(f"downloading {url}", flush=True)
        size, sha = download_url(url, ipa_path, expected_sha)
        ipa_info = read_ipa_info(ipa_path)
        bundle = ipa_info["bundle_id"]
        version = ipa_info["version"]
        build = ipa_info["build_version"]

        if existing and existing.get("bundleIdentifier") != bundle:
            raise RepoError(
                f"bundle ID mismatch: {slug} is {existing.get('bundleIdentifier')}, IPA is {bundle}"
            )

        if existing:
            meta = existing
            for attr, field in (
                ("name", "name"),
                ("developer", "developerName"),
                ("subtitle", "subtitle"),
                ("description", "localizedDescription"),
                ("category", "category"),
            ):
                value = getattr(args, attr)
                if value is not None:
                    meta[field] = value
            if args.tint is not None:
                meta["tintColor"] = normalize_tint(args.tint)
        else:
            meta = {
                "slug": slug,
                "name": args.name,
                "bundleIdentifier": bundle,
                "developerName": args.developer or "Unknown Developer",
                "subtitle": args.subtitle,
                "localizedDescription": args.description,
                "category": args.category or "other",
                "tintColor": normalize_tint(args.tint or "#38BDF8"),
                "icon": "icon.png",
                "appPermissions": {"entitlements": [], "privacy": {}},
                "versions": [],
            }

        if meta.get("category") not in CATEGORIES:
            raise RepoError(
                f"invalid category {meta.get('category')!r}; choose from {', '.join(CATEGORIES)}"
            )
        meta["tintColor"] = normalize_tint(meta["tintColor"])
        meta["icon"] = meta.get("icon") or "icon.png"

        # Icon: keep an existing one unless --icon is passed; extract on first add.
        app_folder = APPS_DIR / slug
        app_folder.mkdir(parents=True, exist_ok=True)
        icon_out = app_folder / meta["icon"]
        if args.icon:
            icon_src = Path(args.icon).expanduser().resolve()
            if not icon_src.is_file():
                raise RepoError(f"icon not found: {icon_src}")
            save_png_icon(icon_src.read_bytes(), icon_out)
        elif not icon_out.exists():
            icon_bytes = find_icon_bytes(ipa_path, ipa_info)
            if not icon_bytes:
                raise RepoError(
                    "could not find an icon inside the IPA; add apps/<slug>/icon.png "
                    "manually or pass --icon on the CLI"
                )
            save_png_icon(icon_bytes, icon_out)

        # Permissions: keep entitlements from the previous version; refresh privacy keys.
        old_permissions = meta.get("appPermissions") or {}
        meta["appPermissions"] = {
            "entitlements": list(old_permissions.get("entitlements", [])),
            "privacy": extract_privacy(ipa_info["info"]),
        }

        old_same = None
        for old in meta.get("versions", []):
            if (
                str(old.get("version")) == version
                and str(old.get("buildVersion")) == build
            ):
                old_same = old
                break

        date = args.date
        if date is None:
            if old_same and valid_date(old_same.get("date")):
                date = old_same["date"]
            else:
                date = dt.date.today().isoformat()

        notes = args.release_notes
        if notes is None and old_same:
            notes = old_same.get("localizedDescription")
        if not notes:
            notes = f"Updated to {version} (build {build})."

        entry = {
            "version": version,
            "buildVersion": build,
            "date": date,
            "minOSVersion": ipa_info["min_os"],
            "localizedDescription": notes,
            "downloadURL": url,
            "size": size,
            "sha256": sha,
        }
        kept = [
            old
            for old in meta.get("versions", [])
            if not (
                str(old.get("version")) == version
                and str(old.get("buildVersion")) == build
            )
            and old.get("downloadURL") != url
        ]
        kept.insert(0, entry)
        kept.sort(key=lambda item: item.get("date", ""), reverse=True)
        meta["versions"] = kept
        write_json(meta_path, meta)

    # Ensure the app is featured in repo.json (append new bundle IDs at the end).
    config = load_config()
    featured = list(config.get("featuredApps", []))
    if bundle not in featured:
        featured.append(bundle)
        config["featuredApps"] = featured
        write_json(CONFIG_PATH, config)

    action = "updated" if existing else "added"
    print(
        f"{action} {meta['name']} {version} ({build}) -> apps/{slug}/meta.json"
    )
    print(f"  url    {url}")
    print(f"  size   {human_size(size)} ({size} bytes)")
    print(f"  sha256 {sha}")
    print(f"  icon   {rel(icon_out)}")
    print("next: python3 scripts/repo.py build && python3 scripts/repo.py validate")
    return 0


def cmd_materialize(_args):
    """Decode optional *.b64 seed assets (apps/**, assets/**) and remove the .b64 files.

    Used by the build workflow so binary PNG icons can be seeded as text when a
    repository is created through a text-only API.
    """
    decoded = 0
    for source_folder in (APPS_DIR, ASSETS_DIR):
        if not source_folder.is_dir():
            continue
        for b64_path in sorted(source_folder.rglob("*.b64")):
            target = b64_path.with_suffix("")
            if not target.exists():
                try:
                    encoded = "".join(b64_path.read_text(encoding="utf-8").split())
                    data = base64.b64decode(encoded, validate=True)
                except Exception as exc:
                    raise RepoError(f"cannot decode {rel(b64_path)}: {exc}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                decoded += 1
                print(f"decoded {rel(b64_path)} -> {rel(target)}")
            b64_path.unlink()
    print(f"materialized {decoded} asset(s)")
    return 0


# ---------------------------------------------------------------------------
# Link checks + info
# ---------------------------------------------------------------------------


def cmd_check_urls(_args):
    config = load_config()
    apps = sort_apps(find_apps(), config)
    errors = 0
    checked = 0
    placeholders = 0
    for app in apps:
        for version in app.get("versions", []):
            label = f"{app.get('slug')} {version.get('version')}"
            url = version.get("downloadURL", "")
            if not is_http_url(url):
                print(f"FAIL {label}: invalid URL {url!r}")
                errors += 1
                continue
            if is_placeholder_url(url):
                print(f"WARN {label}: placeholder URL ({url})")
                placeholders += 1
                continue
            checked += 1
            ok, status, size, error = check_url(url)
            if ok:
                extra = ""
                if (
                    size is not None
                    and isinstance(version.get("size"), int)
                    and size != version["size"]
                ):
                    extra = (
                        f"  (Content-Length {human_size(size)} != metadata "
                        f"{human_size(version['size'])})"
                    )
                print(f"OK   {label}: HTTP {status}{extra}  {url}")
            else:
                print(f"FAIL {label}: {error or ('HTTP ' + str(status))}  {url}")
                errors += 1
    print(
        f"\n{checked} URL(s) reachable, {errors} failure(s), "
        f"{placeholders} placeholder(s) skipped"
    )
    return 1 if errors else 0


def cmd_info(_args):
    config = load_config()
    apps = sort_apps(find_apps(), config)
    total = 0
    print(f"{config['name']} ({config['identifier']})")
    print(f"{len(apps)} apps")
    for app in apps:
        latest = app["versions"][0]
        total += int(latest["size"])
        url = latest["downloadURL"]
        state = "placeholder" if is_placeholder_url(url) else url_host(url)
        print(
            f"  {app['name']:<34} {latest['version']:<12} "
            f"iOS {latest.get('minOSVersion', '?'):<5} {human_size(int(latest['size'])):>9}  "
            f"{len(app['versions'])} version(s)  [{state}]"
        )
    print(f"total latest-version size: {human_size(total)}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="repo.py",
        description="Generate and validate an AltStore-format JSON source for LiveContainer. IPAs stay on external hosts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser(
        "add-url", help="download an IPA from an external URL, verify it, and add/update an app"
    )
    add.add_argument("url", help="direct external URL to the patched .ipa")
    add.add_argument("--slug", required=True, help="lowercase app folder, e.g. duolingo")
    add.add_argument("--name", help="display name (required for a new app)")
    add.add_argument("--developer", help="developer name (new apps; optional override)")
    add.add_argument("--subtitle", help="short subtitle (required for a new app)")
    add.add_argument("--description", help="full description (required for a new app)")
    add.add_argument("--category", choices=CATEGORIES)
    add.add_argument("--tint", help="hex tint color, e.g. '#58CC02'")
    add.add_argument("--release-notes", help="localizedDescription for this version")
    add.add_argument("--date", help="version date YYYY-MM-DD (default: today or existing date)")
    add.add_argument("--icon", help="PNG/JPG icon override (local CLI only)")
    add.add_argument(
        "--expected-sha256",
        help="optional expected SHA-256 of the external IPA; abort on mismatch",
    )
    add.set_defaults(func=cmd_add_url)

    build = sub.add_parser("build", help="regenerate apps.json from metadata")
    build.add_argument(
        "--base-url",
        help="optional absolute base URL for icon/header URLs (default: keep URLs relative)",
    )
    build.add_argument("--check", action="store_true", help="fail if apps.json is out of date")
    build.set_defaults(func=cmd_build)

    validate = sub.add_parser(
        "validate", help="validate metadata, apps.json and optionally external URLs/IPAs"
    )
    validate.add_argument("--base-url", help="base URL used when apps.json was built")
    validate.add_argument(
        "--check-urls", action="store_true", help="HEAD/ranged-GET check every external URL"
    )
    validate.add_argument(
        "--verify-remote",
        action="store_true",
        help="download every external IPA and verify size, sha256 and Info.plist",
    )
    validate.add_argument(
        "--require-urls",
        action="store_true",
        help="treat placeholder downloadURLs as errors",
    )
    validate.set_defaults(func=cmd_validate)

    materialize = sub.add_parser(
        "materialize",
        help="decode optional *.b64 seed assets under apps/ and assets/, then remove the .b64 files",
    )
    materialize.set_defaults(func=cmd_materialize)

    check = sub.add_parser(
        "check-urls", help="check external IPA links (HEAD with ranged GET fallback)"
    )
    check.set_defaults(func=cmd_check_urls)

    info = sub.add_parser("info", help="print a short summary")
    info.set_defaults(func=cmd_info)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
    except RepoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    sys.exit(main())
