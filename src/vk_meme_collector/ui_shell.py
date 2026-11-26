"""CustomTkinter shell for the collector dashboard."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

import customtkinter as ctk


COLORS = {
    "window": "#080D19",
    "surface": "#111827",
    "surface_2": "#172033",
    "surface_3": "#202B40",
    "border": "#26334B",
    "text": "#F4F7FB",
    "muted": "#8E9AB0",
    "accent": "#4F7CFF",
    "accent_hover": "#3D68E5",
    "success": "#35C98B",
    "warning": "#F4B860",
    "danger": "#F26872",
    "info": "#63A4FF",
}

BROWSER_CHOICES = {
    "Microsoft Edge": "edge",
    "Google Chrome": "chrome",
    "Яндекс.Браузер": "yandex",
    "Без cookies": None,
}


def secondary_button(
    parent: tk.Misc,
    text: str,
    command: Callable[[], Any],
    width: int,
) -> ctk.CTkButton:
    return ctk.CTkButton(
        parent,
        text=text,
        command=command,
        width=width,
        height=38,
        corner_radius=9,
        fg_color=COLORS["surface_2"],
        hover_color=COLORS["surface_3"],
        border_width=1,
        border_color=COLORS["border"],
        text_color=COLORS["text"],
    )


def configure_tree_style(root: tk.Misc) -> None:
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(
        "Queue.Treeview",
        background=COLORS["surface"],
        fieldbackground=COLORS["surface"],
        foreground=COLORS["text"],
        rowheight=62,
        borderwidth=0,
        font=("Segoe UI", 10),
    )
    style.map(
        "Queue.Treeview",
        background=[("selected", COLORS["surface_3"])],
        foreground=[("selected", "white")],
    )
    style.layout("Queue.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.configure(
        "Queue.Treeview.Heading",
        background=COLORS["surface_2"],
        foreground=COLORS["muted"],
        relief="flat",
        padding=(8, 10),
        font=("Segoe UI", 9, "bold"),
    )
    style.map("Queue.Treeview.Heading", background=[("active", COLORS["surface_3"])])
    style.configure(
        "Dialogs.Treeview",
        background=COLORS["surface"],
        fieldbackground=COLORS["surface"],
        foreground=COLORS["text"],
        rowheight=48,
        borderwidth=0,
        font=("Segoe UI", 10),
    )
    style.map(
        "Dialogs.Treeview",
        background=[("selected", COLORS["accent"])],
        foreground=[("selected", "white")],
    )
    style.layout("Dialogs.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])


def _queue_tree(app: Any, parent: tk.Misc) -> ttk.Treeview:
    frame = ctk.CTkFrame(parent, corner_radius=0, fg_color=COLORS["surface"])
    tree = ttk.Treeview(
        frame,
        columns=("url", "status", "size", "progress"),
        show="tree headings",
        selectmode="extended",
        style="Queue.Treeview",
    )
    for column, title in (
        ("#0", "ОБЪЕКТ"),
        ("url", "ИСТОЧНИК"),
        ("status", "СОСТОЯНИЕ"),
        ("size", "РАЗМЕР"),
        ("progress", "ПРОГРЕСС"),
    ):
        tree.heading(column, text=title)
    tree.column("#0", width=105, stretch=False)
    tree.column("url", width=330)
    tree.column("status", width=140, stretch=False)
    tree.column("size", width=82, anchor="e", stretch=False)
    tree.column("progress", width=120, stretch=False)
    scrollbar = ctk.CTkScrollbar(
        frame,
        orientation="vertical",
        command=tree.yview,
        width=12,
        corner_radius=6,
        fg_color=COLORS["surface"],
        button_color=COLORS["surface_3"],
        button_hover_color=COLORS["border"],
    )
    tree.configure(yscrollcommand=scrollbar.set)
    tree.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")
    tree.bind("<<TreeviewSelect>>", app._on_candidate_selected)
    # «Объект» opens the file on disk (or the link while there is no file yet),
    # «Источник» always opens the source page in the browser. On a double click,
    # because a single click is how a row gets selected.
    tree.bind("<Double-1>", app._on_row_click)
    tree.bind("<Motion>", app._on_row_motion)
    return tree


def build_shell(app: Any) -> None:
    """Build the visual shell and expose semantic regions on ``app``."""

    configure_tree_style(app.root)
    app.root.grid_columnconfigure(0, weight=1)
    app.root.grid_rowconfigure(1, weight=1)

    header = ctk.CTkFrame(app.root, height=82, corner_radius=0, fg_color=COLORS["surface"])
    header.grid(row=0, column=0, sticky="ew")
    header.grid_columnconfigure(1, weight=1)
    brand = ctk.CTkFrame(header, fg_color="transparent")
    brand.grid(row=0, column=0, padx=(24, 16), pady=15, sticky="w")
    ctk.CTkLabel(
        brand,
        text="◈",
        width=44,
        height=44,
        corner_radius=12,
        fg_color=COLORS["accent"],
        text_color="white",
        font=ctk.CTkFont(size=24, weight="bold"),
    ).pack(side="left")
    brand_text = ctk.CTkFrame(brand, fg_color="transparent")
    brand_text.pack(side="left", padx=12)
    ctk.CTkLabel(
        brand_text,
        text="Мемотека ВК",
        text_color=COLORS["text"],
        font=ctk.CTkFont(size=20, weight="bold"),
    ).pack(anchor="w")
    ctk.CTkLabel(
        brand_text,
        text="Личная коллекция мемов из диалогов",
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=12),
    ).pack(anchor="w")

    header_actions = ctk.CTkFrame(header, fg_color="transparent")
    header_actions.grid(row=0, column=1, padx=24, pady=15, sticky="e")
    secondary_button(header_actions, "Выбрать архив", app._choose_archive, 126).pack(side="left", padx=4)
    secondary_button(header_actions, "Папка коллекции", app._choose_output, 140).pack(side="left", padx=4)
    app.browser_menu = ctk.CTkOptionMenu(
        header_actions,
        variable=app.browser,
        values=tuple(app.browser_labels.values()),
        width=150,
        height=38,
        fg_color=COLORS["surface_2"],
        button_color=COLORS["surface_3"],
        button_hover_color=COLORS["border"],
    )
    app.browser_menu.pack(side="left", padx=4)
    app.refresh_cookies_button = ctk.CTkButton(
        header_actions,
        text="Обновить куки",
        command=app._refresh_cookies,
        width=124,
        height=38,
        corner_radius=9,
        fg_color=COLORS["surface_2"],
        hover_color=COLORS["surface_3"],
        border_width=1,
        border_color=COLORS["border"],
        text_color=COLORS["text"],
    )
    app.refresh_cookies_button.pack(side="left", padx=4)
    app.start_button = ctk.CTkButton(
        header_actions,
        text="Запустить",
        command=app._start,
        width=132,
        height=40,
        corner_radius=10,
        fg_color=COLORS["accent"],
        hover_color=COLORS["accent_hover"],
        font=ctk.CTkFont(size=13, weight="bold"),
    )
    app.start_button.pack(side="left", padx=(8, 0))

    content = ctk.CTkFrame(app.root, fg_color="transparent")
    content.grid(row=1, column=0, sticky="nsew", padx=18, pady=18)
    content.grid_rowconfigure(0, weight=1)
    content.grid_columnconfigure(1, weight=1)

    app.sidebar = ctk.CTkFrame(content, width=270, corner_radius=16, fg_color=COLORS["surface"])
    app.sidebar.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
    app.sidebar.grid_propagate(False)
    app.sidebar.grid_rowconfigure(2, weight=1)
    app.sidebar.grid_columnconfigure(0, weight=1)
    sidebar_title = ctk.CTkFrame(app.sidebar, fg_color="transparent")
    sidebar_title.grid(row=0, column=0, sticky="ew", padx=18, pady=(18, 10))
    ctk.CTkLabel(
        sidebar_title,
        text="Диалоги",
        text_color=COLORS["text"],
        font=ctk.CTkFont(size=17, weight="bold"),
    ).pack(side="left")
    app.dialog_count_label = ctk.CTkLabel(
        sidebar_title,
        text="0",
        width=30,
        height=24,
        corner_radius=12,
        fg_color=COLORS["surface_3"],
        text_color=COLORS["muted"],
    )
    app.dialog_count_label.pack(side="right")
    ctk.CTkEntry(
        app.sidebar,
        textvariable=app.dialog_search,
        placeholder_text="Найти диалог…",
        height=38,
        corner_radius=10,
        border_width=1,
        border_color=COLORS["border"],
        fg_color=COLORS["surface_2"],
        text_color=COLORS["text"],
    ).grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))
    app.dialog_search.trace_add("write", lambda *_: app._refresh_dialogs())
    app.dialog_tree = ttk.Treeview(
        app.sidebar,
        show="tree",
        selectmode="browse",
        style="Dialogs.Treeview",
    )
    app.dialog_tree.column("#0", width=238, stretch=True)
    app.dialog_tree.grid(row=2, column=0, sticky="nsew", padx=10)
    app.dialog_tree.bind("<<TreeviewSelect>>", app._on_dialog_selected)
    sidebar_bottom = ctk.CTkFrame(app.sidebar, fg_color="transparent")
    sidebar_bottom.grid(row=3, column=0, sticky="ew", padx=14, pady=14)
    secondary_button(sidebar_bottom, "Сменить архив", app._choose_archive, 238).pack(fill="x")

    app.dashboard = ctk.CTkFrame(content, fg_color="transparent")
    app.dashboard.grid(row=0, column=1, sticky="nsew", padx=(0, 14))
    app.dashboard.grid_columnconfigure(0, weight=1)
    app.dashboard.grid_rowconfigure(3, weight=1)
    title_row = ctk.CTkFrame(app.dashboard, fg_color="transparent")
    title_row.grid(row=0, column=0, sticky="ew", pady=(1, 14))
    app.dialog_title_label = ctk.CTkLabel(
        title_row,
        text="Все материалы",
        text_color=COLORS["text"],
        font=ctk.CTkFont(size=24, weight="bold"),
    )
    app.dialog_title_label.pack(anchor="w")
    app.dialog_subtitle_label = ctk.CTkLabel(
        title_row,
        text="Медиа и ссылки из выбранных диалогов",
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=13),
    )
    app.dialog_subtitle_label.pack(anchor="w", pady=(3, 0))

    stats = ctk.CTkFrame(app.dashboard, fg_color="transparent")
    stats.grid(row=1, column=0, sticky="ew", pady=(0, 14))
    for index in range(4):
        stats.grid_columnconfigure(index, weight=1, uniform="stats")
    app.stat_value_labels = {}
    stat_specs = (
        ("total", "Всего найдено", COLORS["info"]),
        ("ready", "В коллекции", COLORS["success"]),
        ("working", "В работе", COLORS["warning"]),
        ("issues", "Нужно внимание", COLORS["danger"]),
    )
    for index, (key, label, color) in enumerate(stat_specs):
        card = ctk.CTkFrame(stats, height=86, corner_radius=14, fg_color=COLORS["surface"])
        card.grid(
            row=0,
            column=index,
            sticky="ew",
            padx=(0 if index == 0 else 5, 0 if index == 3 else 5),
        )
        card.grid_propagate(False)
        ctk.CTkFrame(card, width=4, height=54, corner_radius=2, fg_color=color).pack(
            side="left", padx=(14, 12), pady=16
        )
        text_frame = ctk.CTkFrame(card, fg_color="transparent")
        text_frame.pack(side="left", pady=13)
        value_label = ctk.CTkLabel(
            text_frame,
            text="0",
            text_color=COLORS["text"],
            font=ctk.CTkFont(size=24, weight="bold"),
        )
        value_label.pack(anchor="w")
        ctk.CTkLabel(
            text_frame,
            text=label,
            text_color=COLORS["muted"],
            font=ctk.CTkFont(size=11),
        ).pack(anchor="w")
        app.stat_value_labels[key] = value_label

    controls = ctk.CTkFrame(app.dashboard, corner_radius=14, fg_color=COLORS["surface"])
    controls.grid(row=2, column=0, sticky="ew", pady=(0, 10))
    ctk.CTkLabel(
        controls,
        text="Поиск",
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=12, weight="bold"),
    ).pack(side="left", padx=(14, 0), pady=10)
    app.candidate_search_entry = ctk.CTkEntry(
        controls,
        textvariable=app.candidate_search,
        width=220,
        height=38,
        corner_radius=9,
        border_width=1,
        border_color=COLORS["border"],
        fg_color=COLORS["surface_2"],
    )
    app.candidate_search_entry.pack(
        side="left",
        fill="x",
        expand=True,
        padx=(10, 12),
        pady=10,
    )
    app.candidate_search.trace_add("write", lambda *_: app._refresh_queues())
    app.filter_tags_button = secondary_button(controls, "Фильтр тегов", app._choose_tag_filters, 112)
    app.filter_tags_button.pack(side="left", padx=(0, 6), pady=10)
    app.tag_combo = ctk.CTkComboBox(
        controls,
        variable=app.tag_name,
        values=[],
        width=158,
        height=38,
        corner_radius=9,
        border_width=1,
        border_color=COLORS["border"],
        fg_color=COLORS["surface_2"],
        button_color=COLORS["surface_3"],
        button_hover_color=COLORS["border"],
        text_color=COLORS["text"],
    )
    app.tag_combo.pack(side="left", padx=(0, 4), pady=10)
    app.tag_combo._entry.bind("<Return>", lambda _event: app._assign_entered_tag())
    app.assign_tag_button = ctk.CTkButton(
        controls,
        text="Назначить",
        command=app._assign_entered_tag,
        width=92,
        height=38,
        corner_radius=9,
        fg_color=COLORS["accent"],
        hover_color=COLORS["accent_hover"],
        state="disabled",
    )
    app.assign_tag_button.pack(side="left", padx=2, pady=10)
    app.remove_tag_button = secondary_button(controls, "Снять", app._remove_entered_tag, 66)
    app.remove_tag_button.configure(state="disabled")
    app.remove_tag_button.pack(side="left", padx=2, pady=10)
    app.manage_tags_button = secondary_button(controls, "Управление тегами", app._open_tag_manager, 144)
    app.manage_tags_button.pack(side="left", padx=(2, 8), pady=10)
    app.pause_button = secondary_button(controls, "Пауза", app._toggle_pause, 88)
    app.pause_button.pack(side="right", padx=(4, 12), pady=10)
    secondary_button(controls, "Остановить", app._stop, 94).pack(side="right", padx=4, pady=10)
    secondary_button(controls, "Повторить ошибки", app._retry_failed, 132).pack(side="right", padx=4, pady=10)

    table_card = ctk.CTkFrame(app.dashboard, corner_radius=14, fg_color=COLORS["surface"])
    table_card.grid(row=3, column=0, sticky="nsew")
    table_card.grid_columnconfigure(0, weight=1)
    table_card.grid_rowconfigure(1, weight=1)
    table_header = ctk.CTkFrame(table_card, fg_color="transparent")
    table_header.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 8))
    app.view_switch = ctk.CTkSegmentedButton(
        table_header,
        values=("Медиа", "Все ссылки"),
        variable=app.active_view,
        command=app._switch_view,
        height=36,
        corner_radius=9,
        fg_color=COLORS["surface_2"],
        selected_color=COLORS["accent"],
        selected_hover_color=COLORS["accent_hover"],
        unselected_color=COLORS["surface_2"],
        unselected_hover_color=COLORS["surface_3"],
    )
    app.view_switch.pack(side="left")
    app.active_tag_chips = ctk.CTkFrame(table_header, fg_color="transparent")
    app.active_tag_chips.pack(side="left", fill="x", expand=True, padx=10)
    app.active_tag_chips.bind("<Configure>", lambda _event: app._refresh_filter_chips())
    app.queue_count_label = ctk.CTkLabel(
        table_header,
        text="0 объектов",
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=11),
    )
    app.queue_count_label.pack(side="right", padx=4)

    app.queue_stack = ctk.CTkFrame(table_card, corner_radius=0, fg_color=COLORS["surface"])
    app.queue_stack.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
    app.queue_stack.grid_columnconfigure(0, weight=1)
    app.queue_stack.grid_rowconfigure(0, weight=1)
    app.media_tree = _queue_tree(app, app.queue_stack)
    app.links_tree = _queue_tree(app, app.queue_stack)
    app.media_tree.master.grid(row=0, column=0, sticky="nsew")
    app.links_tree.master.grid(row=0, column=0, sticky="nsew")
    app.links_tree.master.grid_remove()
    app.empty_state = ctk.CTkFrame(
        app.queue_stack,
        corner_radius=12,
        fg_color=COLORS["surface_2"],
        border_width=1,
        border_color=COLORS["border"],
    )
    app.empty_state.grid(row=0, column=0, sticky="nsew")
    empty_content = ctk.CTkFrame(app.empty_state, fg_color="transparent")
    empty_content.place(relx=0.5, rely=0.45, anchor="center")
    ctk.CTkLabel(
        empty_content,
        text="◇",
        width=52,
        height=52,
        corner_radius=16,
        fg_color=COLORS["surface_3"],
        text_color=COLORS["info"],
        font=ctk.CTkFont(size=24, weight="bold"),
    ).pack(pady=(0, 12))
    app.empty_title = ctk.CTkLabel(
        empty_content,
        text="Материалы пока не найдены",
        text_color=COLORS["text"],
        font=ctk.CTkFont(size=16, weight="bold"),
    )
    app.empty_title.pack()
    app.empty_hint = ctk.CTkLabel(
        empty_content,
        text="Выберите ZIP-архив ВК, затем отметьте нужные диалоги",
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=12),
    )
    app.empty_hint.pack(pady=(5, 14))
    ctk.CTkButton(
        empty_content,
        text="Выбрать архив",
        command=app._choose_archive,
        width=156,
        height=38,
        corner_radius=9,
        fg_color=COLORS["accent"],
        hover_color=COLORS["accent_hover"],
    ).pack()

    app.inspector = ctk.CTkFrame(content, width=320, corner_radius=16, fg_color=COLORS["surface"])
    app.inspector.grid(row=0, column=2, sticky="nsew")
    app.inspector.grid_propagate(False)
    app.inspector.grid_columnconfigure(0, weight=1)
    app.inspector.grid_rowconfigure(4, weight=1)
    ctk.CTkLabel(
        app.inspector,
        text="Просмотр",
        text_color=COLORS["text"],
        font=ctk.CTkFont(size=17, weight="bold"),
    ).grid(row=0, column=0, sticky="w", padx=18, pady=(18, 10))
    preview_card = ctk.CTkFrame(app.inspector, height=220, corner_radius=14, fg_color=COLORS["surface_2"])
    preview_card.grid(row=1, column=0, sticky="ew", padx=16)
    preview_card.grid_propagate(False)
    app.preview = ctk.CTkLabel(
        preview_card,
        text="◇\n\nВыберите медиа",
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=13),
    )
    app.preview.pack(fill="both", expand=True, padx=10, pady=10)
    app.detail_status = ctk.CTkLabel(
        app.inspector,
        text="Ничего не выбрано",
        height=28,
        corner_radius=8,
        fg_color=COLORS["surface_3"],
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=11, weight="bold"),
    )
    app.detail_status.grid(row=2, column=0, sticky="w", padx=18, pady=(12, 8))
    app.inspector_tags = ctk.CTkFrame(app.inspector, fg_color="transparent")
    app.inspector_tags.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 8))
    app.details = ctk.CTkTextbox(
        app.inspector,
        wrap="word",
        activate_scrollbars=True,
        corner_radius=10,
        border_width=0,
        fg_color="transparent",
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=12),
    )
    app.details.grid(row=4, column=0, sticky="nsew", padx=12, pady=(0, 8))
    app.details.configure(state="disabled")
    actions = ctk.CTkFrame(app.inspector, fg_color="transparent")
    actions.grid(row=5, column=0, sticky="ew", padx=16, pady=(4, 16))
    ctk.CTkButton(
        actions,
        text="Открыть файл",
        command=app._open_file,
        height=38,
        corner_radius=9,
        fg_color=COLORS["accent"],
        hover_color=COLORS["accent_hover"],
    ).pack(fill="x", pady=(0, 7))
    action_row = ctk.CTkFrame(actions, fg_color="transparent")
    action_row.pack(fill="x")
    secondary_button(action_row, "Папка", app._open_file_folder, 136).pack(
        side="left", expand=True, fill="x", padx=(0, 3)
    )
    secondary_button(action_row, "Источник", app._open_source, 136).pack(
        side="left", expand=True, fill="x", padx=(3, 0)
    )

    footer = ctk.CTkFrame(app.root, height=54, corner_radius=0, fg_color=COLORS["surface"])
    footer.grid(row=2, column=0, sticky="ew")
    footer.grid_columnconfigure(0, weight=1)
    app.total_progress = ctk.CTkProgressBar(
        footer,
        height=7,
        corner_radius=4,
        fg_color=COLORS["surface_3"],
        progress_color=COLORS["accent"],
    )
    app.total_progress.grid(row=0, column=0, sticky="ew", padx=24, pady=(12, 5))
    app.total_progress.set(0)
    ctk.CTkLabel(
        footer,
        textvariable=app.status_text,
        text_color=COLORS["muted"],
        font=ctk.CTkFont(size=11),
    ).grid(row=1, column=0, sticky="w", padx=24, pady=(0, 8))
    # Cookie warnings must survive per-candidate status updates, so they get
    # their own line instead of competing with app.status_text.
    app.cookie_warning = ctk.CTkLabel(
        footer,
        text="",
        text_color=COLORS["warning"],
        font=ctk.CTkFont(size=11, weight="bold"),
    )
    app.cookie_warning.grid(row=2, column=0, sticky="w", padx=24, pady=(0, 8))
    footer_actions = ctk.CTkFrame(footer, fg_color="transparent")
    footer_actions.grid(row=0, column=1, rowspan=3, padx=20)
    secondary_button(footer_actions, "Отчёт", app._write_report, 76).pack(side="left", padx=3)
    secondary_button(footer_actions, "Коллекция", app._open_output, 106).pack(side="left", padx=3)
