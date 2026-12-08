import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import updater

CHUNK = 1024 * 1024
EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v", ".3gp"}
PROCESSOR = Path(__file__).with_name("uniqualizer-4.py").resolve()


def write_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    temp.replace(path)


def processing_error(job, error):
    if isinstance(error, subprocess.CalledProcessError):
        if error.stderr:
            return error.stderr.decode("utf-8", errors="replace").strip()[-1800:] or str(error)
        log_path = job / "processor.log"
        try:
            with log_path.open("rb") as log:
                log.seek(max(0, log_path.stat().st_size - 8192))
                lines = log.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            return str(error)
        for index, line in enumerate(lines):
            if line.lstrip().startswith("[ERROR]"):
                details = [line.strip()]
                for next_line in lines[index + 1:]:
                    if not next_line.strip() or next_line.startswith(("[Summary]", "[Failed files]")):
                        break
                    details.append(next_line.strip())
                return "\n".join(details)[-1800:]
    if isinstance(error, subprocess.TimeoutExpired):
        return "Превышено время ожидания обработки или проверки видео."
    return str(error)


def process(job, encoder):
    state = job / "state.json"
    write_json(state, {"status": "processing"})
    try:
        clips = job / "clips"
        if clips.exists():
            shutil.rmtree(clips)
        with (job / "processor.log").open("wb") as log:
            subprocess.run(
                [sys.executable, "-X", "utf8", str(PROCESSOR), "--input", "input", "--keep-source",
                 "--encoder", encoder, "--no-report"],
                cwd=job, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=14400,
            )
        output, = clips.glob("*.mp4")
        probe = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(output)],
            timeout=60, stderr=subprocess.PIPE,
        )
        if probe.strip() != b"video":
            raise ValueError("No video stream")
        with output.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        write_json(state, {"status": "ready", "name": output.name,
                           "size": output.stat().st_size, "sha256": digest})
    except Exception as error:
        print(f"{job.name}: {error}", flush=True)
        write_json(state, {"status": "failed",
                           "error": f"{processing_error(job, error)}\nЗадача: {job.name}"})


def worker(root, wake, encoder):
    while True:
        wake.wait(2)
        wake.clear()
        for state in sorted(root.glob("*/state.json"), key=lambda p: p.stat().st_mtime):
            if json.loads(state.read_text(encoding="utf-8"))["status"] in {"queued", "processing"}:
                process(state.parent, encoder)


def auto_update(server):
    while True:
        try:
            release = updater.check("server")
            if release:
                print(f"Update {release.name} downloaded. Waiting for the queue to finish.", flush=True)
                while True:
                    with server.upload_lock:
                        busy = server.uploading or any(
                            json.loads(path.read_text(encoding="utf-8"))["status"] in {"queued", "processing"}
                            for path in server.root.glob("*/state.json")
                        )
                        if not busy:
                            server.accepting_uploads = False
                            server.restart_for_update = True
                            break
                    time.sleep(10)
                server.shutdown()
                return
        except Exception as error:
            print(f"Update check failed: {error}", flush=True)
        time.sleep(6 * 60 * 60)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def reply(self, code, data):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def authorize(self):
        expected = ("Bearer " + self.server.token).encode()
        supplied = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, expected):
            self.reply(401, {"error": "Неверный ключ доступа"})
            return False
        return True

    def do_GET(self):
        if not self.authorize():
            return
        if self.path == "/v1/health":
            self.reply(200, {"version": 1})
            return
        route = re.fullmatch(r"/v1/jobs/([0-9a-f]{32})(/result)?", self.path)
        if not route:
            self.reply(404, {})
            return
        job = self.server.root / route[1]
        try:
            data = json.loads((job / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.reply(404, {})
            return
        if not route[2]:
            self.reply(200, data)
        elif data["status"] != "ready":
            self.reply(409, data)
        else:
            with (job / "clips" / data["name"]).open("rb") as stream:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(data["size"]))
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile, CHUNK)

    def do_PUT(self):
        if not self.authorize():
            return
        route = re.fullmatch(r"/v1/jobs/([0-9a-f]{32})", self.path)
        if not route:
            self.reply(404, {})
            return
        extension = self.headers.get("X-Video-Extension", "").lower()
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if extension not in EXTENSIONS or size <= 0:
            self.reply(400, {"error": "Некорректный формат или размер видео"})
            return
        if size > self.server.max_bytes:
            self.reply(413, {"error": "Файл превышает лимит сервера"})
            return
        job = self.server.root / route[1]
        with self.server.upload_lock:
            if not self.server.accepting_uploads:
                self.reply(503, {"error": "Сервер перезапускается для обновления"})
                return
            if route[1] in self.server.uploading:
                self.reply(409, {"error": "Загрузка уже идёт"})
                return
            if (job / "state.json").is_file():
                self.reply(200, {"id": route[1]})
                return
            self.server.uploading.add(route[1])
        temp = job / "upload.part"
        try:
            (job / "input").mkdir(parents=True, exist_ok=True)
            self.connection.settimeout(120)
            with temp.open("wb") as stream:
                remaining = size
                while remaining:
                    chunk = self.rfile.read(min(remaining, CHUNK))
                    if not chunk:
                        raise OSError("Upload interrupted")
                    stream.write(chunk)
                    remaining -= len(chunk)
            temp.replace(job / "input" / ("video" + extension))
            write_json(job / "state.json", {"status": "queued"})
            self.server.wake.set()
        except OSError as error:
            print(f"{job.name}: {error}", flush=True)
            temp.unlink(missing_ok=True)
            try:
                self.reply(500, {"error": "Не удалось сохранить загрузку"})
            except OSError:
                pass
            return
        finally:
            with self.server.upload_lock:
                self.server.uploading.remove(route[1])
        self.reply(201, {"id": route[1]})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", type=Path, default=PROCESSOR.parent / "data")
    parser.add_argument("--max-mib", type=int, default=4096)
    parser.add_argument("--encoder", choices=["h264_nvenc", "libx264"], default="h264_nvenc")
    parser.add_argument("--startup-log", type=Path)
    args = parser.parse_args()
    if args.startup_log:
        log = args.startup_log.open("w", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    token = os.environ.get("UNIQUALIZER_TOKEN")
    if not token or not token.isascii():
        parser.error("Set UNIQUALIZER_TOKEN to a shared ASCII token")
    if not all(shutil.which(binary) for binary in ("ffmpeg", "ffprobe")):
        parser.error("ffmpeg and ffprobe must be on PATH")
    root = args.data.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.root = root
        server.token = token
        server.max_bytes = args.max_mib * 1024 * 1024
        server.upload_lock = threading.Lock()
        server.uploading = set()
        server.accepting_uploads = True
        server.restart_for_update = False
        server.wake = threading.Event()
        threading.Thread(target=worker, args=(root, server.wake, args.encoder), daemon=True).start()
        if os.environ.get("LAN_UNIQUALIZER_LAUNCHER"):
            threading.Thread(target=auto_update, args=(server,), daemon=True).start()
        print(f"Listening on http://{args.host}:{args.port}", flush=True)
        server.serve_forever()
        return updater.RESTART if server.restart_for_update else 0


if __name__ == "__main__":
    sys.exit(main())
