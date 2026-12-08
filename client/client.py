import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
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
EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v", ".3gp"}
APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LAN Uniqualizer"
MANIFEST = APP_DATA / "batch.json"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def save(batch):
    APP_DATA.mkdir(parents=True, exist_ok=True)
    temp = MANIFEST.with_suffix(".tmp")
    temp.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    temp.replace(MANIFEST)


def fingerprint(path):
    if path.is_symlink():
        raise ValueError("Исходный файл стал символической ссылкой")
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def request(base, token, route, method="GET", body=None, headers=None):
    req = urllib.request.Request(base + route, data=body, method=method, headers={
        "Authorization": "Bearer " + token, **(headers or {}),
    })
    return HTTP.open(req, timeout=120)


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


def deliver(batch, job, token):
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
            with request(base, token, route, "PUT", stream, {
                "Content-Length": str(job["fingerprint"][2]),
                "X-Video-Extension": source.suffix.lower(),
            }):
                pass
        result = {"status": "queued"}
    while result["status"] in {"queued", "processing"}:
        time.sleep(2)
        with request(base, token, route) as response:
            result = json.load(response)
    if result["status"] == "failed":
        job["id"] = uuid.uuid4().hex
        raise ValueError(result["error"])
    name = result["name"]
    if not re.fullmatch(r"[a-zA-Z0-9_ -][a-zA-Z0-9_. -]*\.mp4", name, re.I):
        raise ValueError("Недопустимое имя файла от сервера")
    replacing = batch["mode"] == "replace"
    directory = source.parent if replacing else (
        output_root(Path(batch["source"]), Path(batch["destination"])) / Path(job["relative"]).parent
    )
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / name
    temp = directory / ("." + job["id"] + ".part")
    if not job.get("publishing") or not matches(destination, result):
        if destination != source and (destination.exists() or destination.is_symlink()):
            raise FileExistsError(f"Имя уже занято: {destination.name}")
        try:
            with request(base, token, route + "/result") as response, temp.open("wb") as stream:
                size = 0
                digest = hashlib.sha256()
                while chunk := response.read(CHUNK):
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
            publish(source, destination, temp)
        except Exception:
            temp.unlink(missing_ok=True)
            raise
    if replacing and destination != source and source.exists():
        if fingerprint(source) != job["fingerprint"]:
            raise ValueError("Исходник изменился во время обработки")
        source.unlink()


def run(batch, token, events):
    try:
        with request(batch["server"], token, "/v1/health"):
            pass
        errors = 0
        for index, job in enumerate(batch["jobs"], 1):
            if job.get("done"):
                continue
            events.put(("log", f'{index}/{len(batch["jobs"])} — {job["relative"]}'))
            try:
                deliver(batch, job, token)
                job["done"] = True
            except urllib.error.HTTPError as error:
                errors += 1
                events.put(("log", f"  Сервер вернул ошибку HTTP {error.code}"))
                if error.code == 401:
                    break
            except (urllib.error.URLError, TimeoutError) as error:
                events.put(("log", f"Связь с сервером прервана: {error}"))
                break
            except Exception as error:
                errors += 1
                events.put(("log", f"  Ошибка: {error}"))
            save(batch)
        done = sum(bool(job.get("done")) for job in batch["jobs"])
        if done == len(batch["jobs"]):
            MANIFEST.unlink(missing_ok=True)
        events.put(("log", f"Готово: {done}/{len(batch['jobs'])}. Ошибок: {errors}."))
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
    pending = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    address = tk.StringVar(value=pending.get("server", DEFAULT_SERVER))
    token = tk.StringVar()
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

    def start(resume=False):
        try:
            secret = token.get().strip()
            if not secret or not secret.isascii():
                raise ValueError("Введите ключ доступа к серверу")
            if resume:
                batch = json.loads(MANIFEST.read_text(encoding="utf-8"))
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
                    output = output_root(src, Path(dst))
                    if output == src or output.is_relative_to(src):
                        raise ValueError("Выберите папку результатов вне папки с исходниками")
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
                         "mode": mode.get(), "jobs": jobs}
                save(batch)
            events.put(("log", f'Пакет: {batch["source"]} → {batch["server"]}'))
            begin.state(["disabled"])
            resume_button.state(["disabled"])
            update_button.state(["disabled"])
            threading.Thread(target=run, args=(batch, secret, events), daemon=True).start()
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
            elif kind == "update":
                if message:
                    try:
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
    main()
