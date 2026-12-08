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
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import updater

CHUNK = 1024 * 1024
DEFAULT_SERVER = "http://192.168.3.108:8765"
DEFAULT_TOKEN = "12345678"
EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v", ".3gp"}
APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LAN Uniqualizer"
MANIFEST = APP_DATA / "batch.json"
SAVED_KEY = APP_DATA / "access-key.dpapi"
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


def deliver(batch, job, token, stop):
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
        if stop.wait(2):
            raise StopRequested
        with request(base, token, route) as response:
            result = json.load(response)
    check_stop(stop)
    if result["status"] == "failed":
        job["id"] = uuid.uuid4().hex
        raise ValueError(result["error"])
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


def run(batch, token, events, stop):
    try:
        check_stop(stop)
        with request(batch["server"], token, "/v1/health") as response:
            confirms_results = json.load(response).get("result_ack", False)
        errors = 0
        for index, job in enumerate(batch["jobs"], 1):
            if stop.is_set():
                break
            if not job.get("done"):
                events.put(("log", f'{index}/{len(batch["jobs"])} — {job["relative"]}'))
                try:
                    deliver(batch, job, token, stop)
                    job["done"] = True
                except StopRequested:
                    break
                except urllib.error.HTTPError as error:
                    errors += 1
                    events.put(("log", f"  Сервер вернул ошибку HTTP {error.code}"))
                    if error.code == 401:
                        break
                except (urllib.error.URLError, TimeoutError) as error:
                    if not stop.is_set():
                        events.put(("log", f"Связь с сервером прервана: {error}"))
                    break
                except Exception as error:
                    errors += 1
                    events.put(("log", f"  Ошибка: {error}"))
                save(batch)
            if confirms_results and job.get("done") and not job.get("confirmed") and not stop.is_set():
                try:
                    with request(batch["server"], token, f'/v1/jobs/{job["id"]}/result', "DELETE"):
                        pass
                    job["confirmed"] = True
                    save(batch)
                except (OSError, urllib.error.URLError) as error:
                    events.put(("log", f"  Видео сохранено. Сервер не подтвердил очистку копии: {error}"))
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
    frame.rowconfigure(6, weight=1)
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

    def choose(field):
        selected = filedialog.askdirectory()
        if selected:
            field.set(selected)

    for row, (label, field) in enumerate([
        ("Сервер", address), ("Ключ доступа", token),
        ("Папка с видео", source), ("Папка результатов", destination),
    ]):
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=field, show="*" if row == 1 else "").grid(
            row=row, column=1, sticky="ew", padx=8,
        )
        if row >= 2:
            ttk.Button(frame, text="Выбрать…", command=lambda field=field: choose(field)).grid(
                row=row, column=2,
            )

    modes = ttk.Frame(frame)
    modes.grid(row=4, column=0, columnspan=3, sticky="w", pady=8)
    ttk.Radiobutton(modes, text="Сохранить исходники", variable=mode, value="save").pack(side="left")
    ttk.Radiobutton(modes, text="Заменить исходники", variable=mode, value="replace").pack(side="left")
    log = tk.Text(frame, state="disabled", wrap="word", height=12)
    log.grid(row=6, column=0, columnspan=3, sticky="nsew", pady=(10, 0))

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
            stop.clear()
            stop_button.state(["!disabled"])
            threading.Thread(target=run, args=(batch, secret, events, stop), daemon=True).start()
        except Exception as error:
            messagebox.showerror("Не удалось запустить пакет", str(error))

    actions = ttk.Frame(frame)
    actions.grid(row=5, column=0, columnspan=3, sticky="w")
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

    def check_updates():
        begin.state(["disabled"])
        resume_button.state(["disabled"])
        update_button.state(["disabled"])
        events.put(("log", "Проверяю обновления на GitHub…"))

        def fetch_update():
            try:
                path = updater.check("client")
                events.put(("update", path.name if path else ""))
            except Exception as error:
                events.put(("log", f"Не удалось обновить клиент: {error}"))
                events.put(("finish", ""))

        threading.Thread(target=fetch_update, daemon=True).start()

    update_button = ttk.Button(actions, text="Обновить", command=check_updates)
    update_button.pack(side="left")

    def refresh():
        while not events.empty():
            kind, message = events.get_nowait()
            if kind == "finish":
                begin.state(["!disabled"])
                resume_button.state(["!disabled"] if MANIFEST.exists() else ["disabled"])
                update_button.state(["!disabled"])
                stop_button.state(["disabled"])
            elif kind == "update":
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
    root.mainloop()


if __name__ == "__main__":
    # A client updated from the original console launcher also detaches.
    windowed = Path(sys.executable).with_name("pythonw.exe")
    if os.name == "nt" and Path(sys.executable).name.casefold() != "pythonw.exe" and windowed.is_file():
        subprocess.Popen([str(windowed), str(Path(__file__).resolve())])
    else:
        main()
