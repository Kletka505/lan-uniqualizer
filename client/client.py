import ctypes
import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.request
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import updater

CHUNK = 1024 * 1024
DEFAULT_SERVER = "http://192.168.3.108:8765"
DEFAULT_TOKEN = "12345678"
MAX_WORKERS = 8
PARALLELISM_OPTIONS = ("Авто", *(str(count) for count in range(1, MAX_WORKERS + 1)))
EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v", ".3gp"}
APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LAN Uniqualizer"
MANIFEST = APP_DATA / "batch.json"
BATCHES = APP_DATA / "batches"
SAVED_KEY = APP_DATA / "access-key.dpapi"
SAVED_PARALLELISM = APP_DATA / "parallelism.txt"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class StopRequested(Exception):
    pass


class WorkSlots:
    def __init__(self):
        self.limit = 1
        self.active = 0
        self.waiting = deque()
        self.last_batch = None
        self.ready = threading.Condition()

    def set_limit(self, limit):
        with self.ready:
            self.limit = limit
            self.ready.notify_all()

    @contextmanager
    def claim(self, batch, stop, interrupted):
        ticket = (object(), batch)
        with self.ready:
            self.waiting.append(ticket)
            try:
                while True:
                    if stop.is_set() or interrupted.is_set():
                        raise StopRequested
                    next_ticket = next((item for item in self.waiting if item[1] != self.last_batch),
                                       self.waiting[0])
                    if self.active < self.limit and next_ticket is ticket:
                        self.active += 1
                        self.last_batch = batch
                        break
                    self.ready.wait(0.2)
            finally:
                self.waiting.remove(ticket)
                self.ready.notify_all()
        try:
            yield
        finally:
            with self.ready:
                self.active -= 1
                self.ready.notify_all()


def check_stop(stop):
    if stop.is_set():
        raise StopRequested


def upload_chunks(stream, stop):
    while True:
        check_stop(stop)
        chunk = stream.read(CHUNK)
        if not chunk:
            return
        yield chunk


def save(batch, manifest=None):
    manifest = manifest or MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    temp = manifest.with_suffix(".tmp")
    temp.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    temp.replace(manifest)


def protect_key(data, encrypt):
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    result = Blob()
    crypto = ctypes.WinDLL("Crypt32", use_last_error=True)
    operation = crypto.CryptProtectData if encrypt else crypto.CryptUnprotectData
    # CRYPTPROTECT_UI_FORBIDDEN; keys are scoped to the current Windows user.
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def read_key():
    if os.name == "nt" and SAVED_KEY.is_file():
        return protect_key(SAVED_KEY.read_bytes(), encrypt=False).decode("ascii")
    return DEFAULT_TOKEN


def save_key(key):
    if os.name != "nt":
        return
    if not key:
        SAVED_KEY.unlink(missing_ok=True)
        return
    APP_DATA.mkdir(parents=True, exist_ok=True)
    temp = SAVED_KEY.with_suffix(".tmp")
    temp.write_bytes(protect_key(key.encode("ascii"), encrypt=True))
    temp.replace(SAVED_KEY)


def read_parallelism():
    try:
        saved = SAVED_PARALLELISM.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        saved = ""
    return saved if saved in PARALLELISM_OPTIONS else PARALLELISM_OPTIONS[0]


def put_clipboard(widget, text):
    if text:
        widget.clipboard_clear()
        widget.clipboard_append(text)


def bind_clipboard(widget, readonly=False):
    def copy():
        try:
            text = widget.get("sel.first", "sel.last") if readonly else (
                widget.get()[widget.index("sel.first"):widget.index("sel.last")]
            )
        except tk.TclError:
            return
        put_clipboard(widget, text)

    def select_all():
        if readonly:
            widget.tag_add("sel", "1.0", "end-1c")
        else:
            widget.selection_range(0, tk.END)

    def cut():
        if widget.selection_present():
            copy()
            widget.delete("sel.first", "sel.last")

    def paste():
        widget.event_generate("<<Paste>>")

    actions = {"c": copy, "a": select_all}
    menu = tk.Menu(widget, tearoff=False)
    menu.add_command(label="Копировать", command=copy)
    if not readonly:
        actions.update({"x": cut, "v": paste})
        menu.add_command(label="Вырезать", command=cut)
        menu.add_command(label="Вставить", command=paste)
    menu.add_command(label="Выделить всё", command=select_all)
    if readonly:
        menu.add_command(label="Копировать весь журнал",
                         command=lambda: put_clipboard(widget, widget.get("1.0", "end-1c")))

    def shortcut(event):
        # The Cyrillic keysym changes with the keyboard layout, but the Windows VK does not.
        windows_keys = {65: "a", 67: "c", 86: "v", 88: "x"}
        key = windows_keys.get(event.keycode, event.keysym.lower()) if os.name == "nt" else event.keysym.lower()
        if action := actions.get(key):
            action()
            return "break"

    def context_menu(event):
        widget.focus_set()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    widget.bind("<Control-KeyPress>", shortcut)
    widget.bind("<Button-3>", context_menu)


def fingerprint(path):
    if path.is_symlink():
        raise ValueError("Исходный файл стал символической ссылкой")
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def request(base, token, route, method="GET", body=None, headers=None):
    req = urllib.request.Request(base + route, data=body, method=method, headers={
        "Authorization": "Bearer " + token, **(headers or {}),
    })
    return HTTP.open(req, timeout=15)


def http_error_detail(error):
    detail = f"Сервер вернул ошибку HTTP {error.code}"
    with error:
        try:
            body = json.loads(error.read(4096))
            if isinstance(body, dict) and isinstance(body.get("error"), str):
                return body["error"]
        except (OSError, ValueError):
            pass
    return detail


def request_server_update(base, token):
    try:
        with request(base, token, "/v1/update", "PUT"):
            return "Сервер принял запрос на проверку обновлений."
    except urllib.error.HTTPError as error:
        if error.code in (404, 405, 501):
            error.close()
            return "Сервер пока не поддерживает проверку по запросу клиента."
        return f"Запрос обновления сервера: {http_error_detail(error)}"
    except (OSError, ValueError) as error:
        return f"Не удалось запросить обновление сервера: {error}"


def matches(path, result):
    if not path.is_file() or path.is_symlink() or path.stat().st_size != result["size"]:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == result["sha256"]


def publish(source, destination, temp):
    if destination == source:
        temp.replace(destination)
    elif os.name == "nt":
        temp.rename(destination)
    else:
        os.link(temp, destination)
        temp.unlink()


def output_root(source, destination):
    # A UNC share root has an anchor but no final path component.
    name = source.name or source.drive.rsplit("\\", 1)[-1].rstrip(":")
    return destination / name


def deliver(batch, job, token, stop, manifest_lock, manifest):
    source = Path(batch["source"]) / job["relative"]
    base = batch["server"]
    route = "/v1/jobs/" + job["id"]
    try:
        with request(base, token, route) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        if fingerprint(source) != job["fingerprint"]:
            raise ValueError("Исходник изменился после выбора папки")
        with source.open("rb") as stream:
            with request(base, token, route, "PUT", upload_chunks(stream, stop), {
                "Content-Length": str(job["fingerprint"][2]),
                "X-Video-Extension": source.suffix.lower(),
            }):
                pass
        result = {"status": "queued"}
    while result["status"] in {"queued", "processing"}:
        if stop.wait(0.5):
            raise StopRequested
        with request(base, token, route) as response:
            result = json.load(response)
    check_stop(stop)
    if result["status"] == "failed":
        detail = result["error"]
        if "Проверьте processor.log" in detail:
            detail = f"{detail}\nЗадача: {job['id']} (ответ старого сервера или сохранённая ошибка)"
        with manifest_lock:
            job["id"] = uuid.uuid4().hex
        raise ValueError(detail)
    name = result["name"]
    if not re.fullmatch(r"[a-zA-Z0-9_ -][a-zA-Z0-9_. -]*\.mp4", name, re.I):
        raise ValueError("Недопустимое имя файла от сервера")
    replacing = batch["mode"] == "replace"
    if replacing:
        directory = source.parent
    else:
        directory = Path(batch["destination"])
        if not batch.get("direct_output"):
            directory = output_root(Path(batch["source"]), directory) / Path(job["relative"]).parent
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / name
    temp = directory / ("." + job["id"] + ".part")
    if not job.get("publishing") or not matches(destination, result):
        if (not replacing or destination != source) and (destination.exists() or destination.is_symlink()):
            raise FileExistsError(f"Имя уже занято: {destination.name}")
        try:
            with request(base, token, route + "/result") as response, temp.open("wb") as stream:
                size = 0
                digest = hashlib.sha256()
                while chunk := response.read1(CHUNK):
                    check_stop(stop)
                    size += len(chunk)
                    if size > result["size"]:
                        raise ValueError("Сервер отправил лишние данные")
                    stream.write(chunk)
                    digest.update(chunk)
                if size != result["size"] or digest.hexdigest() != result["sha256"]:
                    raise ValueError("Загруженный файл не прошёл проверку")
                stream.flush()
                os.fsync(stream.fileno())
            if replacing and fingerprint(source) != job["fingerprint"]:
                raise ValueError("Исходник изменился во время обработки")
            with manifest_lock:
                job["publishing"] = True
                save(batch, manifest)
            check_stop(stop)
            publish(source, destination, temp)
        except Exception:
            temp.unlink(missing_ok=True)
            raise
    if replacing and destination != source and source.exists():
        if fingerprint(source) != job["fingerprint"]:
            raise ValueError("Исходник изменился во время обработки")
        check_stop(stop)
        source.unlink()


def run(batch, token, events, stop, requested_workers=None, manifest=None, slots=None):
    manifest = manifest or MANIFEST
    slots = slots or WorkSlots()
    try:
        check_stop(stop)
        with request(batch["server"], token, "/v1/health") as response:
            health = json.load(response)
        confirms_results = health.get("result_ack", False)
        server_version = health.get("server_version")
        if server_version:
            events.put(("log", f"Версия сервера: {server_version}"))
        else:
            events.put(("log", "Сервер не сообщает версию. Проверьте, что запущен обновлённый экземпляр."))
        parallelism = health
        if requested_workers and requested_workers > int(health.get("workers", 1)):
            if health.get("parallelism_control"):
                payload = json.dumps({"workers": requested_workers}).encode()
                with request(batch["server"], token, "/v1/parallelism", "PUT", payload,
                             {"Content-Type": "application/json"}) as response:
                    parallelism = json.load(response)
                if parallelism.get("tuning_workers"):
                    events.put(("log", f"Сервер проверяет {requested_workers} параллельных задач NVENC."))
                while parallelism.get("tuning_workers"):
                    if stop.wait(0.75):
                        raise StopRequested
                    with request(batch["server"], token, "/v1/health") as response:
                        parallelism = json.load(response)
            else:
                events.put(("log", "Для увеличения лимита из клиента обновите сервер до версии 0.2.9."))
        server_workers = max(1, min(MAX_WORKERS, int(parallelism.get("workers", 1))))
        limit = min(server_workers, requested_workers or server_workers)
        slots.set_limit(limit)
        workers = min(len(batch["jobs"]), limit)
        if requested_workers and requested_workers > server_workers:
            events.put(("log", f"Выбрано задач: {requested_workers}. Лимит сервера: {server_workers}."))
            if parallelism.get("parallelism_note"):
                events.put(("log", parallelism["parallelism_note"]))
        if health.get("encoder"):
            events.put(("log", f"Кодировщик: {health['encoder']}. Параллельных задач: {workers}."))
        if health.get("encoder_diagnostic"):
            events.put(("log", f"NVENC недоступен: {health['encoder_diagnostic']}"))
        manifest_lock = threading.Lock()
        interrupted = threading.Event()
        jobs = iter(enumerate(batch["jobs"], 1))

        def run_jobs():
            errors = 0
            while not (stop.is_set() or interrupted.is_set()):
                with manifest_lock:
                    item = next(jobs, None)
                if item is None:
                    break
                index, job = item
                label = f'{index}/{len(batch["jobs"])} — {job["relative"]}'
                if not job.get("done"):
                    events.put(("log", label))
                    try:
                        with slots.claim(manifest, stop, interrupted):
                            deliver(batch, job, token, stop, manifest_lock, manifest)
                        with manifest_lock:
                            job["done"] = True
                            save(batch, manifest)
                    except StopRequested:
                        break
                    except urllib.error.HTTPError as error:
                        errors += 1
                        events.put(("log", f"{label}\n  {http_error_detail(error)}"))
                        if error.code == 401:
                            interrupted.set()
                            break
                    except (urllib.error.URLError, TimeoutError) as error:
                        if not stop.is_set():
                            events.put(("log", f"{label}\n  Связь с сервером прервана: {error}"))
                        interrupted.set()
                        break
                    except Exception as error:
                        errors += 1
                        events.put(("log", f"{label}\n  Ошибка: {error}"))
                        with manifest_lock:
                            save(batch, manifest)
                if confirms_results and job.get("done") and not job.get("confirmed") and not stop.is_set():
                    try:
                        with request(batch["server"], token, f'/v1/jobs/{job["id"]}/result', "DELETE"):
                            pass
                        with manifest_lock:
                            job["confirmed"] = True
                            save(batch, manifest)
                    except OSError as error:
                        events.put(("log", f"{label}\n  Видео сохранено. Очистка на сервере не подтверждена: {error}"))
            return errors

        errors = 0
        if workers:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(run_jobs) for _ in range(workers)]
                errors = sum(future.result() for future in futures)
        done = sum(bool(job.get("done")) for job in batch["jobs"])
        pending_cleanup = confirms_results and any(
            job.get("done") and not job.get("confirmed") for job in batch["jobs"]
        )
        if done == len(batch["jobs"]) and not pending_cleanup:
            manifest.unlink(missing_ok=True)
        elif stop.is_set():
            events.put(("log", "Пакет остановлен. Нажмите «Возобновить пакет», чтобы продолжить."))
        events.put(("log", f"Готово: {done}/{len(batch['jobs'])}. Ошибок: {errors}."))
    except StopRequested:
        events.put(("log", "Пакет остановлен."))
    except urllib.error.HTTPError as error:
        events.put(("log", f"Ошибка: {http_error_detail(error)}"))
    except Exception as error:
        events.put(("log", f"Ошибка: {error}"))
    finally:
        events.put(("finish", ""))


def scan(source):
    jobs = []
    def fail_on_error(error):
        raise error

    for directory, subdirs, files in source.walk(on_error=fail_on_error):
        subdirs[:] = [name for name in subdirs if not (
            (directory / name).is_symlink() or (directory / name).is_junction()
        )]
        for name in sorted(files):
            path = directory / name
            if path.suffix.lower() in EXTENSIONS and not path.is_symlink() and path.is_file():
                jobs.append({"relative": str(path.relative_to(source)),
                             "id": uuid.uuid4().hex, "fingerprint": fingerprint(path)})
    return jobs


class BatchTab:
    def __init__(self, notebook, number, manifest, pending, settings, activate, remove):
        self.notebook = notebook
        self.number = number
        self.manifest = manifest
        self.settings = settings
        self.activate = activate
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.active = None
        self.status = "Пауза" if pending else ""
        self.frame = ttk.Frame(notebook, padding=12)
        self.frame.columnconfigure(1, weight=1)
        self.frame.rowconfigure(4, weight=1)
        self.source = tk.StringVar(value=pending.get("source", ""))
        self.destination = tk.StringVar(value=pending.get("destination", ""))
        self.mode = tk.StringVar(value=pending.get("mode", "save"))

        for row, (label, field) in enumerate([
            ("Папка с видео", self.source), ("Папка результатов", self.destination),
        ]):
            ttk.Label(self.frame, text=label).grid(row=row, column=0, sticky="w", pady=4)
            entry = ttk.Entry(self.frame, textvariable=field, exportselection=False)
            entry.grid(row=row, column=1, sticky="ew", padx=8)
            bind_clipboard(entry)
            ttk.Button(self.frame, text="Выбрать…", command=lambda field=field: self.choose(field)).grid(
                row=row, column=2,
            )
        modes = ttk.Frame(self.frame)
        modes.grid(row=2, column=0, columnspan=3, sticky="w", pady=8)
        ttk.Radiobutton(modes, text="Сохранить исходники", variable=self.mode, value="save").pack(side="left")
        ttk.Radiobutton(modes, text="Заменить исходники", variable=self.mode, value="replace").pack(side="left")

        actions = ttk.Frame(self.frame)
        actions.grid(row=3, column=0, columnspan=3, sticky="w")
        self.begin = ttk.Button(actions, text="Начать", command=self.start)
        self.begin.pack(side="left")
        self.resume = ttk.Button(actions, text="Возобновить пакет", command=lambda: self.start(True))
        self.resume.pack(side="left", padx=8)
        if not manifest.exists():
            self.resume.state(["disabled"])
        self.stop_button = ttk.Button(actions, text="Стоп", command=self.stop_batch, state="disabled")
        self.stop_button.pack(side="left")
        ttk.Button(actions, text="Копировать журнал",
                   command=lambda: put_clipboard(self.log, self.log.get("1.0", "end-1c"))).pack(side="left", padx=8)
        self.close_button = ttk.Button(actions, text="Закрыть вкладку", command=lambda: remove(self))
        self.close_button.pack(side="left")

        self.log = tk.Text(self.frame, state="disabled", wrap="word", height=12, exportselection=False)
        self.log.grid(row=4, column=0, columnspan=3, sticky="nsew", pady=(10, 0))
        bind_clipboard(self.log, readonly=True)
        notebook.add(self.frame)
        self.source.trace_add("write", lambda *_: self.update_title())
        self.update_title()

    def title(self):
        name = Path(self.source.get()).name or "Папка"
        return f"{self.number}. {name}"

    def update_title(self):
        title = self.title()
        if len(title) > 26:
            title = title[:25] + "…"
        if self.status:
            title += f" · {self.status}"
        self.notebook.tab(self.frame, text=title)

    def choose(self, field):
        selected = filedialog.askdirectory(parent=self.frame)
        if selected:
            field.set(selected)

    def start(self, resume=False):
        try:
            if resume:
                batch = json.loads(self.manifest.read_text(encoding="utf-8"))
                secret, _, requested = self.settings(batch["server"])
                if "direct_output" not in batch and not any(
                    job.get("done") or job.get("publishing") for job in batch["jobs"]
                ):
                    batch["direct_output"] = True
            else:
                secret, base, requested = self.settings()
                if self.manifest.exists() and not messagebox.askyesno(
                    "Новый пакет", "Отказаться от возобновления предыдущего пакета в этой вкладке?",
                    parent=self.frame, default=messagebox.NO,
                ):
                    return
                if not self.source.get() or not Path(self.source.get()).is_dir():
                    raise ValueError("Выберите папку с видео")
                source = Path(self.source.get()).resolve()
                destination = ""
                if self.mode.get() == "save":
                    if not self.destination.get() or not Path(self.destination.get()).is_dir():
                        raise ValueError("Выберите папку результатов")
                    destination = str(Path(self.destination.get()).resolve())
                jobs = scan(source)
                if not jobs:
                    raise ValueError("В папке нет поддерживаемых видео")
                if self.mode.get() == "replace" and not messagebox.askyesno(
                    "Замена исходников",
                    f"Папка: {source}\nВидео: {len(jobs)}\n"
                    "Каждый исходник будет удалён после сохранения результата. Продолжить?",
                    parent=self.frame,
                ):
                    return
                batch = {"server": base, "source": str(source), "destination": destination,
                         "mode": self.mode.get(), "direct_output": True, "jobs": jobs}
            self.activate(self, batch, secret, requested)
        except Exception as error:
            messagebox.showerror("Не удалось запустить пакет", str(error), parent=self.frame)

    def launch(self, batch, secret, requested, slots):
        save(batch, self.manifest)
        self.active = batch
        self.status = "Идёт"
        self.update_title()
        self.events.put(("log", f'Пакет: {batch["source"]} → {batch["server"]}'))
        self.begin.state(["disabled"])
        self.resume.state(["disabled"])
        self.close_button.state(["disabled"])
        self.stop.clear()
        self.stop_button.state(["!disabled"])
        threading.Thread(target=run, args=(batch, secret, self.events, self.stop, requested,
                                          self.manifest, slots), daemon=True).start()

    def stop_batch(self):
        if self.active is not None and not self.stop.is_set():
            self.stop.set()
            self.stop_button.state(["disabled"])
            self.status = "Стоп…"
            self.update_title()
            self.events.put(("log", "Останавливаю пакет…"))

    def refresh(self):
        while not self.events.empty():
            kind, message = self.events.get_nowait()
            if kind == "finish":
                self.active = None
                pending = self.manifest.exists()
                self.status = "Пауза" if pending else "Готово"
                self.update_title()
                self.begin.state(["!disabled"])
                self.resume.state(["!disabled"] if pending else ["disabled"])
                self.stop_button.state(["disabled"])
                self.close_button.state(["!disabled"])
            else:
                self.log.configure(state="normal")
                self.log.insert("end", message + "\n")
                self.log.see("end")
                self.log.configure(state="disabled")


def main():
    root = tk.Tk()
    title = f"LAN Uniqualizer {'.'.join(map(str, updater.current(updater.ROOT)))}"
    root.title(title)
    root.minsize(740, 470)
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(1, weight=1)
    frame.rowconfigure(4, weight=1)

    batch_paths = sorted(BATCHES.glob("*.json"))
    if MANIFEST.exists():
        batch_paths.insert(0, MANIFEST)
    saved_batches = []
    for manifest in batch_paths:
        try:
            pending = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(pending, dict) or not isinstance(pending.get("jobs"), list):
                raise ValueError("Некорректный формат пакета")
            saved_batches.append((manifest, pending, ""))
        except (OSError, ValueError) as error:
            saved_batches.append((manifest, {}, f"Не удалось прочитать пакет: {error}"))

    address = tk.StringVar(value=next((batch["server"] for _, batch, _ in saved_batches if batch.get("server")),
                                    DEFAULT_SERVER))
    try:
        initial_key = read_key()
    except (OSError, ValueError):
        initial_key = DEFAULT_TOKEN
    token = tk.StringVar(value=initial_key)
    parallelism = tk.StringVar(value=read_parallelism())
    tabs = {}
    gates = defaultdict(WorkSlots)
    numbers = count(1)
    events = queue.Queue()
    checking_updates = False
    manual_update = False
    closing = False

    for row, (label, field) in enumerate([("Сервер", address), ("Ключ доступа", token)]):
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4)
        entry = ttk.Entry(frame, textvariable=field, show="*" if row == 1 else "", exportselection=False)
        entry.grid(row=row, column=1, sticky="ew", padx=(8, 0))
        bind_clipboard(entry)
    toolbar = ttk.Frame(frame)
    toolbar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=8)
    ttk.Label(toolbar, text="Параллельных задач").pack(side="left")
    parallelism_box = ttk.Combobox(toolbar, textvariable=parallelism, values=PARALLELISM_OPTIONS,
                                   state="readonly", width=7)
    parallelism_box.pack(side="left", padx=(8, 16))
    status = ttk.Frame(frame)
    status.grid(row=3, column=0, columnspan=2, sticky="ew")
    notice = tk.StringVar()
    ttk.Label(status, textvariable=notice).pack(anchor="w")
    server_notice = tk.StringVar(value=os.environ.pop("LAN_UNIQUALIZER_UPDATE_NOTICE", ""))
    ttk.Label(status, textvariable=server_notice).pack(anchor="w")
    notebook = ttk.Notebook(frame)
    notebook.grid(row=4, column=0, columnspan=2, sticky="nsew")
    notebook.enable_traversal()

    def remember_key():
        try:
            save_key(token.get().strip())
        except (OSError, ValueError):
            notice.set("Не удалось сохранить ключ для текущего пользователя Windows.")

    def read_settings(server=None):
        if closing or manual_update:
            raise ValueError("Дождитесь завершения текущего действия в клиенте.")
        secret = token.get().strip()
        if not secret or not secret.isascii():
            raise ValueError("Введите ключ доступа к серверу")
        base = (server or address.get()).strip().rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or (
            parsed.path or parsed.query or parsed.fragment or parsed.username
        ):
            raise ValueError(f"Укажите адрес сервера, например {DEFAULT_SERVER}")
        remember_key()
        selected = parallelism.get()
        return secret, base, None if selected == PARALLELISM_OPTIONS[0] else int(selected)

    def remember_parallelism(_event):
        try:
            APP_DATA.mkdir(parents=True, exist_ok=True)
            SAVED_PARALLELISM.write_text(parallelism.get(), encoding="utf-8")
        except OSError:
            notice.set("Не удалось сохранить число параллельных задач.")

    parallelism_box.bind("<<ComboboxSelected>>", remember_parallelism)

    def activate(tab, batch, secret, requested):
        if closing or manual_update:
            return
        source = Path(batch["source"])
        for other in tabs.values():
            if other.active is None:
                continue
            other_source = Path(other.active["source"])
            overlaps = source.is_relative_to(other_source) or other_source.is_relative_to(source)
            if overlaps and "replace" in (batch["mode"], other.active["mode"]):
                raise ValueError(f"Папка пересекается с активным пакетом «{other.title()}». Сначала остановите его.")
        tab.launch(batch, secret, requested, gates[batch["server"]])
        refresh_controls()

    def add_tab(manifest=None, pending=None, error=""):
        manifest = manifest or BATCHES / f"{uuid.uuid4().hex}.json"
        tab = BatchTab(notebook, next(numbers), manifest, pending or {}, read_settings, activate, remove_tab)
        tabs[str(tab.frame)] = tab
        if error:
            tab.events.put(("log", error))
        notebook.select(tab.frame)

    def remove_tab(tab):
        if tab.active is not None:
            return
        if tab.manifest.exists() and not messagebox.askyesno(
            "Закрыть вкладку", "Убрать незавершённый пакет из списка? Продолжить его из этой вкладки уже не получится.",
            parent=root, default=messagebox.NO,
        ):
            return
        try:
            tab.manifest.unlink(missing_ok=True)
        except OSError as error:
            messagebox.showerror("Не удалось закрыть вкладку", str(error), parent=root)
            return
        del tabs[str(tab.frame)]
        tab.frame.destroy()
        if not tabs:
            add_tab()

    def folder_menu():
        menu.delete(0, "end")
        for tab in tabs.values():
            text = tab.title()
            if tab.status:
                text += f" · {tab.status}"
            menu.add_command(label=text, command=lambda tab=tab: notebook.select(tab.frame))

    new_button = ttk.Button(toolbar, text="Новая папка", command=add_tab)
    new_button.pack(side="left")
    jump = ttk.Menubutton(toolbar, text="Список папок")
    menu = tk.Menu(jump, tearoff=False, postcommand=folder_menu)
    jump.configure(menu=menu)
    jump.pack(side="left", padx=8)

    def check_updates(automatic=False):
        nonlocal checking_updates, manual_update
        if closing:
            return
        if checking_updates:
            if not automatic:
                notice.set("Проверка уже идёт. Дождитесь результата и снова нажмите «Обновить».")
            return
        checking_updates = True
        manual_update = not automatic
        if manual_update:
            notice.set("Проверяю обновления на GitHub…")
            refresh_controls()
        server_address, secret = address.get().strip().rstrip("/"), token.get().strip()

        def fetch_update():
            if not automatic:
                message = request_server_update(server_address, secret) if server_address and secret and secret.isascii() else (
                    "Укажите адрес и ключ, чтобы запросить обновление сервера."
                )
                events.put(("server_update", message))
            try:
                cached = updater.selected("client", updater.ROOT)
                path = cached if cached != updater.ROOT else updater.check("client")
                events.put(("startup_update" if automatic else "update", path.name if path else ""))
            except Exception as error:
                events.put(("startup_update" if automatic else "update_failed", "" if automatic else str(error)))

        threading.Thread(target=fetch_update, daemon=True).start()

    update_button = ttk.Button(toolbar, text="Обновить", command=check_updates)
    update_button.pack(side="left")

    def refresh_controls():
        busy = any(tab.active is not None for tab in tabs.values())
        state = ["disabled"] if busy or closing or manual_update else ["!disabled"]
        parallelism_box.state(state)
        update_button.state(state)
        new_button.state(["disabled"] if closing or manual_update else ["!disabled"])
        return busy

    def close():
        nonlocal closing
        closing = True
        remember_key()
        for tab in tabs.values():
            tab.stop_batch()
        if refresh_controls():
            root.title(title + " — останавливаю пакеты…")
        else:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)

    def refresh():
        nonlocal checking_updates, manual_update
        for tab in tabs.values():
            tab.refresh()
        if closing and not refresh_controls():
            root.destroy()
            return
        while not events.empty():
            kind, message = events.get_nowait()
            if kind == "server_update":
                server_notice.set(message)
                continue
            checking_updates = False
            manual_update = False
            if kind == "startup_update" and message:
                notice.set(f"Версия {message} скачана. Нажмите «Обновить» или перезапустите клиент.")
            elif kind == "update_failed":
                notice.set(f"Не удалось обновить клиент: {message}")
            elif kind == "update":
                if message:
                    try:
                        remember_key()
                        env = {**os.environ, "LAN_UNIQUALIZER_UPDATE_NOTICE": server_notice.get()}
                        subprocess.Popen([sys.executable, str(updater.launcher()), "client"], env=env)
                        root.destroy()
                        return
                    except OSError as error:
                        messagebox.showerror("Не удалось перезапустить клиент", str(error), parent=root)
                else:
                    notice.set("Установлена последняя версия.")
        refresh_controls()
        root.after(100, refresh)

    for manifest, pending, error in saved_batches:
        add_tab(manifest, pending, error)
    if not tabs:
        add_tab()
    notebook.select(next(iter(tabs.values())).frame)
    refresh()
    root.after(500, lambda: check_updates(automatic=True))
    root.mainloop()


if __name__ == "__main__":
    # A client updated from the original console launcher also detaches.
    windowed = Path(sys.executable).with_name("pythonw.exe")
    if os.name == "nt" and Path(sys.executable).name.casefold() != "pythonw.exe" and windowed.is_file():
        subprocess.Popen([str(windowed), str(Path(__file__).resolve())])
    else:
        main()
