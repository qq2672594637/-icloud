import asyncio
import ctypes
import datetime
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Optional


MUTEX_NAME = "Local\\HideMyEmailGeneratorGui"
ERROR_ALREADY_EXISTS = 183


def create_single_instance_mutex() -> Optional[int]:
    if sys.platform != "win32":
        return None

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not mutex:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(mutex)
        return None
    return mutex


if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hidemyemail_generator.hidemyemail import HideMyEmail  # noqa: E402
from hidemyemail_generator.main import (  # noqa: E402
    DEFAULT_BATCH_DELAY_MINUTES,
    DEFAULT_BATCH_SIZE,
    DEFAULT_COOKIE_FILENAME,
    DEFAULT_EMAIL_FILENAME,
    DEFAULT_HME_NOTE,
)


APP_TITLE = "iCloud Hide My Email 生成器"
POLL_INTERVAL_MS = 100


@dataclass(frozen=True)
class GenerateOptions:
    label: str
    count: int
    batch_size: int
    batch_delay_minutes: float
    cookie_file: Path
    output_file: Path
    save_output: bool


@dataclass(frozen=True)
class ListOptions:
    cookie_file: Path
    label_query: str
    active: bool


def read_cookie_file(cookie_file: Path) -> str:
    if not cookie_file.exists():
        raise FileNotFoundError(f"找不到 Cookie 文件：{cookie_file}")

    with cookie_file.open("r", encoding="utf-8") as f:
        for line in f:
            cookie = line.strip()
            if cookie and not cookie.startswith("//"):
                return cookie

    raise ValueError(f"Cookie 文件为空：{cookie_file}")


def response_error(response: dict[str, Any]) -> str:
    if not response:
        return "空响应"

    error = response.get("error", {})
    if isinstance(error, int) and "reason" in response:
        return str(response["reason"])
    if isinstance(error, dict) and "errorMessage" in error:
        return str(error["errorMessage"])
    if "reason" in response:
        return str(response["reason"])
    return "未知错误"


def is_success_response(response: dict[str, Any]) -> bool:
    return bool(response and response.get("success"))


def append_emails(output_file: Path, emails: list[str]) -> None:
    if not emails:
        return

    output_file.parent.mkdir(parents=True, exist_ok=True)
    with output_file.open("a+", encoding="utf-8") as f:
        f.write(os.linesep.join(emails) + os.linesep)


def load_existing_emails(output_file: Path, save_output: bool) -> set[str]:
    if not save_output or not output_file.exists():
        return set()

    with output_file.open("r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def format_timestamp(milliseconds: int) -> str:
    return str(datetime.datetime.fromtimestamp(milliseconds / 1000))


async def generate_one_email(
    client: HideMyEmail,
    label: str,
    post: Callable[[str, Any], None],
) -> Optional[str]:
    generate_response = await client.generate_email()
    if not is_success_response(generate_response):
        post("log", f"生成失败：{response_error(generate_response)}")
        return None

    email = generate_response.get("result", {}).get("hme")
    if not email:
        post("log", "生成失败：响应里没有邮箱地址")
        return None

    post("log", f"{email} 已生成，正在保留")

    reserve_response = await client.reserve_email(email, label, DEFAULT_HME_NOTE)
    if not is_success_response(reserve_response):
        post("log", f"{email} 保留失败：{response_error(reserve_response)}")
        return None

    post("log", f"{email} 已保留")
    return email


async def wait_with_stop(
    seconds: float,
    post: Callable[[str, Any], None],
    stop_event: threading.Event,
) -> bool:
    end_at = time.monotonic() + seconds
    while True:
        if stop_event.is_set():
            return False

        remaining = max(0.0, end_at - time.monotonic())
        if remaining == 0:
            post("status", "等待结束，准备开始下一批")
            return True

        post("waiting", int(remaining))
        await asyncio.sleep(min(1.0, remaining))


async def run_generate_job(
    options: GenerateOptions,
    post: Callable[[str, Any], None],
    stop_event: threading.Event,
) -> None:
    cookies = read_cookie_file(options.cookie_file)
    delay_seconds = options.batch_delay_minutes * 60
    generated_total = 0
    remaining = options.count
    batch_number = 1
    known_emails = load_existing_emails(options.output_file, options.save_output)

    async with HideMyEmail(cookies=cookies) as client:
        post(
            "log",
            f"开始生成：总数 {options.count}，每批 {options.batch_size}，间隔 {options.batch_delay_minutes:g} 分钟",
        )

        while remaining > 0 and not stop_event.is_set():
            current_batch_size = min(remaining, options.batch_size)
            post(
                "status",
                f"第 {batch_number} 批运行中：正在生成 {current_batch_size} 个",
            )
            post("log", f"第 {batch_number} 批开始：{current_batch_size} 个")

            batch = []
            attempts = 0
            max_attempts = current_batch_size * 3
            while (
                len(batch) < current_batch_size
                and attempts < max_attempts
                and not stop_event.is_set()
            ):
                attempts += 1
                email = await generate_one_email(client, options.label, post)
                if email is None:
                    continue
                if email in known_emails:
                    post("log", f"{email} 重复，已跳过")
                    continue

                known_emails.add(email)
                batch.append(email)
                post("generated_email", email)

            if len(batch) < current_batch_size:
                post(
                    "log",
                    f"第 {batch_number} 批只生成了 {len(batch)} 个唯一邮箱，尝试次数 {attempts}",
                )

            remaining -= current_batch_size
            generated_total += len(batch)

            if options.save_output:
                append_emails(options.output_file, batch)
                if batch:
                    post(
                        "log",
                        f"第 {batch_number} 批已保存 {len(batch)} 个到 {options.output_file}",
                    )

            post(
                "status",
                f"第 {batch_number} 批完成：成功 {len(batch)} 个，剩余 {remaining} 个",
            )
            post("log", f"第 {batch_number} 批完成：成功 {len(batch)} 个")

            if remaining > 0 and not stop_event.is_set():
                next_batch_at = datetime.datetime.now() + datetime.timedelta(
                    seconds=delay_seconds
                )
                post(
                    "log",
                    f"等待 {options.batch_delay_minutes:g} 分钟，下一批预计 {next_batch_at:%Y-%m-%d %H:%M:%S} 开始",
                )
                if not await wait_with_stop(delay_seconds, post, stop_event):
                    break

            batch_number += 1

    if stop_event.is_set():
        post("status", f"已停止：本次成功生成 {generated_total} 个")
        post("log", f"任务已停止：本次成功生成 {generated_total} 个")
    else:
        post("status", f"全部完成：本次成功生成 {generated_total} 个")
        post("log", f"全部完成：本次成功生成 {generated_total} 个")


async def run_list_job(
    options: ListOptions,
    post: Callable[[str, Any], None],
) -> None:
    cookies = read_cookie_file(options.cookie_file)
    pattern = re.compile(options.label_query) if options.label_query else None

    async with HideMyEmail(cookies=cookies) as client:
        post("status", "正在读取邮箱列表")
        response = await client.list_email()

    if not is_success_response(response):
        raise RuntimeError(f"读取列表失败：{response_error(response)}")

    rows = []
    for row in response.get("result", {}).get("hmeEmails", []):
        label = row.get("label", "")
        if row.get("isActive") != options.active:
            continue
        if pattern and not pattern.search(label):
            continue

        rows.append(
            (
                label,
                row.get("hme", ""),
                format_timestamp(row.get("createTimestamp", 0)),
                str(row.get("isActive", "")),
            )
        )

    post("list_rows", rows)
    post("status", f"列表读取完成：{len(rows)} 条")
    post("log", f"列表读取完成：{len(rows)} 条")


class HideMyEmailApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1080x760")
        self.minsize(920, 640)

        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.generated_count = 0

        base_dir = Path.cwd()
        self.label_var = tk.StringVar(value="batch")
        self.count_var = tk.StringVar(value=str(DEFAULT_BATCH_SIZE))
        self.batch_size_var = tk.StringVar(value=str(DEFAULT_BATCH_SIZE))
        self.delay_var = tk.StringVar(value=str(DEFAULT_BATCH_DELAY_MINUTES))
        self.cookie_file_var = tk.StringVar(value=str(base_dir / DEFAULT_COOKIE_FILENAME))
        self.output_file_var = tk.StringVar(value=str(base_dir / DEFAULT_EMAIL_FILENAME))
        self.save_output_var = tk.BooleanVar(value=True)
        self.label_query_var = tk.StringVar()
        self.status_var = tk.StringVar(value="就绪")

        self._configure_style()
        self._build_layout()
        self.after(POLL_INTERVAL_MS, self._process_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_style(self) -> None:
        self.style = ttk.Style(self)
        if "vista" in self.style.theme_names():
            self.style.theme_use("vista")
        self.style.configure("Title.TLabel", font=("Microsoft YaHei UI", 15, "bold"))
        self.style.configure("Status.TLabel", font=("Microsoft YaHei UI", 10))
        self.style.configure("Primary.TButton", font=("Microsoft YaHei UI", 10, "bold"))

    def _build_layout(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        header = ttk.Frame(self, padding=(16, 14, 16, 8))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)

        ttk.Label(header, text=APP_TITLE, style="Title.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(header, textvariable=self.status_var, style="Status.TLabel").grid(
            row=0, column=1, sticky="e"
        )

        body = ttk.PanedWindow(self, orient=tk.VERTICAL)
        body.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 12))

        top = ttk.Frame(body)
        bottom = ttk.Frame(body)
        body.add(top, weight=4)
        body.add(bottom, weight=2)

        top.columnconfigure(0, weight=0)
        top.columnconfigure(1, weight=1)
        top.rowconfigure(0, weight=1)

        self._build_controls(top)
        self._build_tables(top)
        self._build_log(bottom)

    def _build_controls(self, parent: ttk.Frame) -> None:
        controls_outer = ttk.Frame(parent, padding=(0, 0, 14, 0))
        controls_outer.grid(row=0, column=0, sticky="nsw")
        controls_outer.columnconfigure(0, weight=1)
        controls_outer.rowconfigure(0, weight=1)

        canvas = tk.Canvas(
            controls_outer,
            borderwidth=0,
            highlightthickness=0,
            width=580,
        )
        scrollbar = ttk.Scrollbar(
            controls_outer, orient=tk.VERTICAL, command=canvas.yview
        )
        controls = ttk.Frame(canvas)
        controls_window = canvas.create_window((0, 0), window=controls, anchor="nw")

        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        controls.columnconfigure(1, weight=1)

        def update_scroll_region(_event: tk.Event) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))

        def update_controls_width(event: tk.Event) -> None:
            canvas.itemconfigure(controls_window, width=event.width)

        controls.bind("<Configure>", update_scroll_region)
        canvas.bind("<Configure>", update_controls_width)

        rows = [
            ("标签", self.label_var),
            ("总数量", self.count_var),
            ("每批数量", self.batch_size_var),
            ("批次间隔(分钟)", self.delay_var),
            ("列表标签过滤", self.label_query_var),
        ]
        for row_index, (label, variable) in enumerate(rows):
            ttk.Label(controls, text=label).grid(
                row=row_index, column=0, sticky="w", pady=4
            )
            ttk.Entry(controls, textvariable=variable, width=28).grid(
                row=row_index, column=1, sticky="ew", pady=4
            )

        file_row = len(rows)
        ttk.Label(controls, text="Cookie 文件").grid(
            row=file_row, column=0, sticky="w", pady=4
        )
        ttk.Entry(controls, textvariable=self.cookie_file_var, width=28).grid(
            row=file_row, column=1, sticky="ew", pady=4
        )
        ttk.Button(controls, text="选择", command=self._choose_cookie_file).grid(
            row=file_row, column=2, sticky="ew", padx=(6, 0), pady=4
        )

        output_row = file_row + 1
        ttk.Label(controls, text="输出文件").grid(
            row=output_row, column=0, sticky="w", pady=4
        )
        ttk.Entry(controls, textvariable=self.output_file_var, width=28).grid(
            row=output_row, column=1, sticky="ew", pady=4
        )
        ttk.Button(controls, text="选择", command=self._choose_output_file).grid(
            row=output_row, column=2, sticky="ew", padx=(6, 0), pady=4
        )

        ttk.Checkbutton(
            controls, text="保存到文件", variable=self.save_output_var
        ).grid(row=output_row + 1, column=1, sticky="w", pady=(2, 10))

        self.progress = ttk.Progressbar(
            controls, orient=tk.HORIZONTAL, mode="determinate", maximum=1
        )
        self.progress.grid(
            row=output_row + 2, column=0, columnspan=3, sticky="ew", pady=(0, 10)
        )

        self.start_button = ttk.Button(
            controls,
            text="开始生成",
            command=self._start_generate,
            style="Primary.TButton",
        )
        self.start_button.grid(
            row=output_row + 3, column=0, columnspan=3, sticky="ew", pady=4
        )

        self.stop_button = ttk.Button(
            controls, text="停止", command=self._stop_worker, state=tk.DISABLED
        )
        self.stop_button.grid(
            row=output_row + 4, column=0, columnspan=3, sticky="ew", pady=4
        )

        ttk.Button(
            controls, text="读取启用列表", command=lambda: self._start_list(active=True)
        ).grid(row=output_row + 5, column=0, columnspan=3, sticky="ew", pady=(14, 4))
        ttk.Button(
            controls, text="读取停用列表", command=lambda: self._start_list(active=False)
        ).grid(row=output_row + 6, column=0, columnspan=3, sticky="ew", pady=4)
        ttk.Button(controls, text="复制选中邮箱", command=self._copy_selected_email).grid(
            row=output_row + 7, column=0, columnspan=3, sticky="ew", pady=(14, 4)
        )
        ttk.Button(controls, text="打开输出文件", command=self._open_output_file).grid(
            row=output_row + 8, column=0, columnspan=3, sticky="ew", pady=4
        )

    def _build_tables(self, parent: ttk.Frame) -> None:
        notebook = ttk.Notebook(parent)
        notebook.grid(row=0, column=1, sticky="nsew")

        generated_frame = ttk.Frame(notebook, padding=8)
        list_frame = ttk.Frame(notebook, padding=8)
        notebook.add(generated_frame, text="本次生成")
        notebook.add(list_frame, text="邮箱列表")

        self.generated_tree = self._make_tree(
            generated_frame,
            columns=("email", "time"),
            headings=("邮箱", "时间"),
            widths=(420, 180),
        )
        self.list_tree = self._make_tree(
            list_frame,
            columns=("label", "email", "created", "active"),
            headings=("标签", "邮箱", "创建时间", "启用"),
            widths=(180, 320, 190, 70),
        )

    def _make_tree(
        self,
        parent: ttk.Frame,
        columns: tuple[str, ...],
        headings: tuple[str, ...],
        widths: tuple[int, ...],
    ) -> ttk.Treeview:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)

        tree = ttk.Treeview(parent, columns=columns, show="headings")
        for column, heading, width in zip(columns, headings, widths):
            tree.heading(column, text=heading)
            tree.column(column, width=width, anchor="w")

        scrollbar = ttk.Scrollbar(parent, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        return tree

    def _build_log(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)

        log_frame = ttk.LabelFrame(parent, text="日志", padding=8)
        log_frame.grid(row=0, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_text = tk.Text(
            log_frame,
            height=10,
            wrap="word",
            state=tk.DISABLED,
            font=("Consolas", 10),
        )
        scrollbar = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

    def _choose_cookie_file(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 Cookie 文件",
            filetypes=(("Text files", "*.txt"), ("All files", "*.*")),
        )
        if path:
            self.cookie_file_var.set(path)

    def _choose_output_file(self) -> None:
        path = filedialog.asksaveasfilename(
            title="选择输出文件",
            defaultextension=".txt",
            filetypes=(("Text files", "*.txt"), ("All files", "*.*")),
        )
        if path:
            self.output_file_var.set(path)

    def _validate_generate_options(self) -> Optional[GenerateOptions]:
        label = self.label_var.get().strip()
        if not label:
            messagebox.showerror(APP_TITLE, "标签不能为空")
            return None

        try:
            count = int(self.count_var.get())
            batch_size = int(self.batch_size_var.get())
            batch_delay_minutes = float(self.delay_var.get())
        except ValueError:
            messagebox.showerror(APP_TITLE, "数量和间隔必须是数字")
            return None

        if count < 1:
            messagebox.showerror(APP_TITLE, "总数量必须大于 0")
            return None
        if batch_size < 1:
            messagebox.showerror(APP_TITLE, "每批数量必须大于 0")
            return None
        if batch_delay_minutes < 0:
            messagebox.showerror(APP_TITLE, "批次间隔不能小于 0")
            return None

        cookie_file = Path(self.cookie_file_var.get().strip())
        output_file = Path(self.output_file_var.get().strip())
        if self.save_output_var.get() and not str(output_file):
            messagebox.showerror(APP_TITLE, "输出文件不能为空")
            return None

        return GenerateOptions(
            label=label,
            count=count,
            batch_size=batch_size,
            batch_delay_minutes=batch_delay_minutes,
            cookie_file=cookie_file,
            output_file=output_file,
            save_output=self.save_output_var.get(),
        )

    def _validate_list_options(self, active: bool) -> Optional[ListOptions]:
        label_query = self.label_query_var.get().strip()
        if label_query:
            try:
                re.compile(label_query)
            except re.error as exc:
                messagebox.showerror(APP_TITLE, f"列表标签过滤不是有效正则：{exc}")
                return None

        return ListOptions(
            cookie_file=Path(self.cookie_file_var.get().strip()),
            label_query=label_query,
            active=active,
        )

    def _start_generate(self) -> None:
        if self._is_busy():
            messagebox.showinfo(APP_TITLE, "当前任务还在运行")
            return

        options = self._validate_generate_options()
        if options is None:
            return

        self.generated_count = 0
        self.progress.configure(maximum=options.count, value=0)
        for item in self.generated_tree.get_children():
            self.generated_tree.delete(item)

        self._set_busy(True)
        self.stop_event.clear()
        self._append_log("生成任务已启动")
        self.worker = threading.Thread(
            target=self._run_generate_thread,
            args=(options,),
            daemon=True,
        )
        self.worker.start()

    def _start_list(self, active: bool) -> None:
        if self._is_busy():
            messagebox.showinfo(APP_TITLE, "当前任务还在运行")
            return

        options = self._validate_list_options(active)
        if options is None:
            return

        self._set_busy(True)
        self.stop_event.clear()
        self._append_log("列表读取任务已启动")
        self.worker = threading.Thread(
            target=self._run_list_thread,
            args=(options,),
            daemon=True,
        )
        self.worker.start()

    def _run_generate_thread(self, options: GenerateOptions) -> None:
        try:
            asyncio.run(run_generate_job(options, self._post_event, self.stop_event))
        except Exception as exc:
            self._post_event("error", str(exc))
        finally:
            self._post_event("done", None)

    def _run_list_thread(self, options: ListOptions) -> None:
        try:
            asyncio.run(run_list_job(options, self._post_event))
        except Exception as exc:
            self._post_event("error", str(exc))
        finally:
            self._post_event("done", None)

    def _post_event(self, kind: str, payload: Any = None) -> None:
        self.events.put((kind, payload))

    def _process_events(self) -> None:
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break

            if kind == "log":
                self._append_log(str(payload))
            elif kind == "status":
                self.status_var.set(str(payload))
            elif kind == "waiting":
                self.status_var.set(f"等待下一批：剩余 {self._format_seconds(payload)}")
            elif kind == "generated_email":
                self._add_generated_email(str(payload))
            elif kind == "list_rows":
                self._show_list_rows(payload)
            elif kind == "error":
                self.status_var.set("任务失败")
                self._append_log(f"错误：{payload}")
                messagebox.showerror(APP_TITLE, str(payload))
            elif kind == "done":
                self._set_busy(False)

        self.after(POLL_INTERVAL_MS, self._process_events)

    def _add_generated_email(self, email: str) -> None:
        created_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.generated_tree.insert("", tk.END, values=(email, created_at))
        self.generated_count += 1
        self.progress.configure(value=self.generated_count)

    def _show_list_rows(self, rows: list[tuple[str, str, str, str]]) -> None:
        for item in self.list_tree.get_children():
            self.list_tree.delete(item)
        for row in rows:
            self.list_tree.insert("", tk.END, values=row)

    def _append_log(self, message: str) -> None:
        timestamp = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{timestamp}] {message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _copy_selected_email(self) -> None:
        email = self._selected_email_from_tree(self.generated_tree, "email")
        if email is None:
            email = self._selected_email_from_tree(self.list_tree, "email")
        if email is None:
            messagebox.showinfo(APP_TITLE, "请先选中一个邮箱")
            return

        self.clipboard_clear()
        self.clipboard_append(email)
        self._append_log(f"已复制：{email}")

    def _selected_email_from_tree(
        self, tree: ttk.Treeview, email_column: str
    ) -> Optional[str]:
        selection = tree.selection()
        if not selection:
            return None

        values = tree.item(selection[0], "values")
        columns = list(tree["columns"])
        try:
            index = columns.index(email_column)
        except ValueError:
            return None
        if index >= len(values):
            return None
        return str(values[index])

    def _open_output_file(self) -> None:
        output_file = Path(self.output_file_var.get().strip())
        if not output_file.exists():
            messagebox.showinfo(APP_TITLE, f"输出文件不存在：{output_file}")
            return
        os.startfile(output_file)

    def _stop_worker(self) -> None:
        if self._is_busy():
            self.stop_event.set()
            self.status_var.set("正在停止，当前请求完成后退出")
            self._append_log("已请求停止")

    def _set_busy(self, busy: bool) -> None:
        self.start_button.configure(state=tk.DISABLED if busy else tk.NORMAL)
        self.stop_button.configure(state=tk.NORMAL if busy else tk.DISABLED)
        if not busy and self.status_var.get().startswith("正在"):
            self.status_var.set("就绪")

    def _is_busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _on_close(self) -> None:
        if self._is_busy() and not messagebox.askokcancel(
            APP_TITLE, "任务还在运行，确定关闭吗？"
        ):
            return
        self.stop_event.set()
        self.destroy()

    @staticmethod
    def _format_seconds(seconds: int) -> str:
        minutes, remainder = divmod(max(0, int(seconds)), 60)
        return f"{minutes:02d}:{remainder:02d}"


def close_mutex(mutex: Optional[int]) -> None:
    if mutex and sys.platform == "win32":
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(mutex)


def main() -> None:
    mutex = create_single_instance_mutex()
    if sys.platform == "win32" and mutex is None:
        return

    app = HideMyEmailApp()
    try:
        app.mainloop()
    finally:
        close_mutex(mutex)


if __name__ == "__main__":
    main()
