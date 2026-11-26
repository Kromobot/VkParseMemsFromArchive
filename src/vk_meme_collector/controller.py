"""Application orchestration independent from Tk widgets."""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable

from .archive import VkArchiveReader
from .cookies import CookieSource, resolve_cookie_source
from .domain import Conversation, JobStatus
from .pipeline import DownloadPipeline, UiEvent, YtDlpClient
from .reports import ReportWriter
from .storage import CollectorStore

DEFAULT_MAX_WORKERS = 10
POLL_SECONDS = 0.05


class RunGate:
    """Shared pause/stop state for the coordinator and the workers.

    Pausing used to stop only the coordinator, so up to ``max_workers`` downloads
    already in flight ran to completion and the button looked broken. Both the
    coordinator and every worker block on this one gate, so a pause takes effect
    within the poll interval and resume continues exactly where it left off.
    """

    def __init__(self) -> None:
        self._running = threading.Event()
        self._running.set()
        self._stop = threading.Event()

    @property
    def paused(self) -> bool:
        return not self._running.is_set() and not self._stop.is_set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def wait(self) -> bool:
        """Block while paused. True to continue working, False when stopped."""
        while not self._running.wait(timeout=POLL_SECONDS):
            if self._stop.is_set():
                return False
        return not self._stop.is_set()

    def should_run(self) -> bool:
        """Non-blocking check for a worker: leave the job queued while paused."""
        return self._running.is_set() and not self._stop.is_set()

    def pause(self) -> None:
        self._running.clear()

    def resume(self) -> None:
        self._running.set()

    def stop(self) -> None:
        self._stop.set()
        self._running.set()

    def stop_after_current(self) -> None:
        """Refuse new work, but stay paused if the user had paused."""
        self._stop.set()


class PipelineRunner:
    """Hands candidates to a worker pool; work stops when the gate says so."""

    def __init__(self, pipeline: DownloadPipeline, max_workers: int = 4, *, gate: RunGate | None = None) -> None:
        self.pipeline = pipeline
        self.max_workers = max_workers
        self.gate = gate or RunGate()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def paused(self) -> bool:
        """True only when the user paused; stopping must not look like pausing."""
        return self.gate.paused

    @property
    def stopping(self) -> bool:
        return self.gate.stopping

    def start(self, candidate_ids: list[str]) -> None:
        if self.running:
            return
        self.gate.resume()
        self._thread = threading.Thread(
            target=self._run,
            args=(candidate_ids,),
            daemon=True,
            name="collector-coordinator",
        )
        self._thread.start()

    def _run(self, candidate_ids: list[str]) -> None:
        futures: set[Future[None]] = set()
        with ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="collector") as executor:
            for candidate_id in candidate_ids:
                if not self.gate.wait():
                    break
                while len(futures) >= self.max_workers:
                    done, futures = wait(futures, return_when="FIRST_COMPLETED")
                    for completed in done:
                        completed.result()
                futures.add(executor.submit(self.pipeline.process_candidate, candidate_id))
            if futures:
                wait(futures)
                for completed in futures:
                    completed.result()

    def pause(self) -> None:
        self.gate.pause()

    def resume(self) -> None:
        self.gate.resume()

    def stop_after_current(self) -> None:
        """Let the coordinator leave its loop instead of faking a pause."""
        # Workers keep running the futures they already hold: stopping must not
        # throw away a download that is halfway done.
        self.gate.stop_after_current()


class CollectorController:
    def __init__(self, output_root: str | Path) -> None:
        self.output_root = Path(output_root)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.store = CollectorStore(self.output_root / "state.sqlite3")
        self.events: queue.Queue[UiEvent] = queue.Queue()
        self._reader: VkArchiveReader | None = None
        self._conversations: list[Conversation] = []
        self.runner: PipelineRunner | None = None
        self.pipeline: DownloadPipeline | None = None
        self.cookie_source: CookieSource | None = None
        self.cookie_notice = ""

    def scan_archive(
        self,
        archive_path: str | Path,
        progress: Callable[[int, int], None] | None = None,
    ) -> list[Conversation]:
        reader = VkArchiveReader(archive_path)
        conversations = reader.scan(progress)
        self._reader = reader
        self._conversations = conversations
        return conversations

    def prepare_dialogs(
        self,
        selected_ids: set[str],
        progress: Callable[[int, int], None] | None = None,
    ) -> int:
        if self._reader is None:
            raise RuntimeError("scan an archive before selecting dialogs")
        selected = [item for item in self._conversations if item.conversation_id in selected_ids]
        candidates = self._reader.iter_candidates(selected_ids, progress)
        self.store.replace_archive(selected, candidates)
        return len(candidates)

    def start(
        self,
        browser: str | None = None,
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
        staging_root: Path | None = None,
        cookie_source: CookieSource | None = None,
    ) -> None:
        if self.runner and self.runner.running:
            return
        self.store.recover_interrupted()
        if cookie_source is not None:
            # «Обновить куки» already read the browser; reusing its result keeps
            # the browser out of the loop entirely.
            self._release_cookies()
            self.cookie_source = cookie_source
        else:
            self._release_cookies()
            # Cookies are read exactly once per run: failing to read them must
            # not cost every video in the queue. The exported file lands in the
            # collection, so a later run can reuse it without the browser.
            self.cookie_source = resolve_cookie_source(
                browser,
                staging_root=staging_root,
                work_root=self.output_root / ".work",
            )
        # One gate for the coordinator and for every worker, so a pause is not
        # just "stop handing out new work".
        gate = RunGate()
        self.runner = PipelineRunner(None, max_workers=max_workers, gate=gate)  # type: ignore[arg-type]
        pipeline = DownloadPipeline(
            self.store,
            self.output_root,
            video_client=YtDlpClient(cookie_source=self.cookie_source.options),
            event_sink=self.events.put,
            cookie_source=self.cookie_source.options,
            max_workers=max_workers,
            # Non-blocking on purpose: a worker that already holds a candidate
            # leaves it queued instead of parking on the gate.
            pause_gate=gate.should_run,
        )
        self.runner.pipeline = pipeline
        self.pipeline = pipeline
        self.cookie_notice = self.cookie_source.notice()
        # Priority: in-flight first, then everything that already failed once,
        # then videos before links - not the arbitrary hash order of the table.
        self.runner.start(self.store.list_pending_prioritized())

    def release_cookie_source(self) -> None:
        """Drop the prepared profile once nothing needs it anymore."""
        self._release_cookies()
        self.cookie_source = None

    def notice(self) -> str:
        """Cookie warning that must stay visible after the run starts."""
        for statement in (self.cookie_notice, self.pipeline.cookie_statement() if self.pipeline else ""):
            if statement:
                return statement
        return ""

    def retry_failed(self) -> int:
        return self.store.requeue_failed()

    def stop(self) -> None:
        if self.runner:
            self.runner.stop_after_current()
        self._release_cookies()

    def _release_cookies(self) -> None:
        if self.cookie_source is not None:
            self.cookie_source.close()
            self.cookie_source = None

    def write_reports(self) -> tuple[Path, Path]:
        return ReportWriter(self.store, self.output_root).write()
