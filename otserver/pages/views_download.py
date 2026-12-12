import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path

from django.http import FileResponse, Http404, HttpResponse, StreamingHttpResponse
from django.shortcuts import render

# The packed client (an .exe with its data appended, see tools/pack_client.sh). Kept out of
# the repository; Apache serves /downloads/ straight from this folder when its Alias is
# configured, otherwise the download_file view below serves the same URL.
DOWNLOAD_DIR = Path("/var/www/html/client_downloads")
CLIENT_FILE = "BestserverRetro.exe"        # OpenGL: the normal one
CLIENT_FILE_DX = "BestserverRetroDX.exe"   # DirectX (ANGLE): for machines where OpenGL misbehaves
LAUNCHER_FILE = "BestserverRetroLauncher.exe"  # small program that installs/updates/starts the client
DOWNLOADABLE = (CLIENT_FILE, CLIENT_FILE_DX, LAUNCHER_FILE)

_sha_memo = {}


def _sha256(path, stat):
    key = (stat.st_mtime_ns, stat.st_size)
    hit = _sha_memo.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    _sha_memo[str(path)] = (key, digest.hexdigest())
    return digest.hexdigest()


def client_info(filename=CLIENT_FILE):
    path = DOWNLOAD_DIR / filename
    if not path.is_file():
        return None
    st = path.stat()
    return {
        "filename": filename,
        "size_mb": round(st.st_size / (1024 * 1024), 1),
        "updated": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
        "sha256": _sha256(path, st),
    }


_count_memo = {}


def _packed_file_count(path, stat):
    """How many files the client unpacks on its first run (the launcher shows progress with it)."""
    key = (stat.st_mtime_ns, stat.st_size)
    hit = _count_memo.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            count = sum(1 for i in z.infolist() if not i.filename.endswith("/"))
    except zipfile.BadZipFile:
        count = 0
    _count_memo[str(path)] = (key, count)
    return count


def latest_json(request):
    """What the launcher reads: current file, size and SHA-256 of the launcher and both clients."""
    def entry(filename, with_count=False):
        path = DOWNLOAD_DIR / filename
        if not path.is_file():
            return None
        st = path.stat()
        info = {"file": filename, "size": st.st_size, "sha256": _sha256(path, st)}
        if with_count:
            info["files"] = _packed_file_count(path, st)
        return info

    from django.http import JsonResponse
    response = JsonResponse({
        "launcher": entry(LAUNCHER_FILE),
        "clients": {"gl": entry(CLIENT_FILE, True), "dx": entry(CLIENT_FILE_DX, True)},
        "base": request.build_absolute_uri("/").rstrip("/"),
    })
    response["Cache-Control"] = "no-cache"
    return response


def download_page(request):
    return render(request, "pages/download.html", {"client": client_info(CLIENT_FILE), "client_dx": client_info(CLIENT_FILE_DX),
                                                   "launcher": client_info(LAUNCHER_FILE)})


def _range_stream(path, start, end, chunk=1024 * 1024):
    with open(path, "rb") as fh:
        fh.seek(start)
        left = end - start + 1
        while left > 0:
            data = fh.read(min(chunk, left))
            if not data:
                break
            left -= len(data)
            yield data


def download_file(request, filename):
    # Only the client file, nothing else in the folder.
    if filename not in DOWNLOADABLE:
        raise Http404
    path = DOWNLOAD_DIR / filename
    if not path.is_file():
        raise Http404
    size = path.stat().st_size

    # Resumable downloads: a big file over a slow connection should not start over.
    header = request.META.get("HTTP_RANGE", "")
    if header.startswith("bytes=") and "," not in header:
        first, _, last = header[6:].partition("-")
        try:
            start = int(first) if first else size - int(last)
            end = int(last) if first and last else size - 1
        except ValueError:
            start, end = 0, size - 1
        if 0 <= start <= end < size:
            response = StreamingHttpResponse(_range_stream(path, start, end), status=206,
                                             content_type="application/octet-stream")
            response["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
            response["Content-Length"] = str(end - start + 1)
            response["Accept-Ranges"] = "bytes"
            response["Content-Disposition"] = 'attachment; filename="%s"' % filename
            return response
        response = HttpResponse(status=416)
        response["Content-Range"] = "bytes */%d" % size
        return response

    response = FileResponse(open(path, "rb"), as_attachment=True, filename=filename,
                            content_type="application/octet-stream")
    response["Accept-Ranges"] = "bytes"
    return response
