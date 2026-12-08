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
from concurrent.futures import ThreadPoolExecutor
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
SAVED_KEY = APP_DATA / "access-key.dpapi"
SAVED_PARALLELISM = APP_DATA / "parallelism.txt"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class StopRequested(Exception):
    pass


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


def save(batch):
    APP_DATA.mkdir(parents=True, exist_ok=True)
    temp = MANIFEST.with_suffix(".tmp")
    temp.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    temp.replace(MANIFEST)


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


def deliver(batch, job, token, stop, manifest_lock):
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
                save(batch)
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


def run(batch, token, events, stop, requested_workers=None):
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
        workers = min(len(batch["jobs"]), server_workers, requested_workers or server_workers)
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
                        deliver(batch, job, token, stop, manifest_lock)
                        with manifest_lock:
                            job["done"] = True
                            save(batch)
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
                            save(batch)
                if confirms_results and job.get("done") and not job.get("confirmed") and not stop.is_set():
                    try:
                        with request(batch["server"], token, f'/v1/jobs/{job["id"]}/result', "DELETE"):
                            pass
                        with manifest_lock:
                            job["confirmed"] = True
                            save(batch)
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
            MANIFEST.unlink(missing_ok=True)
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


def main():
    root = tk.Tk()
    root.title(f"LAN Uniqualizer {'.'.join(map(str, updater.current(updater.ROOT)))}")
    root.minsize(680, 440)
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(1, weight=1)
    frame.rowconfigure(7, weight=1)
    events = queue.Queue()
    stop = threading.Event()
    pending = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    address = tk.StringVar(value=pending.get("server", DEFAULT_SERVER))
    try:
        initial_key = read_key()
    except (OSError, ValueError):
        initial_key = DEFAULT_TOKEN
        events.put(("log", "Не удалось прочитать сохранённый ключ Windows."))
    token = tk.StringVar(value=initial_key)
    source = tk.StringVar(value=pending.get("source", ""))
    destination = tk.StringVar(value=pending.get("destination", ""))
    mode = tk.StringVar(value=pending.get("mode", "save"))
    parallelism = tk.StringVar(value=read_parallelism())

    def choose(field):
        selected = filedialog.askdirectory()
        if selected:
            field.set(selected)

    for row, (label, field) in enumerate([
        ("Сервер", address), ("Ключ доступа", token),
        ("Папка с видео", source), ("Папка результатов", destination),
    ]):
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4)
        entry = ttk.Entry(frame, textvariable=field, show="*" if row == 1 else "", exportselection=False)
        entry.grid(row=row, column=1, sticky="ew", padx=8)
        bind_clipboard(entry)
        if row >= 2:
            ttk.Button(frame, text="Выбрать…", command=lambda field=field: choose(field)).grid(
                row=row, column=2,
            )

    modes = ttk.Frame(frame)
    modes.grid(row=4, column=0, columnspan=3, sticky="w", pady=8)
    ttk.Radiobutton(modes, text="Сохранить исходники", variable=mode, value="save").pack(side="left")
    ttk.Radiobutton(modes, text="Заменить исходники", variable=mode, value="replace").pack(side="left")
    ttk.Label(frame, text="Параллельных задач").grid(row=5, column=0, sticky="w", pady=(0, 8))
    parallelism_box = ttk.Combobox(frame, textvariable=parallelism, values=PARALLELISM_OPTIONS,
                                   state="readonly", width=8)
    parallelism_box.grid(row=5, column=1, sticky="w", padx=8, pady=(0, 8))

    def remember_parallelism(_event):
        try:
            APP_DATA.mkdir(parents=True, exist_ok=True)
            SAVED_PARALLELISM.write_text(parallelism.get(), encoding="utf-8")
        except OSError:
            events.put(("log", "Не удалось сохранить число параллельных задач."))

    parallelism_box.bind("<<ComboboxSelected>>", remember_parallelism)
    log = tk.Text(frame, state="disabled", wrap="word", height=12, exportselection=False)
    log.grid(row=7, column=0, columnspan=3, sticky="nsew", pady=(10, 0))
    bind_clipboard(log, readonly=True)

    def remember_key():
        try:
            save_key(token.get().strip())
        except (OSError, ValueError):
            events.put(("log", "Не удалось сохранить ключ для текущего пользователя Windows."))

    def close():
        remember_key()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)

    def start(resume=False):
        try:
            secret = token.get().strip()
            if not secret or not secret.isascii():
                raise ValueError("Введите ключ доступа к серверу")
            remember_key()
            if resume:
                batch = json.loads(MANIFEST.read_text(encoding="utf-8"))
                if "direct_output" not in batch and not any(
                    job.get("done") or job.get("publishing") for job in batch["jobs"]
                ):
                    batch["direct_output"] = True
                    save(batch)
            else:
                if MANIFEST.exists() and not messagebox.askyesno(
                    "Новый пакет", "Отказаться от возобновления предыдущего пакета?",
                ):
                    return
                base = address.get().strip().rstrip("/")
                parsed = urlsplit(base)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or (
                    parsed.path or parsed.query or parsed.fragment or parsed.username
                ):
                    raise ValueError(f"Укажите адрес сервера, например {DEFAULT_SERVER}")
                if not source.get() or not Path(source.get()).is_dir():
                    raise ValueError("Выберите папку с видео")
                src = Path(source.get()).resolve()
                dst = ""
                if mode.get() == "save":
                    if not destination.get() or not Path(destination.get()).is_dir():
                        raise ValueError("Выберите папку результатов")
                    dst = str(Path(destination.get()).resolve())
                jobs = scan(src)
                if not jobs:
                    raise ValueError("В папке нет поддерживаемых видео")
                if mode.get() == "replace" and not messagebox.askyesno(
                    "Замена исходников",
                    f"Папка: {src}\nВидео: {len(jobs)}\n"
                    "Каждый исходник будет удалён после сохранения результата. Продолжить?",
                ):
                    return
                batch = {"server": base, "source": str(src), "destination": dst,
                         "mode": mode.get(), "direct_output": True, "jobs": jobs}
                save(batch)
            events.put(("log", f'Пакет: {batch["source"]} → {batch["server"]}'))
            begin.state(["disabled"])
            resume_button.state(["disabled"])
            update_button.state(["disabled"])
            parallelism_box.state(["disabled"])
            stop.clear()
            stop_button.state(["!disabled"])
            selected = parallelism.get()
            requested = None if selected == PARALLELISM_OPTIONS[0] else int(selected)
            threading.Thread(target=run, args=(batch, secret, events, stop, requested), daemon=True).start()
        except Exception as error:
            messagebox.showerror("Не удалось запустить пакет", str(error))

    actions = ttk.Frame(frame)
    actions.grid(row=6, column=0, columnspan=3, sticky="w")
    begin = ttk.Button(actions, text="Начать", command=start)
    begin.pack(side="left")
    resume_button = ttk.Button(actions, text="Возобновить пакет", command=lambda: start(True))
    resume_button.pack(side="left", padx=8)
    if not pending:
        resume_button.state(["disabled"])

    def stop_batch():
        stop.set()
        stop_button.state(["disabled"])
        events.put(("log", "Останавливаю пакет…"))

    stop_button = ttk.Button(actions, text="Стоп", command=stop_batch, state="disabled")
    stop_button.pack(side="left", padx=(0, 8))

    checking_updates = False

    def check_updates(automatic=False):
        nonlocal checking_updates
        if checking_updates:
            if not automatic:
                events.put(("log", "Проверка уже идёт. Дождитесь результата и снова нажмите «Обновить»."))
            return
        checking_updates = True
        if not automatic:
            begin.state(["disabled"])
            resume_button.state(["disabled"])
            update_button.state(["disabled"])
            events.put(("log", "Проверяю обновления на GitHub…"))

        def fetch_update():
            try:
                cached = updater.selected("client", updater.ROOT)
                path = cached if cached != updater.ROOT else updater.check("client")
                events.put(("startup_update" if automatic else "update", path.name if path else ""))
            except Exception as error:
                if automatic:
                    events.put(("startup_update", ""))
                else:
                    events.put(("log", f"Не удалось обновить клиент: {error}"))
                    events.put(("update_failed", ""))

        threading.Thread(target=fetch_update, daemon=True).start()

    update_button = ttk.Button(actions, text="Обновить", command=check_updates)
    update_button.pack(side="left")
    ttk.Button(actions, text="Копировать журнал",
               command=lambda: put_clipboard(log, log.get("1.0", "end-1c"))).pack(side="left", padx=8)

    def refresh():
        nonlocal checking_updates
        while not events.empty():
            kind, message = events.get_nowait()
            if kind == "finish":
                begin.state(["!disabled"])
                resume_button.state(["!disabled"] if MANIFEST.exists() else ["disabled"])
                update_button.state(["!disabled"])
                stop_button.state(["disabled"])
                parallelism_box.state(["!disabled"])
            elif kind == "startup_update":
                checking_updates = False
                if message:
                    events.put(("log", f"Версия {message} скачана для текущего пользователя Windows. "
                                "Нажмите «Обновить» или перезапустите клиент."))
            elif kind == "update_failed":
                checking_updates = False
                events.put(("finish", ""))
            elif kind == "update":
                checking_updates = False
                if message:
                    try:
                        remember_key()
                        subprocess.Popen([sys.executable, str(updater.launcher()), "client"])
                        root.destroy()
                        return
                    except OSError as error:
                        messagebox.showerror("Не удалось перезапустить клиент", str(error))
                else:
                    messagebox.showinfo("Обновление клиента", "Установлена последняя версия.")
                events.put(("finish", ""))
            else:
                log.configure(state="normal")
                log.insert("end", message + "\n")
                log.see("end")
                log.configure(state="disabled")
        root.after(100, refresh)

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
