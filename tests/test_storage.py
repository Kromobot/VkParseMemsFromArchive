from datetime import UTC, datetime
from pathlib import Path
import sqlite3

from vk_meme_collector.domain import CandidateKind, Conversation, JobStatus, MediaCandidate, Occurrence
from vk_meme_collector.storage import CollectorStore


def prepared_store_with_candidates(tmp_path: Path, *candidate_ids: str) -> CollectorStore:
    store = CollectorStore(tmp_path / "state.sqlite3")
    candidates = [
        MediaCandidate(
            candidate_id,
            f"https://example.test/{candidate_id}.jpg",
            CandidateKind.IMAGE,
            (),
        )
        for candidate_id in candidate_ids
    ]
    store.replace_archive([], candidates)
    return store


def _is_open(connection: sqlite3.Connection) -> bool:
    try:
        connection.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return False
    return True


def test_store_reuses_one_connection_per_thread(tmp_path: Path, monkeypatch) -> None:
    """Opening a connection per status write cost about 11 ms: it must be reused.

    ``with sqlite3.connect(...)`` only commits - it never closes - so the old
    code both leaked handles and paid the WAL lock on every single write.
    """
    store = prepared_store_with_candidates(tmp_path, "one")
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracking_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    # Opening the first connection happens after patching, so it is counted.
    store.set_status("one", JobStatus.CHECKING, progress=0.1)
    before = len(opened)

    for _ in range(5):
        store.set_status("one", JobStatus.CHECKING, progress=0.5)
    store.get_job("one")
    store.list_candidates()

    made = opened[before:]
    assert len(made) == 0, f"five writes opened {len(made)} more connections"

    store.close()
    assert [connection for connection in opened if _is_open(connection)] == []


def test_store_close_releases_the_database_file(tmp_path: Path) -> None:
    """On Windows an open connection keeps the file locked for everyone else."""
    path = tmp_path / "state.sqlite3"
    store = CollectorStore(path)
    store.replace_archive([], [MediaCandidate("one", "https://example.test/1.jpg", CandidateKind.IMAGE, ())])
    store.set_status("one", JobStatus.READY, progress=1.0)
    store.get_job("one")

    store.close()
    path.unlink()

    assert not path.exists()


def test_a_finished_verdict_is_not_scheduled_again(tmp_path: Path) -> None:
    """A verdict is not work: re-checking thousands of refused links cost hours.

    Every launch used to re-queue everything that was not downloaded, so the
    same unsupported and too-long links were fetched over and over while the
    progress bar stayed at zero. Only «Повторить ошибки» returns them.
    """
    store = prepared_store_with_candidates(tmp_path, "aaa", "bbb", "ccc", "ddd", "eee")
    store.set_status("aaa", JobStatus.READY, progress=1.0)
    store.set_status("eee", JobStatus.READY, progress=1.0)
    store.set_status("bbb", JobStatus.UNSUPPORTED)
    store.set_status("ccc", JobStatus.AUTH_REQUIRED)
    store.set_status("ddd", JobStatus.TOO_LARGE)

    assert store.list_pending_prioritized() == [], "verdicts must not come back by themselves"

    assert store.requeue_failed() == 3

    pending = store.list_pending_prioritized()

    assert sorted(pending) == ["bbb", "ccc", "ddd"], "the retry button returns them"


def test_pending_priority_keeps_requeued_retries_in_the_queue(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "one", "two", "three")
    for candidate_id in ("one", "two", "three"):
        store.set_status(candidate_id, JobStatus.UNSUPPORTED)

    assert store.requeue_failed() == 3

    pending = store.list_pending_prioritized()

    assert sorted(pending) == ["one", "three", "two"]
    assert all(store.get_job(candidate_id).status is JobStatus.QUEUED for candidate_id in pending)


def test_pending_priority_orders_videos_before_links(tmp_path: Path) -> None:
    """Videos are what the user came for; plain links are the bulk of the queue."""
    store = CollectorStore(tmp_path / "state.sqlite3")
    store.replace_archive(
        [],
        [
            MediaCandidate("link", "https://example.test/article", CandidateKind.LINK, ()),
            MediaCandidate("video", "https://vk.com/clip-1_2", CandidateKind.VIDEO, ()),
            MediaCandidate("image", "https://example.test/1.jpg", CandidateKind.IMAGE, ()),
        ],
    )

    pending = store.list_pending_prioritized()

    assert pending.index("video") < pending.index("image") < pending.index("link")


def test_conversation_counts_come_from_one_query(tmp_path: Path) -> None:
    """The dialog list ran a full candidate query per dialog: a second of freeze."""
    store = CollectorStore(tmp_path / "state.sqlite3")
    moment = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    store.replace_archive(
        [Conversation("chat", "Саша", 2)],
        [
            MediaCandidate(
                "ready-one",
                "https://example.test/1.jpg",
                CandidateKind.IMAGE,
                (Occurrence("chat", "m1", "Саша", moment, "https://example.test/1.jpg"),),
            ),
            MediaCandidate(
                "failed-one",
                "https://example.test/2.jpg",
                CandidateKind.IMAGE,
                (Occurrence("chat", "m2", "Саша", moment, "https://example.test/2.jpg"),),
            ),
            MediaCandidate(
                "busy-one",
                "https://example.test/3.jpg",
                CandidateKind.IMAGE,
                (Occurrence("chat", "m3", "Саша", moment, "https://example.test/3.jpg"),),
            ),
        ],
    )
    store.set_status("ready-one", JobStatus.READY, progress=1.0)
    store.set_status("failed-one", JobStatus.UNSUPPORTED)
    store.set_status("busy-one", JobStatus.DOWNLOADING, progress=0.5)

    counts = store.count_by_conversation()

    ready, busy = 1, 1
    assert counts["chat"] == (3, ready, busy)


def test_conversation_counts_do_not_double_count_shared_candidates(tmp_path: Path) -> None:
    """One candidate seen in two dialogs must not inflate either dialog."""
    store = CollectorStore(tmp_path / "state.sqlite3")
    moment = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    shared = "https://example.test/same.jpg"
    store.replace_archive(
        [Conversation("first", "Саша", 1), Conversation("second", "Аня", 1)],
        [
            MediaCandidate(
                "shared",
                shared,
                CandidateKind.IMAGE,
                (
                    Occurrence("first", "m1", "Саша", moment, shared),
                    Occurrence("second", "m2", "Аня", moment, shared),
                ),
            )
        ],
    )
    store.set_status("shared", JobStatus.READY, progress=1.0)

    counts = store.count_by_conversation()

    assert counts["first"] == (1, 1, 0)
    assert counts["second"] == (1, 1, 0)


def test_store_assigns_and_removes_one_tag_for_multiple_candidates(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "one", "two")
    tag = store.create_tag("реакция")

    assert store.assign_tag(tag.tag_id, ["one", "two"]) == 2
    assert [item.name for item in store.list_tags_for_candidates(["one", "two"], common_only=True)] == ["реакция"]
    assert store.remove_tag(tag.tag_id, ["one"]) == 1
    assert store.list_tags_for_candidates(["one", "two"], common_only=True) == []


def test_tag_assignment_survives_candidate_disappearing_and_returning(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "stable")
    tag = store.create_tag("вечный")
    store.assign_tag(tag.tag_id, ["stable"])

    store.replace_archive([], [])
    assert store.list_candidates(tag_ids=[tag.tag_id]) == []

    store.replace_archive(
        [],
        [MediaCandidate("stable", "https://example.test/stable.jpg", CandidateKind.IMAGE, ())],
    )
    assert [row.candidate_id for row in store.list_candidates(tag_ids=[tag.tag_id])] == ["stable"]


def test_candidate_filter_requires_all_selected_tags(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "both", "cats-only", "none")
    cats = store.create_tag("котики")
    reaction = store.create_tag("реакция")
    store.assign_tag(cats.tag_id, ["both", "cats-only"])
    store.assign_tag(reaction.tag_id, ["both"])

    rows = store.list_candidates(tag_ids=[cats.tag_id, reaction.tag_id])

    assert [row.candidate_id for row in rows] == ["both"]


def test_renaming_to_existing_tag_merges_assignments(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "one", "two")
    cats = store.create_tag("котики")
    reactions = store.create_tag("реакции")
    store.assign_tag(cats.tag_id, ["one"])
    store.assign_tag(reactions.tag_id, ["two"])

    merged = store.rename_tag(reactions.tag_id, "КОТИКИ")

    assert merged.tag_id == cats.tag_id
    assert [tag.name for tag in store.list_tags_for_candidates(["one"])] == ["котики"]
    assert [tag.name for tag in store.list_tags_for_candidates(["two"])] == ["котики"]


def test_rename_tag_counts_only_current_candidates(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "visible", "dormant")
    tag = store.create_tag("старое")
    store.assign_tag(tag.tag_id, ("visible", "dormant"))
    store.replace_archive(
        [],
        [MediaCandidate("visible", "https://example.test/visible.jpg", CandidateKind.IMAGE, ())],
    )

    renamed = store.rename_tag(tag.tag_id, "новое")

    assert renamed.assignment_count == 1


def test_merged_rename_counts_only_current_candidates(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "visible", "dormant")
    target = store.create_tag("целевой")
    source = store.create_tag("исходный")
    store.assign_tag(target.tag_id, ("visible",))
    store.assign_tag(source.tag_id, ("dormant",))
    store.replace_archive(
        [],
        [MediaCandidate("visible", "https://example.test/visible.jpg", CandidateKind.IMAGE, ())],
    )

    merged = store.rename_tag(source.tag_id, "целевой")

    assert merged.assignment_count == 1


def test_deleting_tag_keeps_candidates(tmp_path: Path) -> None:
    store = prepared_store_with_candidates(tmp_path, "one")
    tag = store.create_tag("удалить")
    store.assign_tag(tag.tag_id, ["one"])

    store.delete_tag(tag.tag_id)

    assert store.get_candidate("one").candidate_id == "one"
    assert store.list_tags() == []


def test_store_lists_one_candidate_in_every_source_dialog(tmp_path: Path) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    conversations = [Conversation("one", "Саша", 1), Conversation("two", "Аня", 1)]
    source = "https://example.test/meme.jpg"
    candidate = MediaCandidate(
        candidate_id="abc",
        canonical_url=source,
        kind=CandidateKind.IMAGE,
        occurrences=(
            Occurrence("one", "1", "Саша", datetime(2026, 8, 1, tzinfo=UTC), source),
            Occurrence("two", "2", "Аня", datetime(2026, 8, 2, tzinfo=UTC), source),
        ),
    )

    store.replace_archive(conversations, [candidate])

    assert [item.candidate_id for item in store.list_candidates("one")] == ["abc"]
    assert [item.candidate_id for item in store.list_candidates("two")] == ["abc"]


def test_store_counts_statuses_globally_and_for_one_dialog(tmp_path: Path) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    conversations = [Conversation("one", "Саша", 1), Conversation("two", "Аня", 1)]
    first_url = "https://example.test/first.jpg"
    second_url = "https://example.test/second.jpg"
    store.replace_archive(
        conversations,
        [
            MediaCandidate(
                "first",
                first_url,
                CandidateKind.IMAGE,
                (Occurrence("one", "1", "Саша", datetime(2026, 8, 1, tzinfo=UTC), first_url),),
            ),
            MediaCandidate(
                "second",
                second_url,
                CandidateKind.IMAGE,
                (Occurrence("two", "2", "Аня", datetime(2026, 8, 2, tzinfo=UTC), second_url),),
            ),
        ],
    )
    store.set_status("first", JobStatus.READY, progress=1.0)
    store.set_status("second", JobStatus.DOWNLOADING, progress=0.5)

    assert store.count_statuses() == {JobStatus.DOWNLOADING: 1, JobStatus.READY: 1}
    assert store.count_statuses("one") == {JobStatus.READY: 1}


def test_store_recovers_interrupted_work_as_queued(tmp_path: Path) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    candidate = MediaCandidate("abc", "https://example.test/a.jpg", CandidateKind.IMAGE, ())
    store.replace_archive([], [candidate])
    store.set_status("abc", JobStatus.DOWNLOADING, progress=0.4)

    recovered = store.recover_interrupted()

    assert recovered == 1
    assert store.get_job("abc").status is JobStatus.QUEUED
    assert store.get_job("abc").progress == 0.0


def test_store_marks_second_equal_hash_as_duplicate_of_first(tmp_path: Path) -> None:
    store = CollectorStore(tmp_path / "state.sqlite3")
    first = MediaCandidate("first", "https://example.test/a.jpg", CandidateKind.IMAGE, ())
    second = MediaCandidate("second", "https://example.test/b.jpg", CandidateKind.IMAGE, ())
    store.replace_archive([], [first, second])

    duplicate = store.finalize_content("first", "same-hash", "collection/images/same.jpg", "phash")
    repeated = store.finalize_content("second", "same-hash", "unused.jpg", "phash")

    assert duplicate is None
    assert repeated == "collection/images/same.jpg"
    assert store.get_job("second").status is JobStatus.DUPLICATE
    assert store.get_job("second").local_path == "collection/images/same.jpg"


def test_store_migrates_existing_database_and_deduplicates_tag_names(tmp_path: Path) -> None:
    database_path = tmp_path / "state.sqlite3"
    with sqlite3.connect(database_path) as database:
        database.executescript(
            """
            CREATE TABLE conversations (
                conversation_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                message_count INTEGER NOT NULL
            );
            CREATE TABLE candidates (
                candidate_id TEXT PRIMARY KEY,
                canonical_url TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                thumbnail_url TEXT
            );
            CREATE TABLE occurrences (
                candidate_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                source_url TEXT NOT NULL,
                PRIMARY KEY (candidate_id, conversation_id, message_id, source_url)
            );
            CREATE TABLE jobs (
                candidate_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                progress REAL NOT NULL DEFAULT 0,
                local_path TEXT,
                error TEXT,
                content_hash TEXT,
                perceptual_hash TEXT,
                duplicate_of TEXT
            );
            INSERT INTO conversations VALUES ('legacy-chat', 'Старый чат', 1);
            INSERT INTO candidates VALUES ('legacy-candidate', 'https://example.test/legacy.jpg', 'image', '', NULL);
            INSERT INTO occurrences VALUES ('legacy-candidate', 'legacy-chat', 'message-1', 'Автор', '2026-08-20T12:00:00+00:00', 'https://example.test/legacy.jpg');
            INSERT INTO jobs(candidate_id, status, progress) VALUES ('legacy-candidate', 'queued', 0);
            """
        )

    store = CollectorStore(database_path)

    assert [item.conversation_id for item in store.list_conversations()] == ["legacy-chat"]
    assert store.get_candidate("legacy-candidate").canonical_url == "https://example.test/legacy.jpg"
    assert store.get_job("legacy-candidate").status is JobStatus.QUEUED
    with store._connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('tags', 'candidate_tags')"
            )
        }
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_candidate_tags_tag'"
            )
        }
    assert tables == {"tags", "candidate_tags"}
    assert indexes == {"idx_candidate_tags_tag"}

    first = store.create_tag("Котики")
    second = store.create_tag("  котики ")

    assert second.tag_id == first.tag_id
    assert [tag.name for tag in store.list_tags()] == ["Котики"]
