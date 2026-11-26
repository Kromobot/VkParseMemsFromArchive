"""Tkinter desktop UI for browsing dialogs and observing the media queue."""

from __future__ import annotations

import argparse
import os
import queue
import shutil
import sys
import threading
import traceback
import webbrowser
from argparse import ArgumentParser
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

import customtkinter as ctk
from PIL import Image, ImageTk, UnidentifiedImageError

from .controller import DEFAULT_MAX_WORKERS, CollectorController
from .cookies import (
    CookieSource,
    available_labels,
    normalize_choice,
    prepare_staging,
    resolve_cookie_source,
)
from .domain import CandidateKind, Conversation, JobStatus
from .storage import CandidateRow, CollectorStore
from .tags import Tag
from .ui_shell import BROWSER_CHOICES, COLORS, build_shell, secondary_button

_WORKING = {JobStatus.CHECKING, JobStatus.DOWNLOADING, JobStatus.COMPRESSING}
_ACTIVE = {JobStatus.QUEUED} | _WORKING
_SUCCESS = {JobStatus.READY, JobStatus.DUPLICATE}

#: Shown in the inspector so the double-click shortcut is discoverable.
_OPEN_HINT = "Двойной клик по «Объект» — открыть файл, по ссылке — открыть страницу"

# A Tk table row costs roughly a millisecond to insert and a thumbnail about
# five, so showing a whole collection of tens of thousands at once froze the
# window for about a minute. Rows are capped, and only the first screenful gets
# a real picture; the rest keep the per-kind placeholder.
VIEW_ROW_LIMIT = 500
VIEW_THUMBNAIL_LIMIT = 60


def browser_cookie_source(label: str) -> str | None:
    """Translate a readable menu label into the browser id the resolver expects."""

    if label in BROWSER_CHOICES:
        return BROWSER_CHOICES[label]
    return normalize_choice(label)


def default_browser_label(labels: dict[str, str]) -> str:
    """Prefer a browser that is actually installed, falling back to no cookies."""
    for browser_id in ("yandex", "chrome", "edge"):
        if browser_id in labels:
            return labels[browser_id]
    return labels.get("none", "Без cookies")


def _resolve_and_describe(browser_id: str, work_root: Path | None = None) -> tuple[CookieSource, str]:
    """Read cookies and the manual-copy instructions; runs off the UI thread.

    Returns a source already stripped of a dead VK session: sending one makes VK
    refuse every video, so it is better to look like a visitor than to look like
    an expired login.
    """
    _, steps = prepare_staging(browser_id)
    source = resolve_cookie_source(browser_id, work_root=work_root)
    if source.applied and source.session_valid is False:
        source = _without_vk_session(source, work_root)
    return source, steps


def _without_vk_session(source: CookieSource, work_root: Path | None) -> CookieSource:
    """A source that keeps every cookie except the rejected VK session.

    The jar is filtered in memory and handed on as is; the stripped copy on disk
    is a mirror for the user to inspect, never something the run reads back.
    """
    replacement = source.without_session()
    if replacement is source:
        return source
    root = work_root or (Path.cwd() / "output" / ".work")
    replacement.write_cookie_file(root / "cookies-vk-anonymous.txt")
    source.close()
    return replacement


@dataclass(frozen=True, slots=True)
class StatusPresentation:
    label: str
    tone: str


_STATUS_PRESENTATIONS = {
    JobStatus.QUEUED: StatusPresentation("В очереди", "muted"),
    JobStatus.CHECKING: StatusPresentation("Проверка", "info"),
    JobStatus.DOWNLOADING: StatusPresentation("Скачивание", "info"),
    JobStatus.COMPRESSING: StatusPresentation("Сжатие", "warning"),
    JobStatus.READY: StatusPresentation("Готово", "success"),
    JobStatus.DUPLICATE: StatusPresentation("Дубль", "success"),
    JobStatus.DEAD: StatusPresentation("Ссылка недоступна", "danger"),
    JobStatus.AUTH_REQUIRED: StatusPresentation("Нужен вход", "danger"),
    JobStatus.GEO_BLOCKED: StatusPresentation("Недоступно в регионе", "danger"),
    JobStatus.RATE_LIMITED: StatusPresentation("Лимит запросов", "warning"),
    JobStatus.UNSUPPORTED: StatusPresentation("Не поддерживается", "danger"),
    JobStatus.TOO_LONG: StatusPresentation("Длиннее 90 секунд", "warning"),
    JobStatus.TOO_LARGE: StatusPresentation("Слишком большой", "warning"),
    JobStatus.INVALID_MEDIA: StatusPresentation("Неверный формат", "danger"),
    JobStatus.QUARANTINED: StatusPresentation("Карантин", "warning"),
}


def status_presentation(status: JobStatus) -> StatusPresentation:
    return _STATUS_PRESENTATIONS[status]


def dashboard_counts(statuses: list[JobStatus]) -> dict[str, int]:
    """Split the queue from real work, so "В работе" can fall back to zero.

    Counting ``queued`` as work in progress made the card sit at the size of the
    whole backlog and never go down while the run was healthy.
    """
    return {
        "total": len(statuses),
        "ready": sum(status in _SUCCESS for status in statuses),
        "queued": sum(status is JobStatus.QUEUED for status in statuses),
        "working": sum(status in _WORKING for status in statuses),
        "issues": sum(status not in _ACTIVE | _SUCCESS for status in statuses),
    }


def counted_statuses(counts: Mapping[JobStatus, int]) -> list[JobStatus]:
    """Expand a status histogram so both views share one set of counting rules."""
    return [status for status, count in counts.items() for _ in range(count)]


def matches_search(value: str, query: str) -> bool:
    normalized = query.strip().casefold()
    return not normalized or normalized in value.casefold()


def progress_bar_text(value: float, *, width: int = 10) -> str:
    value = max(0.0, min(1.0, value))
    filled = round(value * width)
    # One decimal: with 23 000 objects in the queue a whole percent is minutes
    # of work, so a rounded number sat at "0%" long enough to look like a hang.
    return f"{'█' * filled}{'░' * (width - filled)} {value * 100:.1f}%"


def dependency_check() -> dict[str, bool]:
    return {
        "python_3_12": sys.version_info[:2] == (3, 12),
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "ffprobe": shutil.which("ffprobe") is not None,
        "tkinter": tk.TkVersion >= 8.6,
    }


class BusyDialog(ctk.CTkToplevel):
    """Blocking "работаю" window shown while a background thread does the work.

    Reading a browser cookie database or resolving a large queue must stay off
    the Tk main thread: while it ran there, the window stopped repainting and
    looked frozen, with nothing to tell the user anything was happening.
    """

    def __init__(self, parent: tk.Misc, title: str, message: str) -> None:
        super().__init__(parent)
        self.title(title)
        self.geometry("460x150")
        self.resizable(False, False)
        self.configure(fg_color=COLORS["window"])
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", lambda: None)
        ctk.CTkLabel(
            self,
            text=message,
            text_color=COLORS["text"],
            font=ctk.CTkFont(size=15, weight="bold"),
        ).pack(anchor="w", padx=26, pady=(24, 10))
        self.progress_bar = ctk.CTkProgressBar(
            self,
            height=10,
            corner_radius=5,
            fg_color=COLORS["surface_3"],
            progress_color=COLORS["accent"],
        )
        self.progress_bar.pack(fill="x", padx=26)
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start()


def run_on_background(
    parent: tk.Misc,
    *,
    title: str,
    message: str,
    work: Callable[[], Any],
    on_done: Callable[[Any], None],
) -> None:
    """Run ``work`` off the UI thread, then report the result on it."""
    dialog = BusyDialog(parent, title, message)
    outcome: queue.Queue[tuple[str, Any]] = queue.Queue()

    def task() -> None:
        try:
            outcome.put(("result", work()))
        except Exception as error:  # noqa: BLE001 - reported to the user, not swallowed
            outcome.put(("error", error))

    threading.Thread(target=task, daemon=True, name="ui-background").start()

    def poll() -> None:
        try:
            kind, payload = outcome.get_nowait()
        except queue.Empty:
            parent.after(60, poll)
            return
        dialog.grab_release()
        dialog.destroy()
        if kind == "error":
            messagebox.showerror(title, f"{type(payload).__name__}: {payload}", parent=parent)
            return
        on_done(payload)

    parent.after(60, poll)


class ImportProgressDialog(ctk.CTkToplevel):
    def __init__(self, parent: tk.Misc, stage: str) -> None:
        super().__init__(parent)
        self.title("Импорт архива")
        self.geometry("480x210")
        self.resizable(False, False)
        self.configure(fg_color=COLORS["window"])
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", lambda: None)
        ctk.CTkLabel(
            self,
            text="Обрабатываю архив ВК",
            text_color=COLORS["text"],
            font=ctk.CTkFont(size=21, weight="bold"),
        ).pack(anchor="w", padx=28, pady=(28, 4))
        self.stage_label = ctk.CTkLabel(
            self,
            text=stage,
            text_color=COLORS["muted"],
            font=ctk.CTkFont(size=13),
        )
        self.stage_label.pack(anchor="w", padx=28)
        self.progress_bar = ctk.CTkProgressBar(
            self,
            height=10,
            corner_radius=5,
            fg_color=COLORS["surface_3"],
            progress_color=COLORS["accent"],
        )
        self.progress_bar.pack(fill="x", padx=28, pady=(24, 8))
        self.progress_bar.set(0)
        self.progress_label = ctk.CTkLabel(
            self,
            text="Подготовка…",
            text_color=COLORS["muted"],
            font=ctk.CTkFont(size=12),
        )
        self.progress_label.pack(anchor="e", padx=28)

    def update_progress(self, done: int, total: int) -> None:
        ratio = done / total if total else 0
        self.progress_bar.set(max(0.0, min(1.0, ratio)))
        self.progress_label.configure(text=f"{done:,} из {total:,} страниц".replace(",", " "))


class DialogChooser(ctk.CTkToplevel):
    def __init__(self, parent: tk.Misc, conversations: list[Conversation]) -> None:
        super().__init__(parent)
        self.title("Выберите диалоги")
        parent.update_idletasks()
        width, height = 1360, 880
        x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(620, 480)
        self.configure(fg_color=COLORS["window"])
        self.transient(parent)
        self.grab_set()
        self.result: set[str] | None = None
        self._message_sort_descending = True
        ctk.CTkLabel(
            self,
            text="Выберите диалоги",
            text_color=COLORS["text"],
            font=ctk.CTkFont(size=24, weight="bold"),
        ).pack(anchor="w", padx=24, pady=(24, 2))
        ctk.CTkLabel(
            self,
            text="Отметьте личные диалоги, из которых нужно собрать медиа. Ctrl и Shift работают.",
            text_color=COLORS["muted"],
            font=ctk.CTkFont(size=13),
        ).pack(anchor="w", padx=24, pady=(0, 16))
        frame = ctk.CTkFrame(self, corner_radius=14, fg_color=COLORS["surface"])
        frame.pack(fill="both", expand=True, padx=24)
        self.tree = ttk.Treeview(
            frame,
            columns=("messages",),
            selectmode="extended",
            style="Queue.Treeview",
        )
        self.tree.heading("#0", text="Диалог")
        self.tree.heading("messages", text="Сообщений ↓", command=self._sort_by_messages)
        self.tree.column("#0", width=450)
        self.tree.column("messages", width=100, anchor="e")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=10)
        scrollbar.pack(side="right", fill="y", padx=(0, 10), pady=10)
        for conversation in sorted(
            conversations,
            key=lambda item: (-item.message_count, item.title.casefold()),
        ):
            self.tree.insert(
                "",
                "end",
                iid=conversation.conversation_id,
                text=conversation.title,
                values=(conversation.message_count,),
            )
        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(fill="x", padx=24, pady=20)
        secondary_button(buttons, "Выбрать все", self._select_all, 126).pack(side="left")
        secondary_button(buttons, "Отмена", self.destroy, 96).pack(side="right")
        ctk.CTkButton(
            buttons,
            text="Импортировать",
            command=self._accept,
            width=158,
            height=38,
            corner_radius=9,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            font=ctk.CTkFont(weight="bold"),
        ).pack(side="right", padx=8)

    def _sort_by_messages(self) -> None:
        self._message_sort_descending = not self._message_sort_descending
        rows = sorted(
            self.tree.get_children(),
            key=lambda item_id: (
                int(self.tree.set(item_id, "messages")),
                self.tree.item(item_id, "text").casefold(),
            ),
            reverse=self._message_sort_descending,
        )
        for index, item_id in enumerate(rows):
            self.tree.move(item_id, "", index)
        arrow = "↓" if self._message_sort_descending else "↑"
        self.tree.heading("messages", text=f"Сообщений {arrow}")

    def _select_all(self) -> None:
        self.tree.selection_set(self.tree.get_children())

    def _accept(self) -> None:
        selected = set(self.tree.selection())
        if not selected:
            messagebox.showwarning("Диалоги", "Выберите хотя бы один диалог", parent=self)
            return
        self.result = selected
        self.destroy()


class TagManagerDialog(ctk.CTkToplevel):
    def __init__(
        self,
        parent: tk.Misc,
        store: CollectorStore,
        on_change: Callable[[int | None, int | None], None],
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.on_change = on_change
        self.name = tk.StringVar()
        self.title("Управление тегами")
        self.geometry("560x460")
        self.minsize(480, 380)
        self.configure(fg_color=COLORS["window"])
        self.transient(parent)
        self.grab_set()

        ctk.CTkLabel(
            self,
            text="Теги",
            text_color=COLORS["text"],
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(anchor="w", padx=22, pady=(22, 10))
        table = ctk.CTkFrame(self, corner_radius=12, fg_color=COLORS["surface"])
        table.pack(fill="both", expand=True, padx=22)
        self.tree = ttk.Treeview(
            table,
            columns=("name", "count"),
            show="headings",
            selectmode="browse",
            style="Queue.Treeview",
        )
        self.tree.heading("name", text="Тег")
        self.tree.heading("count", text="Объектов")
        self.tree.column("name", width=330, stretch=True)
        self.tree.column("count", width=110, anchor="e", stretch=False)
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=10)
        scrollbar.pack(side="right", fill="y", padx=(0, 10), pady=10)

        controls = ctk.CTkFrame(self, fg_color="transparent")
        controls.pack(fill="x", padx=22, pady=18)
        self.name_entry = ctk.CTkEntry(
            controls,
            textvariable=self.name,
            height=36,
            border_color=COLORS["border"],
            fg_color=COLORS["surface_2"],
        )
        self.name_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.name_entry.bind("<Return>", lambda _event: self._create_tag())
        secondary_button(controls, "Создать", self._create_tag, 86).pack(side="left", padx=(0, 6))
        secondary_button(controls, "Переименовать", self._rename_selected, 132).pack(side="left", padx=(0, 6))
        secondary_button(controls, "Удалить", self._delete_selected, 86).pack(side="left")
        self._refresh()

    def _refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for tag in self.store.list_tags():
            self.tree.insert("", "end", iid=str(tag.tag_id), values=(tag.name, tag.assignment_count))

    def _rename_selected(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        try:
            source_id = int(selected[0])
            result = self.store.rename_tag(source_id, self.name.get())
        except ValueError as exc:
            messagebox.showerror("Теги", str(exc), parent=self)
            return
        self._refresh()
        self.on_change(source_id, result.tag_id)

    def _create_tag(self) -> None:
        try:
            result = self.store.create_tag(self.name.get())
        except ValueError as exc:
            messagebox.showerror("Теги", str(exc), parent=self)
            return
        self._refresh()
        self.on_change(None, result.tag_id)

    def _delete_selected(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        tag_id = int(selected[0])
        tag = next((item for item in self.store.list_tags() if item.tag_id == tag_id), None)
        if tag is None:
            self._refresh()
            return
        if not messagebox.askyesno(
            "Удаление тега",
            f"Удалить тег «{tag.name}»?",
            parent=self,
        ):
            return
        self.store.delete_tag(tag_id)
        self._refresh()
        self.on_change(tag_id, None)


class TagFilterDialog(ctk.CTkToplevel):
    def __init__(self, parent: tk.Misc, tags: list[Tag], selected_ids: set[int]) -> None:
        super().__init__(parent)
        self.result: set[int] | None = None
        self.variables: dict[int, tk.BooleanVar] = {}
        self.title("Фильтр по тегам")
        self.geometry("440x520")
        self.minsize(380, 360)
        self.configure(fg_color=COLORS["window"])
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        ctk.CTkLabel(
            self,
            text="Фильтр по тегам",
            text_color=COLORS["text"],
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(anchor="w", padx=22, pady=(22, 4))
        ctk.CTkLabel(
            self,
            text="Объект должен содержать все выбранные теги",
            text_color=COLORS["muted"],
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=22, pady=(0, 12))
        self.tag_list = ctk.CTkScrollableFrame(
            self,
            corner_radius=12,
            fg_color=COLORS["surface"],
        )
        self.tag_list.pack(fill="both", expand=True, padx=22)
        for tag in tags:
            variable = tk.BooleanVar(value=tag.tag_id in selected_ids)
            self.variables[tag.tag_id] = variable
            ctk.CTkCheckBox(
                self.tag_list,
                text=f"{tag.name}  ({tag.assignment_count})",
                variable=variable,
                text_color=COLORS["text"],
                fg_color=COLORS["accent"],
                hover_color=COLORS["accent_hover"],
            ).pack(fill="x", padx=8, pady=6)

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(fill="x", padx=22, pady=18)
        secondary_button(buttons, "Отмена", self._cancel, 92).pack(side="right")
        secondary_button(buttons, "Сбросить", self._reset, 104).pack(side="right", padx=8)
        ctk.CTkButton(
            buttons,
            text="Применить",
            command=self._apply,
            width=118,
            height=38,
            corner_radius=9,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
        ).pack(side="right")

    def _apply(self) -> None:
        self.result = {tag_id for tag_id, variable in self.variables.items() if variable.get()}
        self.destroy()

    def _reset(self) -> None:
        self.result = set()
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


class ImageCache:
    """Bounded cache of Tk images.

    Every ``PhotoImage`` costs a GDI bitmap on Windows, and the whole collection
    can hold tens of thousands of candidates, so an unbounded cache ends in
    "Fail to allocate bitmap". Least recently used entries are dropped, except
    the per-kind placeholders, which are shared by many rows.
    """

    def __init__(self, limit: int = 400) -> None:
        self.limit = limit
        self._items: dict[str, Any] = {}
        self._order: list[str] = []
        self._pinned: set[str] = set()

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, key: str) -> bool:
        return key in self._items

    def get(self, key: str, default: Any = None) -> Any:
        if key not in self._items:
            return default
        self._touch(key)
        return self._items[key]

    def pin(self, key: str, value: Any) -> None:
        """Store a value that must never be evicted."""
        self._items[key] = value
        self._pinned.add(key)
        self._touch(key)

    def put(self, key: str, value: Any) -> None:
        self._items[key] = value
        self._touch(key)
        self._evict()

    def clear(self) -> None:
        """Drop cached bitmaps so Tk can reuse their GDI objects."""
        for key in [key for key in self._items if key not in self._pinned]:
            self._release(key)

    def _touch(self, key: str) -> None:
        if key in self._order:
            self._order.remove(key)
        self._order.append(key)

    def _evict(self) -> None:
        while len(self._items) > self.limit:
            oldest = next((key for key in self._order if key not in self._pinned), None)
            if oldest is None:
                return
            self._release(oldest)

    def _release(self, key: str) -> None:
        self._items.pop(key, None)
        if key in self._order:
            self._order.remove(key)


class CollectorApp:
    def __init__(
        self,
        root: ctk.CTk,
        output_root: Path,
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        self.root = root
        self.root.title("Мемотека ВК")
        self.root.geometry("1500x900")
        self.root.minsize(1180, 720)
        self.root.configure(fg_color=COLORS["window"])
        self.controller = CollectorController(output_root)
        self.output_root = output_root
        self.max_workers = max_workers
        self.archive_path = tk.StringVar()
        self.output_path = tk.StringVar(value=str(output_root))
        self.browser_labels = available_labels()
        self.browser = tk.StringVar(value=default_browser_label(self.browser_labels))
        self.status_text = tk.StringVar(value="Выберите официальный ZIP-архив ВК")
        # Announced once per run, so a refresh loop cannot keep rewriting it.
        self._completion_announced = False
        self.dialog_search = tk.StringVar()
        self.candidate_search = tk.StringVar()
        self.tag_name = tk.StringVar()
        self.active_tag_ids: set[int] = set()
        self.active_view = tk.StringVar(value="Медиа")
        self.current_dialog: str | None = None
        self.current_candidate: str | None = None
        self.paused = False
        self._hidden_rows_note = 0
        # Rows currently drawn in the tables, so a click opens the right file
        # without another database round trip.
        self._visible_rows: dict[str, CandidateRow] = {}
        self._cookie_source: CookieSource | None = None
        self._images = ImageCache()
        self._import_dialog: ImportProgressDialog | None = None
        self._import_thread: threading.Thread | None = None
        self._build()
        self._load_saved_state()
        self.root.after(150, self._poll_events)

    def _build(self) -> None:
        build_shell(self)

    def _load_saved_state(self) -> None:
        if not self.controller.store.list_candidates():
            return
        self._refresh_all()
        self.status_text.set("Сохранённая коллекция загружена")

    def _choose_output(self) -> None:
        selected = filedialog.askdirectory(initialdir=self.output_path.get(), parent=self.root)
        if selected:
            self.output_root = Path(selected)
            self.output_path.set(selected)
            self.controller = CollectorController(self.output_root)
            self._clear_views()
            self.archive_path.set("")

    def _choose_archive(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="Официальный архив данных ВК",
            filetypes=(("ZIP-архив", "*.zip"), ("Все файлы", "*.*")),
        )
        if not selected:
            return
        self._run_background_import(
            "Читаю список диалогов и считаю сообщения",
            lambda progress: self.controller.scan_archive(selected, progress),
            lambda conversations: self._choose_dialogs(selected, conversations),
        )

    def _choose_dialogs(self, archive_path: str, conversations: list[Conversation]) -> None:
        chooser = DialogChooser(self.root, conversations)
        self.root.wait_window(chooser)
        if not chooser.result:
            return
        selected_ids = set(chooser.result)
        self._run_background_import(
            "Ищу медиа и ссылки в выбранных диалогах",
            lambda progress: self.controller.prepare_dialogs(selected_ids, progress),
            lambda count: self._finish_archive_import(archive_path, count),
        )

    def _finish_archive_import(self, archive_path: str, count: int) -> None:
        self.archive_path.set(archive_path)
        self.status_text.set(f"Найдено {count} уникальных ссылок и медиа. Нажмите «Запустить».")
        self._refresh_all()

    def _run_background_import(
        self,
        stage: str,
        operation: Callable[[Callable[[int, int], None]], Any],
        on_success: Callable[[Any], None],
    ) -> None:
        if self._import_dialog is not None:
            return
        self._import_dialog = ImportProgressDialog(self.root, stage)
        self.status_text.set(stage)
        messages: queue.Queue[tuple[str, Any]] = queue.Queue()

        def report(done: int, total: int) -> None:
            messages.put(("progress", (done, total)))

        def work() -> None:
            try:
                result = operation(report)
            except Exception as exc:
                messages.put(("error", exc))
            else:
                messages.put(("result", result))

        self._import_thread = threading.Thread(
            target=work,
            daemon=True,
            name="archive-import",
        )
        self._import_thread.start()
        self.root.after(40, lambda: self._poll_background_import(messages, on_success))

    def _poll_background_import(
        self,
        messages: queue.Queue[tuple[str, Any]],
        on_success: Callable[[Any], None],
    ) -> None:
        terminal: tuple[str, Any] | None = None
        latest_progress: tuple[int, int] | None = None
        while True:
            try:
                kind, payload = messages.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                latest_progress = payload
            else:
                terminal = (kind, payload)
        if latest_progress and self._import_dialog is not None:
            self._import_dialog.update_progress(*latest_progress)
        if terminal is None:
            self.root.after(40, lambda: self._poll_background_import(messages, on_success))
            return
        kind, payload = terminal
        if self._import_dialog is not None:
            self._import_dialog.grab_release()
            self._import_dialog.destroy()
            self._import_dialog = None
        self._import_thread = None
        if kind == "error":
            self.status_text.set("Не удалось обработать архив")
            messagebox.showerror("Импорт архива", str(payload), parent=self.root)
            return
        on_success(payload)

    def _start(self) -> None:
        if not self.controller.store.list_candidates():
            messagebox.showinfo("Запуск", "Сначала выберите архив и диалоги", parent=self.root)
            return
        browser = browser_cookie_source(self.browser.get())
        # Cookies read by «Обновить куки» are reused as they are: the browser is
        # not contacted a second time.
        ready = self._cookie_source if self._cookie_source is not None and self._cookie_source.applied else None
        self._cookie_source = None
        self.status_text.set("Готовлю очередь…")
        run_on_background(
            self.root,
            title="Запуск",
            message="Читаю cookies и строю очередь…",
            work=lambda: self.controller.start(
                browser, max_workers=self.max_workers, cookie_source=ready
            ),
            on_done=self._started,
        )

    def _started(self, _result: object) -> None:
        notice = self.controller.notice()
        self._completion_announced = False
        self.status_text.set(notice or "Проверка и скачивание запущены")

    def _refresh_cookies(self) -> None:
        """Re-read the cookie source in the background, then report the outcome."""
        browser_id = browser_cookie_source(self.browser.get())
        if browser_id is None:
            self._cookie_source = None
            self.status_text.set("Выбрано «Без cookies» — видео качаются без входа в ВК")
            return
        self.status_text.set("Читаю cookies браузера…")
        run_on_background(
            self.root,
            title="Cookies браузера",
            message="Читаю cookies выбранного браузера…",
            work=lambda: _resolve_and_describe(browser_id, self.output_root / ".work"),
            on_done=self._cookies_read,
        )

    def _cookies_read(self, payload: tuple[CookieSource, str]) -> None:
        source, steps = payload
        if source.applied:
            # Kept so «Запустить» can hand it straight to the pipeline.
            previous, self._cookie_source = self._cookie_source, source
            if previous is not None and previous is not source:
                previous.close()
            self.status_text.set(source.notice())
            return
        source.close()
        self.status_text.set(f"Куки не применены: {source.reason}")
        messagebox.showwarning(
            "Куки браузера",
            f"{source.label}: {source.reason}\n\n{steps}",
            parent=self.root,
        )

    def _toggle_pause(self) -> None:
        """Pause or resume, and read the label back from the real runner state."""
        runner = self.controller.runner
        if not runner:
            return
        if runner.paused:
            runner.resume()
        else:
            runner.pause()
        self._refresh_pause_button()

    def _refresh_pause_button(self) -> None:
        """The label must never claim a pause that is not in effect."""
        runner = self.controller.runner
        paused = bool(runner and runner.paused)
        stopped = bool(runner and runner.stopping)
        self.paused = paused
        self.pause_button.configure(
            text="Продолжить" if paused else "Пауза",
            state="disabled" if stopped else "normal",
        )

    def _stop(self) -> None:
        if self.controller.runner:
            self.controller.runner.stop_after_current()
            self.status_text.set("Новые задания не запускаются; ожидаю текущие")
            self._refresh_pause_button()

    def _retry_failed(self) -> None:
        count = self.controller.store.requeue_failed()
        self.status_text.set(f"Возвращено в очередь: {count}. Нажмите «Запустить».")
        self._refresh_all()

    def _write_report(self) -> None:
        html_path, _ = self.controller.write_reports()
        self.status_text.set(f"Отчёт обновлён: {html_path}")

    def _open_output(self) -> None:
        self.output_root.mkdir(parents=True, exist_ok=True)
        os.startfile(self.output_root)  # type: ignore[attr-defined]

    def _clear_views(self) -> None:
        for tree in (self.dialog_tree, self.media_tree, self.links_tree):
            tree.delete(*tree.get_children())
        self._show_details(None)

    def _refresh_all(self) -> None:
        self._refresh_dialogs()
        self._refresh_queues()
        self._refresh_total_progress()
        self._refresh_tag_controls()

    def _refresh_dialogs(self) -> None:
        selected = self.dialog_tree.selection()
        self.dialog_tree.delete(*self.dialog_tree.get_children())
        all_candidates = self.controller.store.list_candidates()
        query = self.dialog_search.get()
        conversations = self.controller.store.list_conversations()
        per_conversation = self.controller.store.count_by_conversation()
        if matches_search("Все диалоги", query):
            self.dialog_tree.insert(
                "",
                "end",
                iid="all",
                text=f"◈  Все диалоги     {len(all_candidates)}",
                values=self._counts(all_candidates),
            )
        visible_count = 0
        for conversation in conversations:
            if not matches_search(conversation.title, query):
                continue
            total, ready, active = per_conversation.get(conversation.conversation_id, (0, 0, 0))
            self.dialog_tree.insert(
                "",
                "end",
                iid=f"dialog:{conversation.conversation_id}",
                text=f"○  {conversation.title}     {ready}/{total}",
                values=(total, ready, max(0, total - ready - active)),
            )
            visible_count += 1
        self.dialog_count_label.configure(text=str(visible_count))
        target = selected[0] if selected and self.dialog_tree.exists(selected[0]) else "all"
        if self.dialog_tree.exists(target):
            self.dialog_tree.selection_set(target)

    @staticmethod
    def _counts(rows: list[CandidateRow]) -> tuple[int, int, int]:
        ready = sum(row.status in _SUCCESS for row in rows)
        issues = sum(row.status not in _ACTIVE | _SUCCESS for row in rows)
        return len(rows), ready, issues

    def _refresh_queues(self) -> None:
        hidden_total = 0
        visible_rows: dict[str, CandidateRow] = {}
        for tree, media_only in ((self.media_tree, True), (self.links_tree, False)):
            selected = tree.selection()
            tree.delete(*tree.get_children())
            rows = self.controller.store.list_candidates(
                self.current_dialog,
                media_only=media_only,
                tag_ids=self.active_tag_ids,
            )
            shown = 0
            hidden = 0
            for row in rows:
                if not matches_search(row.canonical_url, self.candidate_search.get()):
                    continue
                if shown >= VIEW_ROW_LIMIT:
                    hidden += 1
                    continue
                size = _human_size(row.output_bytes)
                presentation = status_presentation(row.status)
                picture = (
                    self._thumbnail(row)
                    if shown < VIEW_THUMBNAIL_LIMIT
                    else self._placeholder(row.kind)
                )
                tree.insert(
                    "",
                    "end",
                    iid=row.candidate_id,
                    text=row.kind.value,
                    image=picture,
                    values=(row.canonical_url, presentation.label, size, progress_bar_text(row.progress, width=8)),
                )
                shown += 1
                visible_rows[row.candidate_id] = row
            hidden_total += hidden
            restored = tuple(candidate_id for candidate_id in selected if tree.exists(candidate_id))
            if restored:
                tree.selection_set(restored)
        self._visible_rows = visible_rows
        self._hidden_rows_note = hidden_total
        self._update_empty_state()
        self._show_active_selection()

    def _switch_view(self, value: str) -> None:
        self.active_view.set(value)
        if value == "Все ссылки":
            self.media_tree.master.grid_remove()
            self.links_tree.master.grid()
        else:
            self.links_tree.master.grid_remove()
            self.media_tree.master.grid()
        self._update_empty_state()
        self._show_active_selection()

    def _update_empty_state(self) -> None:
        tree = self.links_tree if self.active_view.get() == "Все ссылки" else self.media_tree
        count = len(tree.get_children())
        note = f"{count} {_plural_objects(count)}"
        if self._hidden_rows_note:
            # Filling a Tk table with tens of thousands of rows took most of a
            # minute and froze the window, so the view is capped and says so.
            note += f" · показаны первые {VIEW_ROW_LIMIT}, скрыто {self._hidden_rows_note}"
        self.queue_count_label.configure(text=note)
        if count:
            self.empty_state.grid_remove()
            tree.master.tkraise()
            return
        if self.controller.store.list_candidates():
            self.empty_title.configure(text="Ничего не найдено")
            self.empty_hint.configure(text="Измените поиск или выберите другой диалог")
        else:
            self.empty_title.configure(text="Материалы пока не найдены")
            self.empty_hint.configure(text="Выберите ZIP-архив ВК, затем отметьте нужные диалоги")
        self.empty_state.grid()
        self.empty_state.tkraise()

    def _selected_candidate_ids(self) -> tuple[str, ...]:
        tree = self.links_tree if self.active_view.get() == "Все ссылки" else self.media_tree
        selected = set(tree.selection())
        return tuple(candidate_id for candidate_id in tree.get_children() if candidate_id in selected)

    def _assign_entered_tag(self) -> None:
        candidate_ids = self._selected_candidate_ids()
        if not candidate_ids:
            return
        try:
            tag = self.controller.store.create_tag(self.tag_name.get())
        except ValueError as exc:
            messagebox.showerror("Теги", str(exc), parent=self.root)
            return
        assigned = self.controller.store.assign_tag(tag.tag_id, candidate_ids)
        self._refresh_queues()
        self._refresh_tag_controls()
        self.status_text.set(f"Тег «{tag.name}» назначен: {assigned}")

    def _remove_entered_tag(self) -> None:
        candidate_ids = self._selected_candidate_ids()
        if not candidate_ids:
            return
        try:
            tag = self.controller.store.find_tag(self.tag_name.get())
        except ValueError as exc:
            messagebox.showerror("Теги", str(exc), parent=self.root)
            return
        if tag is None:
            return
        removed = self.controller.store.remove_tag(tag.tag_id, candidate_ids)
        self._refresh_queues()
        self._refresh_tag_controls()
        self.status_text.set(f"Тег «{tag.name}» снят: {removed}")

    def _choose_tag_filters(self) -> None:
        dialog = TagFilterDialog(
            self.root,
            self.controller.store.list_tags(),
            self.active_tag_ids,
        )
        self.root.wait_window(dialog)
        if dialog.result is None:
            return
        self.active_tag_ids = dialog.result
        self._refresh_queues()
        self._refresh_tag_controls()

    def _open_tag_manager(self) -> None:
        dialog = TagManagerDialog(
            self.root,
            self.controller.store,
            self._on_tags_changed,
        )
        self.root.wait_window(dialog)

    def _on_tags_changed(self, source_id: int | None, target_id: int | None) -> None:
        previous_ids = set(self.active_tag_ids)
        if source_id is not None and source_id in self.active_tag_ids:
            self.active_tag_ids.discard(source_id)
            if target_id is not None:
                self.active_tag_ids.add(target_id)
        if self.active_tag_ids != previous_ids:
            self._refresh_queues()
        self._refresh_tag_controls()

    def _refresh_tag_controls(self) -> None:
        tags = self.controller.store.list_tags()
        valid_ids = {tag.tag_id for tag in tags}
        cleaned_ids = self.active_tag_ids & valid_ids
        filters_changed = cleaned_ids != self.active_tag_ids
        self.active_tag_ids = cleaned_ids
        self.tag_combo.configure(values=[tag.name for tag in tags])
        if filters_changed:
            self._refresh_queues()
        self._refresh_filter_chips(tags)
        self._refresh_inspector_tags()
        self._sync_tag_action_states()

    def _refresh_filter_chips(self, tags: list[Tag] | None = None) -> None:
        if not hasattr(self, "active_tag_chips"):
            return
        for chip in self.active_tag_chips.winfo_children():
            chip.destroy()
        if not self.active_tag_ids:
            return
        tag_by_id = {tag.tag_id: tag for tag in (tags or self.controller.store.list_tags())}
        active = [tag for tag in tag_by_id.values() if tag.tag_id in self.active_tag_ids]
        available_width = self.active_tag_chips.winfo_width()
        if available_width <= 1:
            available_width = 600
        estimated_widths = [max(58, 30 + len(tag.name) * 7) for tag in active]
        visible_count = len(active)
        used_width = sum(estimated_widths) + max(0, len(active) - 1) * 5
        if used_width > available_width:
            visible_count = 0
            reserved_overflow = 48
            used_width = 0
            for width in estimated_widths:
                next_width = width if visible_count == 0 else width + 5
                if used_width + next_width + reserved_overflow > available_width:
                    break
                used_width += next_width
                visible_count += 1
        for tag in active[:visible_count]:
            ctk.CTkButton(
                self.active_tag_chips,
                text=f"{tag.name} ×",
                command=lambda tag_id=tag.tag_id: self._remove_active_tag_filter(tag_id),
                width=estimated_widths[active.index(tag)],
                height=28,
                corner_radius=8,
                fg_color=COLORS["surface_3"],
                hover_color=COLORS["border"],
                text_color=COLORS["text"],
                font=ctk.CTkFont(size=11),
            ).pack(side="left", padx=(0, 5))
        hidden_count = len(active) - visible_count
        if hidden_count:
            ctk.CTkButton(
                self.active_tag_chips,
                text=f"+{hidden_count}",
                command=self._choose_tag_filters,
                width=42,
                height=28,
                corner_radius=8,
                fg_color=COLORS["surface_2"],
                hover_color=COLORS["surface_3"],
                text_color=COLORS["muted"],
                font=ctk.CTkFont(size=11, weight="bold"),
            ).pack(side="left")

    def _remove_active_tag_filter(self, tag_id: int) -> None:
        self.active_tag_ids.discard(tag_id)
        self._refresh_queues()
        self._refresh_tag_controls()

    def _sync_tag_action_states(self) -> None:
        state = "normal" if self._selected_candidate_ids() else "disabled"
        self.assign_tag_button.configure(state=state)
        self.remove_tag_button.configure(state=state)

    def _refresh_inspector_tags(self) -> None:
        for chip in self.inspector_tags.winfo_children():
            chip.destroy()
        candidate_ids = self._selected_candidate_ids()
        tags = self.controller.store.list_tags_for_candidates(
            candidate_ids,
            common_only=len(candidate_ids) > 1,
        )
        for tag in tags:
            ctk.CTkButton(
                self.inspector_tags,
                text=f"{tag.name} ×",
                command=lambda tag_id=tag.tag_id: self._remove_tag_from_selection(tag_id),
                height=26,
                corner_radius=8,
                fg_color=COLORS["surface_3"],
                hover_color=COLORS["border"],
                text_color=COLORS["text"],
                font=ctk.CTkFont(size=11),
            ).pack(side="left", padx=(0, 5), pady=2)

    def _remove_tag_from_selection(self, tag_id: int) -> None:
        candidate_ids = self._selected_candidate_ids()
        if not candidate_ids:
            return
        tag = next((item for item in self.controller.store.list_tags() if item.tag_id == tag_id), None)
        if tag is None:
            return
        removed = self.controller.store.remove_tag(tag_id, candidate_ids)
        self._refresh_queues()
        self._refresh_tag_controls()
        self.status_text.set(f"Тег «{tag.name}» снят: {removed}")

    def _thumbnail(self, row: CandidateRow) -> tk.PhotoImage | ImageTk.PhotoImage:
        cache_key = f"{row.candidate_id}:{row.local_path or ''}"
        cached = self._images.get(cache_key)
        if cached is not None:
            return cached
        if row.local_path and row.kind in {CandidateKind.IMAGE, CandidateKind.ANIMATION}:
            image = self._preview_image(row.local_path, cache_key)
            if image is not None:
                return image
        if row.kind is CandidateKind.VIDEO:
            video_thumbnail = self.output_root / ".thumbnails" / f"{row.candidate_id}.jpg"
            if video_thumbnail.is_file():
                image = self._preview_image(video_thumbnail, cache_key)
                if image is not None:
                    return image
        return self._placeholder(row.kind)

    def _preview_image(self, path: str | Path, cache_key: str) -> Any:
        """Build one thumbnail, freeing cached bitmaps first if Tk runs out."""
        try:
            with Image.open(path) as opened:
                opened.seek(0)
                preview = opened.convert("RGB")
                preview.thumbnail((64, 42), Image.Resampling.LANCZOS)
                try:
                    image = ImageTk.PhotoImage(preview)
                except tk.TclError:
                    # "Fail to allocate bitmap": give Tk its GDI objects back.
                    self._images.clear()
                    image = ImageTk.PhotoImage(preview)
                self._images.put(cache_key, image)
                return image
        except (OSError, UnidentifiedImageError, tk.TclError):
            return None

    def _placeholder(self, kind: CandidateKind) -> Any:
        placeholder_key = f"placeholder:{kind.value}"
        cached_placeholder = self._images.get(placeholder_key)
        if cached_placeholder is not None:
            return cached_placeholder
        image = tk.PhotoImage(width=64, height=42)
        color = {
            CandidateKind.IMAGE: "#315a8d",
            CandidateKind.ANIMATION: "#2f735b",
            CandidateKind.VIDEO: "#74458a",
            CandidateKind.LINK: "#596574",
        }.get(kind, "#596574")
        image.put(color, to=(0, 0, 64, 42))
        self._images.pin(placeholder_key, image)
        return image

    def _refresh_total_progress(self) -> None:
        all_statuses = self.controller.store.count_statuses()
        scoped_statuses = self.controller.store.count_statuses(self.current_dialog)
        counts = dashboard_counts(counted_statuses(scoped_statuses))
        for key, label in self.stat_value_labels.items():
            if key == "working":
                # "12 из 24 331" answers both questions at once: how much is
                # running, and how much is still waiting behind it.
                pending = counts.get("working", 0) + counts.get("queued", 0)
                label.configure(text=f"{counts.get('working', 0)} из {pending}")
            else:
                label.configure(text=str(counts.get(key, 0)))
        total = counts["total"]
        ready = counts["ready"]
        if self.current_dialog:
            item_id = f"dialog:{self.current_dialog}"
            if self.dialog_tree.exists(item_id):
                title = self.dialog_title_label.cget("text")
                self.dialog_tree.item(item_id, text=f"○  {title}     {ready}/{total}")
        all_total = sum(all_statuses.values())
        if not all_total:
            self.total_progress.set(0)
            return
        # Only real work counts as unfinished. Verdicts (unsupported, too long,
        # waiting for a login, quarantined) are done with: counting them as
        # pending kept the bar near zero for the whole run and made a working
        # download look like a hang.
        pending_total = sum(count for status, count in all_statuses.items() if status in _ACTIVE)
        self.total_progress.set((all_total - pending_total) / all_total)
        if not pending_total and not self._completion_announced:
            # The queue is empty, so declare the run finished instead of leaving
            # "запущены" on screen forever. A cookie warning is not overwritten:
            # it tells the user why part of the collection was refused.
            self._completion_announced = True
            if not self.controller.notice():
                self.status_text.set(
                    f"Готово: обработано {all_total:,} объектов. "
                    "Ошибки можно вернуть кнопкой «Повторить ошибки»".replace(",", " ")
                )

    def _refresh_candidate_row(self, candidate_id: str) -> None:
        try:
            row = self.controller.store.get_candidate(candidate_id)
        except KeyError:
            return
        presentation = status_presentation(row.status)
        values = (
            row.canonical_url,
            presentation.label,
            _human_size(row.output_bytes),
            progress_bar_text(row.progress, width=8),
        )
        for tree in (self.media_tree, self.links_tree):
            if tree.exists(candidate_id):
                tree.item(candidate_id, image=self._thumbnail(row), values=values)

    def _on_dialog_selected(self, _event: tk.Event) -> None:
        selected = self.dialog_tree.selection()
        if not selected:
            return
        item_id = selected[0]
        self.current_dialog = item_id.removeprefix("dialog:") if item_id.startswith("dialog:") else None
        if self.current_dialog:
            title = next(
                (item.title for item in self.controller.store.list_conversations() if item.conversation_id == self.current_dialog),
                "Диалог",
            )
            self.dialog_title_label.configure(text=title)
            self.dialog_subtitle_label.configure(text="Все найденные медиа и ссылки из этого диалога")
        else:
            self.dialog_title_label.configure(text="Все материалы")
            self.dialog_subtitle_label.configure(text="Медиа и ссылки из выбранных диалогов")
        self._refresh_queues()
        self._refresh_total_progress()

    def _on_candidate_selected(self, event: tk.Event) -> None:
        tree = event.widget
        if not isinstance(tree, ttk.Treeview):
            return
        self._show_active_selection()

    def _row_for(self, candidate_id: str) -> CandidateRow | None:
        """The row behind a table entry, cached while the view is on screen.

        A click must not run a database query per column: the same rows were
        just read to fill the table.
        """
        cached = self._visible_rows.get(candidate_id)
        if cached is not None:
            return cached
        try:
            row = self.controller.store.get_candidate(candidate_id)
        except KeyError:
            return None
        self._visible_rows[candidate_id] = row
        return row

    def _on_row_click(self, event: tk.Event) -> str | None:
        """Double click on «Объект» opens what it is; on the link opens it.

        Both halves are useful in practice: «Объект» is the file that ended up in
        the collection (and the link only while there is no file yet), while the
        link column always means the source page. Double, not single: a single
        click is how a row gets selected and inspected.
        """
        tree = event.widget
        if not isinstance(tree, ttk.Treeview):
            return None
        item = tree.identify_row(event.y)
        column = tree.identify_column(event.x)
        if not item:
            return None
        if column == "#1":
            self._open_candidate(item, "source")
            return "break"
        if column in {"#0", "#4"}:
            self._open_candidate(item, "object")
            return "break"
        return None

    def _open_candidate(self, candidate_id: str, target: str) -> None:
        row = self._row_for(candidate_id)
        if row is None:
            self.status_text.set("Объект больше не найден в коллекции")
            return
        path = Path(row.local_path) if row.local_path else None
        if target == "source" or path is None or not path.is_file():
            webbrowser.open(row.canonical_url)
            self.status_text.set(f"Открыта ссылка: {row.canonical_url}")
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except OSError as exc:
            self.status_text.set(f"Не удалось открыть файл: {exc}")
            return
        self.status_text.set(f"Открыт файл: {path}")

    def _on_row_motion(self, event: tk.Event) -> None:
        """A hand cursor over the clickable cells, so the feature is discoverable."""
        tree = event.widget
        if not isinstance(tree, ttk.Treeview):
            return
        column = tree.identify_column(event.x)
        over_row = bool(tree.identify_row(event.y))
        clickable = over_row and (column in {"#0", "#1", "#4"})
        try:
            tree.configure(cursor="hand2" if clickable else "")
        except tk.TclError:
            return

    def _show_active_selection(self) -> None:
        candidate_ids = self._selected_candidate_ids()
        self._sync_tag_action_states()
        if not candidate_ids:
            self.current_candidate = None
            self._show_details(None)
            self._refresh_inspector_tags()
            return
        if len(candidate_ids) > 1:
            self.current_candidate = None
            self._show_details(None)
            self.preview.configure(image=None, text=f"Выбрано объектов: {len(candidate_ids)}")
            self.detail_status.configure(
                text=f"Выбрано: {len(candidate_ids)}",
                fg_color=COLORS["surface_3"],
                text_color=COLORS["muted"],
            )
            self._refresh_inspector_tags()
            return
        self.current_candidate = candidate_ids[0]
        self._show_details(self.controller.store.get_candidate(self.current_candidate))
        self._refresh_inspector_tags()

    def _show_details(self, candidate: CandidateRow | None) -> None:
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.preview.configure(image=None, text="◇\n\nВыберите медиа")
        self.detail_status.configure(
            text="Ничего не выбрано",
            fg_color=COLORS["surface_3"],
            text_color=COLORS["muted"],
        )
        if candidate is not None:
            presentation = status_presentation(candidate.status)
            tone_color = COLORS.get(presentation.tone, COLORS["muted"])
            self.detail_status.configure(text=presentation.label, fg_color=tone_color, text_color="#FFFFFF")
            occurrences = self.controller.store.list_occurrences(candidate.candidate_id)
            lines = [
                f"Тип\n{candidate.kind.value}",
                f"\nРазмер\n{_human_size(candidate.output_bytes)}",
                f"\nИсточник\n{candidate.canonical_url}",
                f"\nФайл\n{candidate.local_path or '—'}",
                f"\nОшибка\n{candidate.error or '—'}",
                "",
                _OPEN_HINT,
                "",
                "НАЙДЕНО В СООБЩЕНИЯХ",
            ]
            lines.extend(
                f"• {item.conversation_title} · {item.sender} · {item.sent_at}" for item in occurrences
            )
            self.details.insert("1.0", "\n".join(lines))
            preview_image = self._large_preview(candidate)
            if preview_image:
                self.preview.configure(image=preview_image, text="")
        self.details.configure(state="disabled")

    def _large_preview(self, candidate: CandidateRow) -> ImageTk.PhotoImage | None:
        source: Path | None = None
        if candidate.local_path and candidate.kind in {CandidateKind.IMAGE, CandidateKind.ANIMATION}:
            source = Path(candidate.local_path)
        elif candidate.kind is CandidateKind.VIDEO:
            source = self.output_root / ".thumbnails" / f"{candidate.candidate_id}.jpg"
        if not source or not source.is_file():
            return None
        cache_key = f"large:{candidate.candidate_id}:{source}"
        cached = self._images.get(cache_key)
        if cached:
            return cached  # type: ignore[return-value]
        try:
            with Image.open(source) as opened:
                opened.seek(0)
                preview = opened.convert("RGB")
                preview.thumbnail((276, 196), Image.Resampling.LANCZOS)
                try:
                    image = ImageTk.PhotoImage(preview)
                except tk.TclError:
                    self._images.clear()
                    image = ImageTk.PhotoImage(preview)
                self._images.put(cache_key, image)
                return image
        except (OSError, UnidentifiedImageError, tk.TclError):
            return None

    def _selected_row(self) -> CandidateRow | None:
        if not self.current_candidate:
            return None
        try:
            return self.controller.store.get_candidate(self.current_candidate)
        except KeyError:
            return None

    def _open_file(self) -> None:
        row = self._selected_row()
        if row and row.local_path and Path(row.local_path).exists():
            os.startfile(row.local_path)  # type: ignore[attr-defined]

    def _open_file_folder(self) -> None:
        row = self._selected_row()
        if row and row.local_path:
            os.startfile(Path(row.local_path).parent)  # type: ignore[attr-defined]

    def _open_source(self) -> None:
        row = self._selected_row()
        if row:
            webbrowser.open(row.canonical_url)

    def _poll_events(self) -> None:
        latest = None
        changed_candidates: dict[str, None] = {}
        while True:
            try:
                latest = self.controller.events.get_nowait()
                changed_candidates[latest.candidate_id] = None
            except queue.Empty:
                break
        if latest:
            self.status_text.set(
                f"{latest.status.value}: {latest.candidate_id} · {round(latest.progress * 100)}%"
            )
        self.cookie_warning.configure(text=self.controller.notice())
        self._refresh_pause_button()
        if changed_candidates:
            for candidate_id in changed_candidates:
                self._refresh_candidate_row(candidate_id)
            self._refresh_total_progress()
            if self.current_candidate in changed_candidates:
                self._show_details(self.controller.store.get_candidate(self.current_candidate))
        self.root.after(150, self._poll_events)


def _human_size(value: int | None) -> str:
    if value is None:
        return "—"
    if value < 1024:
        return f"{value} Б"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} КБ"
    return f"{value / 1024 / 1024:.2f} МБ"


def _plural_objects(value: int) -> str:
    tail = value % 100
    if 11 <= tail <= 14:
        return "объектов"
    last = value % 10
    if last == 1:
        return "объект"
    if 2 <= last <= 4:
        return "объекта"
    return "объектов"


def diagnose() -> str:
    """Facts that explain a crash: threads, file descriptors, Tk bitmaps."""
    lines = [f"Python {sys.version.split()[0]}", f"потоков: {threading.active_count()}"]
    for thread in threading.enumerate():
        lines.append(f"  поток {thread.name} (daemon={thread.daemon}, жив={thread.is_alive()})")
    if os.name == "nt":
        try:
            import ctypes

            process = ctypes.windll.kernel32.GetCurrentProcess()
            gdi = ctypes.windll.user32.GetGuiResources(process, 0)
            user = ctypes.windll.user32.GetGuiResources(process, 1)
            lines.append(f"GDI-объектов: {gdi} (лимит Windows 10000), USER-объектов: {user}")
        except (OSError, AttributeError) as exc:
            lines.append(f"GDI-объектов: не удалось измерить ({exc})")
    try:
        import psutil  # type: ignore[import-not-found]

        process_info = psutil.Process()
        lines.append(f"открытых файлов: {len(process_info.open_files())}")
        lines.append(f"память: {process_info.memory_info().rss / 1024 / 1024:.0f} МБ")
    except Exception:  # noqa: BLE001 - diagnostics must never fail the handler
        lines.append("psutil недоступен: число открытых файлов и память не измерены")
    return "\n".join(lines)


def write_crash_dump(error: BaseException, output_root: Path | None = None) -> Path | None:
    """Persist a crash next to the collection so it can be inspected later."""
    folder = Path(output_root) if output_root else Path.cwd()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        dump = folder / "crash.log"
        with dump.open("a", encoding="utf8") as handle:
            handle.write("\n" + "=" * 70 + "\n")
            handle.write(f"Сбой {datetime.now().isoformat(timespec='seconds')}\n")
            handle.write("".join(traceback.format_exception(error)))
            handle.write("\n--- состояние на момент сбоя ---\n")
            handle.write(diagnose() + "\n")
        return dump
    except OSError:
        return None


def run_guarded(app: CollectorApp) -> int:
    """Run the UI and turn any crash into a readable report instead of silence."""
    root = app.root
    try:
        root.mainloop()
    except BaseException as error:  # noqa: BLE001 - the whole point is to catch everything
        if isinstance(error, KeyboardInterrupt):
            return 130
        dump = write_crash_dump(error, app.output_root)
        root.withdraw()
        try:
            messagebox.showerror(
                "Приложение остановлено из-за ошибки",
                f"{type(error).__name__}: {error}\n\n"
                + (f"Подробности записаны в:\n{dump}" if dump else "Подробности записать не удалось."),
                parent=root,
            )
        except tk.TclError:
            pass
        traceback.print_exc()
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="VK Meme Collector")
    parser.add_argument("--check", action="store_true", help="check local dependencies without opening UI")
    parser.add_argument("--output", type=Path, default=Path.cwd() / "output")
    parser.add_argument(
        "--threads",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help=f"how many candidates to process at once (default {DEFAULT_MAX_WORKERS})",
    )
    args = parser.parse_args()
    checks = dependency_check()
    if args.check:
        for name, available in checks.items():
            print(f"{name}: {'OK' if available else 'MISSING'}")
        raise SystemExit(0 if all(checks.values()) else 1)
    missing = [name for name, available in checks.items() if not available]
    if missing:
        raise SystemExit(f"Missing dependencies: {', '.join(missing)}")
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    root = ctk.CTk()
    app = CollectorApp(root, args.output, max_workers=max(1, min(64, args.threads)))
    raise SystemExit(run_guarded(app))


if __name__ == "__main__":
    main()
