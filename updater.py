import io
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SETTINGS = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LAN Uniqualizer Updates"
API = "https://api.github.com/repos/Kletka505/lan-uniqualizer"
FILES = {
    "client": ("VERSION", "updater.py", "client/client.py"),
    "server": ("VERSION", "updater.py", "start.ps1", "server/server.py", "server/uniqualizer-4.py"),
}
RESTART = 75


def version(text):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", text.strip()):
        raise ValueError("Некорректный номер версии")
    return tuple(map(int, text.strip().split(".")))


def current(root):
    return version((root / "VERSION").read_text(encoding="ascii"))


def fetch(path, limit, accept="application/vnd.github+json"):
    request = urllib.request.Request(API + path, headers={
        "Accept": accept, "User-Agent": "LAN-Uniqualizer",
    })
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        if error.code in {401, 404}:
            raise RuntimeError("Версия обновления недоступна на GitHub.") from error
        raise
    if len(data) > limit:
        raise ValueError("Обновление превышает допустимый размер")
    return data


def install_archive(component, archive, expected_version):
    target = SETTINGS / component
    target.mkdir(parents=True, exist_ok=True)
    destination = target / ".".join(map(str, expected_version))
    if destination.is_dir() and all((destination / name).is_file() for name in FILES[component]):
        return destination
    with tempfile.TemporaryDirectory(dir=target) as scratch:
        staging = Path(scratch) / "app"
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            files = {info.filename.partition("/")[2]: info for info in package.infolist()}
            for relative in FILES[component]:
                info = files[relative]
                if info.file_size > 2 * 1024 * 1024:
                    raise ValueError(f"Файл обновления слишком большой: {relative}")
                path = staging / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                data = package.read(info)
                if path.suffix == ".py":
                    compile(data, relative, "exec")
                path.write_bytes(data)
        if current(staging) != expected_version:
            raise ValueError("Версия архива не совпала с версией на GitHub")
        if destination.is_dir():
            # A previous updater may already have cached this version without its launcher.
            for name in FILES[component]:
                path = destination / name
                if not path.is_file():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    (staging / name).replace(path)
        else:
            try:
                staging.rename(destination)
            except OSError:
                if not destination.is_dir():
                    raise
    return destination


def selected(component, base):
    candidates = [(current(base), base)]
    for path in (SETTINGS / component).glob("*"):
        if path.is_dir() and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", path.name):
            try:
                if all((path / name).is_file() for name in FILES[component]):
                    candidates.append((current(path), path))
            except (OSError, ValueError):
                continue
    return max(candidates, key=lambda candidate: candidate[0])[1]


def check(component):
    commits = json.loads(fetch("/commits?per_page=1", 256 * 1024))
    sha = commits[0]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("GitHub вернул некорректный идентификатор версии")
    latest = version(fetch(f"/contents/VERSION?ref={sha}", 128, "application/vnd.github.raw+json").decode("ascii"))
    if latest <= current(ROOT):
        return None
    destination = SETTINGS / component / ".".join(map(str, latest))
    if destination.is_dir() and all((destination / file).is_file() for file in FILES[component]):
        if current(destination) == latest:
            return destination
    return install_archive(component, fetch("/zipball/" + sha, 8 * 1024 * 1024), latest)


def launcher():
    return Path(os.environ.get("LAN_UNIQUALIZER_LAUNCHER", str(ROOT / "updater.py")))


def main():
    component, *args = sys.argv[1:]
    os.environ["LAN_UNIQUALIZER_LAUNCHER"] = str(Path(__file__).resolve())
    while True:
        runtime = selected(component, ROOT)
        entry = runtime / component / (component + ".py")
        code = subprocess.call([sys.executable, str(entry), *args])
        if os.environ.get("LAN_UNIQUALIZER_SCHEDULED_RESTART") == "1":
            return code
        if component != "server" or code != RESTART or selected(component, ROOT) == runtime:
            return code


if __name__ == "__main__":
    sys.exit(main())
