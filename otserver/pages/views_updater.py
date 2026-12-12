import json
import os
import zlib
from pathlib import Path

from django.core.cache import cache
from django.http import JsonResponse, Http404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.static import serve as static_serve

# The client distribution (init.lua, data/, modules/, mods/, layouts/) that used to be
# served by the old MyAAC PHP site's api/updater.php. Apache now routes everything under
# retrowarot.com to this Django app, so that PHP endpoint is unreachable - this view
# replaces it, reading the same files directly off disk.
FILES_DIR = "/var/www/html/api"
FILES_AND_DIRS = ("init.lua", "config.ini", "data", "modules", "mods", "layouts")
CHECKSUM_CACHE_KEY = "updater_checksums_v1"
CHECKSUM_CACHE_TTL = 60  # seconds, matches the old PHP script's cache interval

# platform (from the client's Updater.check() call) -> executable filename.
# None of these currently exist in FILES_DIR, so binary self-update is a no-op today,
# same as it was under the old PHP script.
BINARIES = {
    "WIN32-WGL": "Retrowar_gl.exe",
    "WIN32-EGL": "Retrowar_dx.exe",
    "WIN32-WGL-GCC": "Retrowar_gcc_gl.exe",
    "WIN32-EGL-GCC": "Retrowar_gcc_dx.exe",
    "X11-GLX": "Retrowar_linux",
    "X11-EGL": "Retrowar_linux",
    "ANDROID-EGL": "",
    "ANDROID64-EGL": "",
}


# Big files (Tibia.spr is ~45 MB) must not be re-read every time the manifest cache
# expires: remember each file's checksum until its size or modification time changes.
_crc_memo = {}


def _file_crc(path):
    st = path.stat()
    key = str(path)
    hit = _crc_memo.get(key)
    if hit and hit[0] == (st.st_mtime_ns, st.st_size):
        return hit[1]
    crc = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            crc = zlib.crc32(chunk, crc)
    # The client writes its own CRC32 in lower-case hex WITHOUT leading zeros ("1776ac8"),
    # so the manifest must too, or every file whose checksum starts with 0 looks corrupt.
    value = format(crc & 0xFFFFFFFF, "x")
    _crc_memo[key] = ((st.st_mtime_ns, st.st_size), value)
    return value


def _is_client_file(rel_parts):
    # Never offer editor backups (e.g. Tibia.spr.bak_2026...) or dotfiles to players.
    name = rel_parts[-1]
    return not name.startswith(".") and ".bak" not in name


def _build_checksums():
    root = Path(FILES_DIR)
    checksums = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel_path = path.relative_to(root)
        if not _is_client_file(rel_path.parts):
            continue
        rel = "/" + str(rel_path).replace(os.sep, "/")
        checksums[rel] = _file_crc(path)
    return checksums


def _get_checksums():
    checksums = cache.get(CHECKSUM_CACHE_KEY)
    if checksums is None:
        checksums = _build_checksums()
        cache.set(CHECKSUM_CACHE_KEY, checksums, CHECKSUM_CACHE_TTL)
    return checksums


def _manifest_response(request, files_url):
    try:
        data = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        data = {}

    platform = data.get("platform") or ""
    binary_name = BINARIES.get(platform, "")

    result = {"url": files_url, "files": {}, "keepFiles": False}
    for path, checksum in _get_checksums().items():
        base = path.lstrip("/").split("/", 1)[0]
        if base in FILES_AND_DIRS:
            result["files"][path] = checksum
        if binary_name and base == binary_name:
            result["binary"] = {"file": path, "checksum": checksum}

    return JsonResponse(result)


@csrf_exempt
@require_POST
def updater_manifest(request):
    files_url = request.build_absolute_uri("/updater/files")
    return _manifest_response(request, files_url)


@csrf_exempt
@require_POST
def updater_manifest_legacy(request):
    # Kept so clients still configured with the old MyAAC-era Services.updater URL
    # (https://retrowarot.com/api/updater.php) keep working without a client-side change.
    files_url = request.build_absolute_uri("/api")
    return _manifest_response(request, files_url)


def updater_files(request, path):
    # This directory still has the old MyAAC PHP scripts sitting in it (status.php,
    # botlogin.php, updater.php); make sure we only ever serve real client assets.
    top_level = path.lstrip("/").split("/", 1)[0]
    if top_level not in FILES_AND_DIRS:
        raise Http404
    if not _is_client_file(Path(path).parts or ("",)):
        raise Http404
    return static_serve(request, path, document_root=FILES_DIR)
