import argparse
import errno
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
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import updater

CHUNK = 1024 * 1024
MAX_WORKERS = 8
EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v", ".3gp"}
PROCESSOR = Path(__file__).with_name("uniqualizer-4.py").resolve()


def write_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    retry_locked(lambda: temp.replace(path))


def sharing_violation(error):
    code = getattr(error, "winerror", None)
    # Windows' CRT open() can reduce a sharing violation to errno EACCES.
    return code in {32, 33} or (os.name == "nt" and code is None and error.errno == errno.EACCES)


def retry_locked(action):
    for delay in (0.1, 0.25, 0.5, 1, 2):
        try:
            return action()
        except OSError as error:
            if not sharing_violation(error):
                raise
            time.sleep(delay)
    return action()


@contextmanager
def lock_data(root):
    # Hold this handle for the server lifetime, including startup cleanup.
    with (root / ".server.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError(f"LAN Uniqualizer is already using this data directory: {root}") from error
        yield


def probe_nvenc(sessions=1, resolution="640x360"):
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi",
        "-i", f"color=s={resolution}:r=30:d=0.2,format=yuv420p",
    ]
    for _ in range(sessions):
        command += ["-map", "0:v:0", "-c:v", "h264_nvenc", "-preset", "p5", "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=20)
    if result.returncode == 0:
        return ""
    return next((line.strip() for line in result.stderr.splitlines() if line.strip()),
                f"FFmpeg exit code {result.returncode}")


def encoder_settings(requested, workers):
    encoder = requested
    diagnostic = ""
    if requested == "auto":
        try:
            diagnostic = probe_nvenc()
        except (OSError, subprocess.TimeoutExpired) as error:
            diagnostic = str(error)
        encoder = "libx264" if diagnostic else "h264_nvenc"
    if workers is None and encoder == "h264_nvenc":
        try:
            return encoder, 1 if probe_nvenc(2) else 2, diagnostic
        except (OSError, subprocess.TimeoutExpired):
            pass
    return encoder, workers if workers is not None else 1, diagnostic


def parallelism_status(server):
    return {
        "workers": server.workers,
        "worker_cap": server.nvenc_limit or server.worker_cap,
        "tuning_workers": server.tuning_workers,
        "parallelism_note": server.parallelism_note,
    }


def tune_nvenc(server, requested):
    with server.processing_done:
        server.processing_done.wait_for(lambda: not server.processing)
        low = server.verified_workers
    high = requested
    reason = ""
    try:
        if error := probe_nvenc(requested, resolution="1080x1920"):
            reason = error
            high = requested - 1
            while low < high:
                trial = (low + high + 1) // 2
                if probe_nvenc(trial, resolution="1080x1920"):
                    high = trial - 1
                else:
                    low = trial
        else:
            low = requested
    except (OSError, subprocess.TimeoutExpired) as error:
        reason = str(error)
    with server.upload_lock:
        server.workers = server.verified_workers = low
        if reason:
            server.nvenc_limit = low
            server.parallelism_note = f"NVENC подтвердил {low} параллельных задач. {reason}"
        server.tuning_workers = None
        server.wake.set()


def processing_error(log, error):
    if isinstance(error, subprocess.CalledProcessError):
        if error.stderr:
            return error.stderr.decode("utf-8", errors="replace").strip()[-1800:] or str(error)
        log.seek(max(0, log.seek(0, os.SEEK_END) - 8192))
        lines = log.read().decode("utf-8", errors="replace").splitlines()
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
    return str(error)[-1800:]


def remove_path(path):
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def cleanup(job, status):
    for name in ("input", "upload.part", "processor.log", "uniqualizer_v4_report.csv"):
        remove_path(job / name)
    if status in {"failed", "delivered"}:
        remove_path(job / "clips")
    if status == "delivered":
        (job / "state.json").unlink(missing_ok=True)
        job.rmdir()


def process(job, encoder):
    clips = job / "clips"
    with tempfile.TemporaryFile(mode="w+b") as log:
        try:
            retry_locked(lambda: remove_path(clips))
            subprocess.run(
                [sys.executable, "-X", "utf8", str(PROCESSOR), "--input", "input", "--keep-source",
                 "--encoder", encoder, "--no-report"],
                cwd=job, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=14400,
            )
            output, = clips.glob("*.mp4")
            def inspect_output():
                # The processor verifies the video stream and generated metadata before exiting.
                with output.open("rb") as stream:
                    return hashlib.file_digest(stream, "sha256").hexdigest(), output.stat().st_size

            digest, size = retry_locked(inspect_output)
            return {"status": "ready", "name": output.name,
                    "size": size, "sha256": digest}
        except Exception as error:
            detail = processing_error(log, error)
            logging.error("Job %s: %s", job.name, " ".join(detail.split())[-400:])
            return {"status": "failed", "error": f"{detail}\nЗадача: {job.name}"}


def read_state(job):
    try:
        return json.loads((job / "state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def startup_cleanup(root):
    # Only clean directories created by the upload API, before accepting requests.
    for job in root.iterdir():
        if not re.fullmatch(r"[0-9a-f]{32}", job.name) or job.is_symlink() or job.is_junction() or not job.is_dir():
            continue
        try:
            status = read_state(job).get("status")
            if status is None:
                shutil.rmtree(job)
            elif status in {"ready", "failed", "delivered"}:
                cleanup(job, status)
        except (OSError, ValueError) as error:
            logging.error("Cleanup %s: %s", job.name, error)


def worker(server, encoder):
    next_cleanup = time.monotonic() + 60
    while True:
        server.wake.wait(2)
        server.wake.clear()
        with server.upload_lock:
            states = sorted(server.root.glob("*/state.json"), key=lambda path: path.stat().st_mtime)
        sweep = time.monotonic() >= next_cleanup
        if sweep:
            next_cleanup = time.monotonic() + 60
        for state in states:
            try:
                with server.upload_lock:
                    if state.parent.name in server.processing:
                        continue
                    status = read_state(state.parent).get("status")
                    if status == "delivered" and server.downloads.get(state.parent.name):
                        continue
                    if status == "delivered" or (sweep and status in {"ready", "failed"}):
                        cleanup(state.parent, status)
                    if status not in {"queued", "processing"}:
                        continue
                    if server.tuning_workers is not None or len(server.processing) >= server.workers:
                        continue
                    write_json(state, {"status": "processing"})
                    server.processing.add(state.parent.name)
                try:
                    result = process(state.parent, encoder)
                    with server.upload_lock:
                        write_json(state, result)
                        cleanup(state.parent, result["status"])
                finally:
                    with server.processing_done:
                        server.processing.remove(state.parent.name)
                        server.processing_done.notify_all()
                        server.wake.set()
            except (OSError, ValueError) as error:
                if not sharing_violation(error):
                    logging.error("Job %s: %s", state.parent.name, error)


def auto_update(server):
    while True:
        server.update_wake.clear()
        try:
            release = updater.check("server")
            server.update_error = ""
            server.update_checked = True
            if release:
                print(f"Update {release.name} downloaded. Waiting for the queue to finish.", flush=True)
                while True:
                    with server.upload_lock:
                        busy = server.uploading or server.downloads or server.processing or server.tuning_workers or any(
                            read_state(path.parent).get("status") in {"queued", "processing"}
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
            server.update_error = str(error)
            server.update_checked = True
            logging.error("Update check failed: %s", error)
        server.update_wake.wait(6 * 60 * 60)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format, *args):
        pass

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
            with self.server.upload_lock:
                parallelism = parallelism_status(self.server)
            self.reply(200, {"version": 1, "result_ack": True,
                             "server_version": ".".join(map(str, updater.current(updater.ROOT))),
                             "encoder": self.server.encoder, "parallelism_control": True,
                             **parallelism,
                             "encoder_diagnostic": self.server.encoder_diagnostic,
                             "updates_enabled": self.server.updates_enabled,
                             "update_checked": self.server.update_checked,
                             "update_error": self.server.update_error})
            return
        route = re.fullmatch(r"/v1/jobs/([0-9a-f]{32})(/result)?", self.path)
        if not route:
            self.reply(404, {})
            return
        job = self.server.root / route[1]
        with self.server.upload_lock:
            data = read_state(job)
        if not data or data["status"] == "delivered":
            self.reply(404, {})
            return
        if not route[2]:
            self.reply(200, data)
        elif data["status"] != "ready":
            self.reply(409, data)
        else:
            with self.server.upload_lock:
                if read_state(job).get("status") != "ready":
                    self.reply(404, {})
                    return
                self.server.downloads[job.name] = self.server.downloads.get(job.name, 0) + 1
            try:
                try:
                    stream = retry_locked(lambda: (job / "clips" / data["name"]).open("rb"))
                except OSError as error:
                    if not sharing_violation(error):
                        raise
                    self.reply(503, {"error": "Готовый MP4 временно недоступен. Повторите скачивание."})
                    return
                with stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(data["size"]))
                    self.end_headers()
                    shutil.copyfileobj(stream, self.wfile, CHUNK)
            finally:
                with self.server.upload_lock:
                    self.server.downloads[job.name] -= 1
                    if not self.server.downloads[job.name]:
                        del self.server.downloads[job.name]
                    self.server.wake.set()

    def do_DELETE(self):
        if not self.authorize():
            return
        route = re.fullmatch(r"/v1/jobs/([0-9a-f]{32})/result", self.path)
        if not route:
            self.reply(404, {})
            return
        job = self.server.root / route[1]
        with self.server.upload_lock:
            status = read_state(job).get("status")
            if status == "ready":
                write_json(job / "state.json", {"status": "delivered"})
                self.server.wake.set()
        if status not in {None, "ready", "delivered"}:
            self.reply(409, {})
            return
        self.reply(200, {"confirmed": True})

    def do_PUT(self):
        if not self.authorize():
            return
        if self.path == "/v1/update":
            if not self.server.updates_enabled:
                self.reply(409, {"error": "Сервер запущен без автообновлений"})
                return
            self.server.update_wake.set()
            self.reply(202, {"accepted": True})
            return
        if self.path == "/v1/parallelism":
            self.set_parallelism()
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
            logging.error("Upload %s: %s", job.name, error)
            with self.server.upload_lock:
                if not read_state(job):
                    remove_path(job)
            try:
                self.reply(500, {"error": "Не удалось сохранить загрузку"})
            except OSError:
                pass
            return
        finally:
            with self.server.upload_lock:
                self.server.uploading.remove(route[1])
        self.reply(201, {"id": route[1]})

    def set_parallelism(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 128:
                raise ValueError
            self.connection.settimeout(15)
            requested = json.loads(self.rfile.read(size))["workers"]
            if type(requested) is not int or requested not in range(1, MAX_WORKERS + 1):
                raise ValueError
        except (ValueError, KeyError, TypeError, OSError):
            self.reply(400, {"error": "Укажите от 1 до 8 параллельных задач"})
            return
        code = 200
        with self.server.upload_lock:
            target = min(requested, self.server.worker_cap, self.server.nvenc_limit or MAX_WORKERS)
            if not self.server.accepting_uploads:
                code, data = 503, {"error": "Сервер перезапускается для обновления"}
            elif self.server.tuning_workers not in (None, target) and target > self.server.workers:
                code, data = 409, {"error": "Сервер уже проверяет другой лимит NVENC"}
            else:
                if self.server.tuning_workers is None and target > self.server.workers:
                    if target > self.server.verified_workers:
                        self.server.tuning_workers = target
                        self.server.parallelism_note = ""
                        threading.Thread(target=tune_nvenc, args=(self.server, target), daemon=True).start()
                    else:
                        self.server.workers = target
                        self.server.wake.set()
                data = parallelism_status(self.server)
        self.reply(code, data)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        error = sys.exception()
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            logging.error("Connection %s: %s", client_address[0], error)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", type=Path, default=PROCESSOR.parent / "data")
    parser.add_argument("--max-mib", type=int, default=4096)
    parser.add_argument("--encoder", choices=["auto", "h264_nvenc", "libx264"], default="auto")
    parser.add_argument("--workers", type=int, choices=range(1, MAX_WORKERS + 1),
                        default=os.environ.get("UNIQUALIZER_WORKERS"))
    parser.add_argument("--startup-log", type=Path)
    parser.add_argument("--check-encoder", action="store_true")
    args = parser.parse_args()
    if args.workers is not None and args.workers not in range(1, MAX_WORKERS + 1):
        parser.error("UNIQUALIZER_WORKERS must be between 1 and 8")
    if not all(shutil.which(binary) for binary in ("ffmpeg", "ffprobe")):
        parser.error("ffmpeg and ffprobe must be on PATH")
    if args.check_encoder:
        encoder, workers, diagnostic = encoder_settings(args.encoder, args.workers)
        print(f"Encoder: {encoder} | Parallel jobs: {workers}")
        if diagnostic:
            print(f"NVENC unavailable: {diagnostic}")
        return 0
    handlers = None
    if args.startup_log:
        args.startup_log.write_text("", encoding="utf-8")
        handlers = [RotatingFileHandler(args.startup_log, maxBytes=128 * 1024, backupCount=1, encoding="utf-8")]
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(message)s", handlers=handlers)
    token = os.environ.get("UNIQUALIZER_TOKEN")
    if not token or not token.isascii():
        parser.error("Set UNIQUALIZER_TOKEN to a shared ASCII token")
    root = args.data.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with lock_data(root), Server((args.host, args.port), Handler) as server:
        encoder, workers, diagnostic = encoder_settings(args.encoder, args.workers)
        if diagnostic:
            logging.error("NVENC unavailable; using libx264: %s", diagnostic)
        startup_cleanup(root)
        server.root = root
        server.token = token
        server.max_bytes = args.max_mib * 1024 * 1024
        server.upload_lock = threading.Lock()
        server.processing_done = threading.Condition(server.upload_lock)
        server.uploading = set()
        server.downloads = {}
        server.processing = set()
        server.encoder = encoder
        server.workers = workers
        server.worker_cap = args.workers if args.workers is not None else MAX_WORKERS
        server.verified_workers = workers if encoder == "h264_nvenc" else server.worker_cap
        server.nvenc_limit = None
        server.tuning_workers = None
        server.parallelism_note = ""
        server.encoder_diagnostic = diagnostic
        server.updates_enabled = bool(os.environ.get("LAN_UNIQUALIZER_LAUNCHER"))
        server.update_checked = False
        server.update_error = ""
        server.update_wake = threading.Event()
        server.accepting_uploads = True
        server.restart_for_update = False
        server.wake = threading.Event()
        for _ in range(server.worker_cap):
            threading.Thread(target=worker, args=(server, encoder), daemon=True).start()
        if server.updates_enabled:
            threading.Thread(target=auto_update, args=(server,), daemon=True).start()
        print(f"Encoder: {encoder} | Parallel jobs: {workers}", flush=True)
        print(f"Listening on http://{args.host}:{args.port}", flush=True)
        server.serve_forever()
        return updater.RESTART if server.restart_for_update else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError) as error:
        logging.error("%s", error)
        sys.exit(1)
