from pathlib import Path
import threading
import time
from types import SimpleNamespace

import customtkinter as ctk
from vk_meme_collector import app as app_module

from vk_meme_collector.app import (
    CollectorApp,
    DialogChooser,
    dashboard_counts,
    dependency_check,
    matches_search,
    progress_bar_text,
    status_presentation,
)
from vk_meme_collector.domain import CandidateKind, Conversation, JobStatus, MediaCandidate
from vk_meme_collector.pipeline import UiEvent
from vk_meme_collector.storage import CollectorStore


def make_ui_app(tmp_path: Path, candidate_ids: tuple[str, ...]) -> tuple[ctk.CTk, CollectorApp]:
    root = ctk.CTk()
    root.withdraw()
    app = CollectorApp(root, tmp_path / "output")
    candidates = [
        MediaCandidate(
            candidate_id,
            f"https://example.test/{candidate_id}.jpg",
            CandidateKind.IMAGE,
            (),
        )
        for candidate_id in candidate_ids
    ]
    app.controller.store.replace_archive([], candidates)
    app._refresh_all()
    return root, app


def test_progress_text_is_compact_and_clamped() -> None:
    """One decimal: with a 23 000-object queue a whole percent is minutes away."""
    assert progress_bar_text(0.42, width=10) == "████░░░░░░ 42.0%"
    assert progress_bar_text(0.0031, width=10) == "░░░░░░░░░░ 0.3%"
    assert progress_bar_text(3.0, width=4) == "████ 100.0%"


def test_dependency_check_finds_installed_media_tools() -> None:
    result = dependency_check()

    assert result["python_3_12"] is True
    assert result["ffmpeg"] is True
    assert result["ffprobe"] is True


def test_dashboard_counts_separates_queue_from_work_in_progress() -> None:
    """`queued` used to be counted as active, so "В работе" never went down."""
    counts = dashboard_counts(
        [
            JobStatus.READY,
            JobStatus.DUPLICATE,
            JobStatus.DOWNLOADING,
            JobStatus.CHECKING,
            JobStatus.QUEUED,
            JobStatus.DEAD,
            JobStatus.TOO_LONG,
        ]
    )

    assert counts == {
        "total": 7,
        "ready": 2,
        "queued": 1,
        "working": 2,
        "issues": 2,
    }


def test_dashboard_counts_of_an_idle_queue_show_no_work() -> None:
    counts = dashboard_counts([JobStatus.QUEUED] * 100)

    assert counts["working"] == 0, "nothing is being processed yet"
    assert counts["queued"] == 100


def test_queue_view_is_capped_because_filling_it_froze_the_window(tmp_path: Path) -> None:
    """Inserting every row cost about a minute: a Tk row costs roughly a millisecond."""
    from vk_meme_collector.app import VIEW_ROW_LIMIT

    root = ctk.CTk()
    root.withdraw()
    try:
        app = CollectorApp(root, tmp_path / "output")
        extra = 40
        app.controller.store.replace_archive(
            [],
            [
                MediaCandidate(
                    f"c{index}",
                    f"https://example.test/{index}.jpg",
                    CandidateKind.IMAGE,
                    (),
                )
                for index in range(VIEW_ROW_LIMIT + extra)
            ],
        )

        app._refresh_queues()

        assert len(app.media_tree.get_children()) == VIEW_ROW_LIMIT
        assert app._hidden_rows_note >= extra
        assert "скрыто" in app.queue_count_label.cget("text")
    finally:
        root.destroy()


def test_status_presentation_uses_readable_russian_labels() -> None:
    assert status_presentation(JobStatus.READY).label == "Готово"
    assert status_presentation(JobStatus.DOWNLOADING).label == "Скачивание"
    assert status_presentation(JobStatus.DEAD).label == "Ссылка недоступна"
    assert status_presentation(JobStatus.READY).tone == "success"
    assert status_presentation(JobStatus.DEAD).tone == "danger"


def test_search_is_case_insensitive_and_ignores_outer_spaces() -> None:
    assert matches_search("Мемы с Артёмом", "  аРТЁМ ") is True
    assert matches_search("https://example.org/cats", "dogs") is False
    assert matches_search("anything", "   ") is True


def test_browser_cookie_source_translates_readable_menu_labels() -> None:
    browser_cookie_source = getattr(app_module, "browser_cookie_source", None)

    assert browser_cookie_source is not None
    assert browser_cookie_source("Microsoft Edge") == "edge"
    assert browser_cookie_source("Google Chrome") == "chrome"
    assert browser_cookie_source("Яндекс.Браузер") == "yandex"
    assert browser_cookie_source("Без cookies") is None


def test_default_browser_prefers_installed_yandex_over_missing_browsers() -> None:
    default_browser_label = getattr(app_module, "default_browser_label", None)

    assert default_browser_label is not None
    assert default_browser_label({"none": "Без cookies", "edge": "Microsoft Edge"}) == "Microsoft Edge"
    assert (
        default_browser_label({"none": "Без cookies", "chrome": "Google Chrome", "yandex": "Яндекс.Браузер"})
        == "Яндекс.Браузер"
    )
    assert default_browser_label({"none": "Без cookies"}) == "Без cookies"


def test_app_builds_dashboard_regions_and_summary_cards(tmp_path: Path) -> None:
    root = ctk.CTk()
    root.withdraw()
    try:
        app = CollectorApp(root, tmp_path / "output")
        root.update_idletasks()

        assert app.sidebar.winfo_exists()
        assert app.dashboard.winfo_exists()
        assert app.inspector.winfo_exists()
        assert set(app.stat_value_labels) == {"total", "ready", "working", "issues"}
        minimum = tuple(map(int, root.tk.call("wm", "minsize", root._w)))
        assert minimum == (1180, 720)
    finally:
        root.destroy()


def test_dashboard_uses_modern_view_switch_and_empty_state(tmp_path: Path) -> None:
    root = ctk.CTk()
    root.withdraw()
    try:
        app = CollectorApp(root, tmp_path / "output")
        root.update_idletasks()

        assert isinstance(app.view_switch, ctk.CTkSegmentedButton)
        assert app.active_view.get() == "Медиа"
        assert app.empty_state.winfo_exists()
        assert not hasattr(app, "notebook")
    finally:
        root.destroy()


def test_candidate_tables_allow_multiple_selection(tmp_path: Path) -> None:
    root = ctk.CTk()
    root.withdraw()
    try:
        app = CollectorApp(root, tmp_path / "output")

        assert str(app.media_tree.cget("selectmode")) == "extended"
        assert str(app.links_tree.cget("selectmode")) == "extended"
    finally:
        root.destroy()


def test_ui_tag_filter_requires_all_tags_and_keeps_text_filter(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("both", "both-cats-only", "none"))
    try:
        cats = app.controller.store.create_tag("котики")
        reaction = app.controller.store.create_tag("реакция")
        app.controller.store.assign_tag(cats.tag_id, ("both", "both-cats-only"))
        app.controller.store.assign_tag(reaction.tag_id, ("both",))
        app.active_tag_ids = {cats.tag_id, reaction.tag_id}
        app.candidate_search.set("both")

        app._refresh_queues()

        assert app.media_tree.get_children() == ("both",)
        assert app.queue_count_label.cget("text") == "1 объект"
    finally:
        root.destroy()


def test_tag_manager_renames_and_refreshes_visible_tags(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    manager = None
    try:
        tag = app.controller.store.create_tag("старое")
        app.controller.store.assign_tag(tag.tag_id, ("one",))
        visible_names: list[list[str]] = []
        dialog_class = getattr(app_module, "TagManagerDialog", None)
        assert dialog_class is not None, "TagManagerDialog must be implemented"
        manager = dialog_class(
            app.root,
            app.controller.store,
            lambda _source_id, _target_id: visible_names.append(
                [item.name for item in app.controller.store.list_tags()]
            ),
        )
        manager.tree.selection_set(str(tag.tag_id))
        manager.name.set("новое")

        manager._rename_selected()

        assert [item.name for item in app.controller.store.list_tags()] == ["новое"]
        assert visible_names[-1] == ["новое"]
    finally:
        if manager is not None:
            manager.destroy()
        root.destroy()


def test_tag_manager_merge_remaps_active_filter_to_target_tag(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    manager = None
    try:
        source = app.controller.store.create_tag("исходный")
        target = app.controller.store.create_tag("целевой")
        app.controller.store.assign_tag(source.tag_id, ("one",))
        app.active_tag_ids = {source.tag_id}
        manager = app_module.TagManagerDialog(
            root,
            app.controller.store,
            app._on_tags_changed,
        )
        manager.tree.selection_set(str(source.tag_id))
        manager.name.set("целевой")

        manager._rename_selected()

        assert app.active_tag_ids == {target.tag_id}
        assert app.media_tree.get_children() == ("one",)
    finally:
        if manager is not None:
            manager.destroy()
        root.destroy()


def test_tag_manager_merge_refreshes_queue_for_target_assignments(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("source-only", "target-only"))
    manager = None
    try:
        source = app.controller.store.create_tag("исходный")
        target = app.controller.store.create_tag("целевой")
        app.controller.store.assign_tag(source.tag_id, ("source-only",))
        app.controller.store.assign_tag(target.tag_id, ("target-only",))
        app.active_tag_ids = {source.tag_id}
        app._refresh_queues()
        assert app.media_tree.get_children() == ("source-only",)
        manager = app_module.TagManagerDialog(root, app.controller.store, app._on_tags_changed)
        manager.tree.selection_set(str(source.tag_id))
        manager.name.set("целевой")

        manager._rename_selected()

        assert app.active_tag_ids == {target.tag_id}
        assert app.media_tree.get_children() == ("source-only", "target-only")
    finally:
        if manager is not None:
            manager.destroy()
        root.destroy()


def test_tag_manager_delete_active_filter_refreshes_unfiltered_queue(tmp_path: Path, monkeypatch) -> None:
    root, app = make_ui_app(tmp_path, ("tagged", "untagged"))
    manager = None
    try:
        tag = app.controller.store.create_tag("удалить")
        app.controller.store.assign_tag(tag.tag_id, ("tagged",))
        app.active_tag_ids = {tag.tag_id}
        app._refresh_queues()
        assert app.media_tree.get_children() == ("tagged",)
        manager = app_module.TagManagerDialog(root, app.controller.store, app._on_tags_changed)
        manager.tree.selection_set(str(tag.tag_id))
        monkeypatch.setattr(app_module.messagebox, "askyesno", lambda *_args, **_kwargs: True)

        manager._delete_selected()

        assert app.active_tag_ids == set()
        assert app.media_tree.get_children() == ("tagged", "untagged")
    finally:
        if manager is not None:
            manager.destroy()
        root.destroy()


def test_tag_filter_dialog_apply_reset_and_cancel_use_real_checkboxes(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    dialog = None
    try:
        first = app.controller.store.create_tag("первый")
        second = app.controller.store.create_tag("второй")
        dialog_class = getattr(app_module, "TagFilterDialog", None)
        assert dialog_class is not None, "TagFilterDialog must be implemented"

        dialog = dialog_class(root, app.controller.store.list_tags(), {first.tag_id})
        assert isinstance(dialog.tag_list, ctk.CTkScrollableFrame)
        dialog.variables[second.tag_id].set(True)
        dialog._apply()
        assert dialog.result == {first.tag_id, second.tag_id}

        dialog = dialog_class(root, app.controller.store.list_tags(), {first.tag_id})
        dialog._reset()
        assert dialog.result == set()

        dialog = dialog_class(root, app.controller.store.list_tags(), {first.tag_id})
        dialog._cancel()
        assert dialog.result is None
    finally:
        if dialog is not None and dialog.winfo_exists():
            dialog.destroy()
        root.destroy()


def test_tag_manager_creates_and_deletes_with_exact_name_confirmation(tmp_path: Path, monkeypatch) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    changes: list[list[str]] = []
    confirmations: list[str] = []
    manager = app_module.TagManagerDialog(
        root,
        app.controller.store,
        lambda _source_id, _target_id: changes.append(
            [item.name for item in app.controller.store.list_tags()]
        ),
    )
    try:
        assert hasattr(manager, "_create_tag"), "tag manager must support creation"
        assert hasattr(manager, "_delete_selected"), "tag manager must support deletion"
        manager.name.set("временный")
        manager._create_tag()
        tag = app.controller.store.list_tags()[0]
        app.controller.store.assign_tag(tag.tag_id, ("one",))
        manager._refresh()
        manager.tree.selection_set(str(tag.tag_id))
        monkeypatch.setattr(
            app_module.messagebox,
            "askyesno",
            lambda _title, message, **_kwargs: confirmations.append(message) or True,
        )

        manager._delete_selected()

        assert confirmations == ["Удалить тег «временный»?"]
        assert changes == [["временный"], []]
        assert app.controller.store.list_tags() == []
        assert app.controller.store.get_candidate("one").candidate_id == "one"
    finally:
        manager.destroy()
        root.destroy()


def test_refresh_tag_controls_drops_deleted_active_filter_and_restores_queue(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        tag = app.controller.store.create_tag("временный")
        app.controller.store.assign_tag(tag.tag_id, ("one",))
        app.active_tag_ids = {tag.tag_id}
        app._refresh_queues()
        assert app.media_tree.get_children() == ("one",)

        app.controller.store.delete_tag(tag.tag_id)
        app._refresh_tag_controls()

        assert app.active_tag_ids == set()
        assert app.media_tree.get_children() == ("one", "two")
    finally:
        root.destroy()


def test_active_tag_chip_removes_filter_and_refreshes_queue(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        tag = app.controller.store.create_tag("котики")
        app.controller.store.assign_tag(tag.tag_id, ("one",))
        app.active_tag_ids = {tag.tag_id}
        app._refresh_queues()
        app._refresh_tag_controls()
        chip_frame = getattr(app, "active_tag_chips", None)
        assert chip_frame is not None, "active filter chips must be visible in the toolbar"
        chips = chip_frame.winfo_children()
        assert [chip.cget("text") for chip in chips] == ["котики ×"]

        chips[0].invoke()

        assert app.active_tag_ids == set()
        assert app.media_tree.get_children() == ("one", "two")
    finally:
        root.destroy()


def test_queue_refresh_clears_inspector_when_filter_hides_selection(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        tag = app.controller.store.create_tag("один")
        app.controller.store.assign_tag(tag.tag_id, ("one",))
        app.media_tree.selection_set(("one",))
        app._show_active_selection()
        assert [chip.cget("text") for chip in app.inspector_tags.winfo_children()] == ["один ×"]

        app.candidate_search.set("two")
        app._refresh_queues()

        assert app.media_tree.selection() == ()
        assert app.preview.cget("text") == "◇\n\nВыберите медиа"
        assert app.details.get("1.0", "end-1c") == ""
        assert app.inspector_tags.winfo_children() == []
    finally:
        root.destroy()


def test_queue_reuses_placeholder_bitmap_for_candidates_of_the_same_kind(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        rows = app.controller.store.list_candidates(media_only=True)

        assert app._thumbnail(rows[0]) is app._thumbnail(rows[1])
    finally:
        root.destroy()


def test_download_event_updates_one_row_without_rebuilding_the_queue(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        app.media_tree.focus("two")
        app.controller.store.set_status("one", JobStatus.READY, progress=1.0)
        app.controller.events.put(UiEvent("one", JobStatus.READY, 1.0))

        app._poll_events()

        assert app.media_tree.set("one", "status") == "Готово"
        assert app.media_tree.focus() == "two"
    finally:
        root.destroy()


def test_selected_candidate_ids_use_the_active_table_in_tree_order(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("two", "one"))
    try:
        app.media_tree.selection_set(("two", "one"))

        assert app._selected_candidate_ids() == ("one", "two")

        app._switch_view("Все ссылки")
        app.links_tree.selection_set(("two",))

        assert app._selected_candidate_ids() == ("two",)
    finally:
        root.destroy()


def test_assign_button_tags_every_selected_candidate(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        app.media_tree.selection_set(("one", "two"))
        app.tag_name.set("реакция")

        app._assign_entered_tag()

        tag = app.controller.store.list_tags()[0]
        assert [item.name for item in app.controller.store.list_tags_for_candidates(["one", "two"], common_only=True)] == [
            tag.name
        ]
        assert app.status_text.get() == "Тег «реакция» назначен: 2"
    finally:
        root.destroy()


def test_assigning_tag_without_selected_candidates_keeps_store_unchanged(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    try:
        app.tag_name.set("реакция")

        app._assign_entered_tag()

        assert app.controller.store.list_tags() == []
    finally:
        root.destroy()


def test_remove_button_removes_entered_tag_from_every_selected_candidate(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        tag = app.controller.store.create_tag("реакция")
        app.controller.store.assign_tag(tag.tag_id, ("one", "two"))
        app.media_tree.selection_set(("one", "two"))
        app.tag_name.set("РЕАКЦИЯ")

        app._remove_entered_tag()

        assert app.controller.store.list_tags_for_candidates(("one", "two"), common_only=True) == []
        assert app.status_text.get() == "Тег «реакция» снят: 2"
    finally:
        root.destroy()


def test_toolbar_tag_actions_show_validation_error_without_callback_exception(tmp_path: Path, monkeypatch) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    outcomes: list[tuple[str, str]] = []
    try:
        app.media_tree.selection_set(("one",))
        app.tag_name.set("неверно,")
        monkeypatch.setattr(
            app_module.messagebox,
            "showerror",
            lambda _title, message, **_kwargs: outcomes.append(("dialog", message)),
        )
        for action in (app._assign_entered_tag, app._remove_entered_tag):
            try:
                action()
            except ValueError as exc:
                outcomes.append(("raised", str(exc)))

        assert outcomes == [
            ("dialog", "Используйте буквы, цифры, пробелы, дефисы и эмодзи"),
            ("dialog", "Используйте буквы, цифры, пробелы, дефисы и эмодзи"),
        ]
        assert app.controller.store.list_tags() == []
    finally:
        root.destroy()


def test_tag_buttons_require_a_selected_candidate(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    try:
        assert app.assign_tag_button.cget("state") == "disabled"
        assert app.remove_tag_button.cget("state") == "disabled"

        app.media_tree.selection_set(("one",))
        app._sync_tag_action_states()

        assert app.assign_tag_button.cget("state") == "normal"
        assert app.remove_tag_button.cget("state") == "normal"
    finally:
        root.destroy()


def test_multiple_selection_shows_only_common_inspector_tags(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one", "two"))
    try:
        common = app.controller.store.create_tag("общее")
        one_only = app.controller.store.create_tag("только один")
        app.controller.store.assign_tag(common.tag_id, ("one", "two"))
        app.controller.store.assign_tag(one_only.tag_id, ("one",))
        app.media_tree.selection_set(("one", "two"))

        app._on_candidate_selected(type("Event", (), {"widget": app.media_tree})())

        assert app.preview.cget("text") == "Выбрано объектов: 2"
        assert app.details.get("1.0", "end-1c") == ""
        chips = app.inspector_tags.winfo_children()
        assert [chip.cget("text") for chip in chips] == ["общее ×"]

        chips[0].invoke()

        assert app.controller.store.list_tags_for_candidates(("one", "two"), common_only=True) == []
    finally:
        root.destroy()


def test_switching_view_clears_inspector_when_new_table_has_no_selection(tmp_path: Path) -> None:
    root, app = make_ui_app(tmp_path, ("one",))
    try:
        tag = app.controller.store.create_tag("общее")
        app.controller.store.assign_tag(tag.tag_id, ("one",))
        app.media_tree.selection_set(("one",))
        app._on_candidate_selected(type("Event", (), {"widget": app.media_tree})())
        assert [chip.cget("text") for chip in app.inspector_tags.winfo_children()] == ["общее ×"]

        app._switch_view("Все ссылки")

        assert app.preview.cget("text") == "◇\n\nВыберите медиа"
        assert app.details.get("1.0", "end-1c") == ""
        assert app.inspector_tags.winfo_children() == []
    finally:
        root.destroy()


def test_app_loads_saved_collection_without_rescanning_archive(tmp_path: Path) -> None:
    output = tmp_path / "output"
    store = CollectorStore(output / "state.sqlite3")
    store.replace_archive(
        [Conversation("chat", "Друг", 1)],
        [MediaCandidate("meme", "https://example.test/meme.jpg", CandidateKind.IMAGE, ())],
    )
    store.create_tag("котики")
    root = ctk.CTk()
    root.withdraw()
    try:
        app = CollectorApp(root, output)
        root.update_idletasks()
        assert app.dialog_tree.exists("dialog:chat")
        assert app.media_tree.exists("meme")
    finally:
        root.destroy()


def test_candidate_search_uses_available_toolbar_width(tmp_path: Path) -> None:
    root = ctk.CTk()
    try:
        app = CollectorApp(root, tmp_path / "output")
        root.update()
        search_entry = getattr(app, "candidate_search_entry", None)

        assert search_entry is not None
        assert search_entry.winfo_width() >= 160
    finally:
        root.destroy()


def test_background_import_keeps_tk_responsive_and_returns_result(tmp_path: Path) -> None:
    root = ctk.CTk()
    root.withdraw()
    release = threading.Event()
    started = threading.Event()
    worker_threads: list[int] = []
    results: list[int] = []
    try:
        app = CollectorApp(root, tmp_path / "output")
        run_import = getattr(app, "_run_background_import", None)

        assert run_import is not None

        def operation(progress):
            worker_threads.append(threading.get_ident())
            started.set()
            progress(1, 2)
            release.wait(timeout=2)
            return 7

        run_import("Читаю архив", operation, results.append)

        assert started.wait(timeout=1)
        marker: list[bool] = []
        root.after(0, lambda: marker.append(True))
        root.update()
        assert marker == [True]
        assert worker_threads != [threading.get_ident()]

        release.set()
        deadline = time.monotonic() + 2
        while not results and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)

        assert results == [7]
        assert app._import_dialog is None
    finally:
        release.set()
        root.destroy()


def test_switching_view_updates_state_and_visible_table(tmp_path: Path) -> None:
    root = ctk.CTk()
    root.withdraw()
    try:
        app = CollectorApp(root, tmp_path / "output")

        app._switch_view("Все ссылки")

        assert app.active_view.get() == "Все ссылки"
        assert app.media_tree.master.winfo_manager() == ""
        assert app.links_tree.master.winfo_manager() == "grid"
    finally:
        root.destroy()


def test_dialog_chooser_uses_the_same_modern_window_shell() -> None:
    root = ctk.CTk()
    root.withdraw()
    chooser = None
    try:
        chooser = DialogChooser(root, [Conversation("1", "Друг", 42)])
        chooser.update_idletasks()

        assert isinstance(chooser, ctk.CTkToplevel)
        assert chooser.tree.exists("1")
        assert chooser.cget("fg_color") == "#080D19"
    finally:
        if chooser is not None:
            chooser.destroy()
        root.destroy()


def test_dialog_chooser_opens_large_and_centered_over_parent() -> None:
    root = ctk.CTk()
    root.geometry("1500x900+100+60")
    root.update()
    chooser = None
    try:
        chooser = DialogChooser(root, [])
        chooser.update()

        assert chooser.winfo_width() == 1360
        assert chooser.winfo_height() == 880
        assert chooser.winfo_x() == root.winfo_rootx() + 70
        assert chooser.winfo_y() == root.winfo_rooty() + 10
    finally:
        if chooser is not None:
            chooser.destroy()
        root.destroy()


def test_dialog_chooser_heading_has_no_typo() -> None:
    root = ctk.CTk()
    root.withdraw()
    chooser = None
    try:
        chooser = DialogChooser(root, [])

        label_texts = [
            child.cget("text")
            for child in chooser.winfo_children()
            if isinstance(child, ctk.CTkLabel)
        ]
        assert "Выберите диалоги" in label_texts
        assert "Выерите диалоги" not in label_texts
    finally:
        if chooser is not None:
            chooser.destroy()
        root.destroy()


def test_dialog_chooser_sorts_message_counts_and_toggles_direction() -> None:
    root = ctk.CTk()
    root.withdraw()
    chooser = None
    try:
        chooser = DialogChooser(
            root,
            [
                Conversation("small", "Мало", 2),
                Conversation("large", "Много", 120),
                Conversation("middle", "Средне", 18),
            ],
        )

        assert chooser.tree.get_children() == ("large", "middle", "small")

        chooser._sort_by_messages()

        assert chooser.tree.get_children() == ("small", "middle", "large")
    finally:
        if chooser is not None:
            chooser.destroy()
        root.destroy()


def _double_click(tree, candidate_id: str, column: str, monkeypatch) -> object:
    """A double click on one column of one row.

    ``bbox`` is empty in a withdrawn window, so the two hit tests are answered
    directly; every step after them is the real handler.
    """
    monkeypatch.setattr(tree, "identify_row", lambda _y: candidate_id)
    monkeypatch.setattr(tree, "identify_column", lambda _x: column)
    return SimpleNamespace(widget=tree, x=1, y=1)


def _single_candidate_app(tmp_path: Path, *, ready: bool) -> tuple[ctk.CTk, CollectorApp]:
    """An app with one row in the table, downloaded or not."""
    root = ctk.CTk()
    root.withdraw()
    app = CollectorApp(root, tmp_path / "output")
    app.controller.store.replace_archive(
        [],
        [MediaCandidate("cand", "https://vk.com/clip-1_2", CandidateKind.VIDEO, ())],
    )
    if ready:
        output = tmp_path / "output" / "videos"
        output.mkdir(parents=True, exist_ok=True)
        saved = output / "clip.mp4"
        saved.write_bytes(b"video")
        app.controller.store.set_status("cand", JobStatus.READY, progress=1.0, local_path=str(saved))
    app._refresh_all()
    root.update_idletasks()
    return root, app


def test_double_click_on_object_opens_the_saved_file(tmp_path: Path, monkeypatch) -> None:
    """The «Объект» column is the file in the collection; a click must open it."""
    root, app = _single_candidate_app(tmp_path, ready=True)
    opened: list[object] = []
    monkeypatch.setattr(app_module.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(app_module.webbrowser, "open", lambda url: opened.append(url))
    try:
        event = _double_click(app.media_tree, "cand", "#0", monkeypatch)

        result = app._on_row_click(event)

        assert result == "break", "opening must not fall through to the default handler"
        assert opened == [Path(app.controller.store.get_candidate("cand").local_path)]
    finally:
        root.destroy()


def test_double_click_on_the_link_column_opens_the_source_page(tmp_path: Path, monkeypatch) -> None:
    """The «Источник» column always means the page, even when a file exists."""
    root, app = _single_candidate_app(tmp_path, ready=True)
    opened: list[object] = []
    monkeypatch.setattr(app_module.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(app_module.webbrowser, "open", lambda url: opened.append(url))
    try:
        event = _double_click(app.media_tree, "cand", "#1", monkeypatch)

        app._on_row_click(event)

        assert opened == ["https://vk.com/clip-1_2"]
        assert "https://vk.com/clip-1_2" in app.status_text.get()
    finally:
        root.destroy()


def test_double_click_on_object_falls_back_to_the_link(tmp_path: Path, monkeypatch) -> None:
    """An object with no file yet is still a link: opening it must do something."""
    root, app = _single_candidate_app(tmp_path, ready=False)
    opened: list[object] = []
    monkeypatch.setattr(app_module.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(app_module.webbrowser, "open", lambda url: opened.append(url))
    try:
        event = _double_click(app.media_tree, "cand", "#0", monkeypatch)

        app._on_row_click(event)

        assert opened == ["https://vk.com/clip-1_2"]
    finally:
        root.destroy()


def test_a_click_on_a_neutral_column_opens_nothing(tmp_path: Path, monkeypatch) -> None:
    """Status and size are read-only: clicking them must not launch anything."""
    root, app = _single_candidate_app(tmp_path, ready=True)
    opened: list[object] = []
    monkeypatch.setattr(app_module.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(app_module.webbrowser, "open", lambda url: opened.append(url))
    try:
        event = _double_click(app.media_tree, "cand", "#2", monkeypatch)

        result = app._on_row_click(event)

        assert result is None
        assert opened == []
    finally:
        root.destroy()


def test_finished_queue_says_it_is_finished(tmp_path: Path) -> None:
    """An empty queue is a finished run, not a stalled one."""
    root, app = _single_candidate_app(tmp_path, ready=True)
    try:
        # The state a real run starts from: a fresh announcement and no notice.
        app._completion_announced = False
        app.status_text.set("Проверка и скачивание запущены")

        app._refresh_total_progress()

        assert app.total_progress.get() == 1.0
        assert "Готово" in app.status_text.get()
        assert "Повторить ошибки" in app.status_text.get()
    finally:
        root.destroy()


def test_verdicts_do_not_hold_the_progress_bar_back(tmp_path: Path) -> None:
    """A refused link is a finished verdict, so it must not count as pending."""
    root, app = _single_candidate_app(tmp_path, ready=True)
    try:
        app.controller.store.set_status("cand", JobStatus.UNSUPPORTED)

        app._refresh_total_progress()

        assert app.total_progress.get() == 1.0, "a verdict is not unfinished work"
    finally:
        root.destroy()
