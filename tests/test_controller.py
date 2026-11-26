from pathlib import Path
import threading
import time
from zipfile import ZipFile

from vk_meme_collector.controller import CollectorController, PipelineRunner, RunGate


def test_controller_prepares_only_selected_dialogs(tmp_path: Path) -> None:
    archive_path = tmp_path / "vk.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "messages/index-messages.html",
            '<a href="1/messages0.html">Саша</a><a href="2/messages0.html">Аня</a>',
        )
        archive.writestr(
            "messages/1/messages0.html",
            '<div class="ui_crumb">Саша</div><div class="item"><div class="message__header">Саша, 27 авг 2026 в 12:00:00</div><a href="https://example.test/a.jpg">A</a></div>',
        )
        archive.writestr(
            "messages/2/messages0.html",
            '<div class="ui_crumb">Аня</div><div class="item"><div class="message__header">Аня, 27 авг 2026 в 12:00:00</div><a href="https://example.test/b.jpg">B</a></div>',
        )
    controller = CollectorController(tmp_path / "output")

    dialogs = controller.scan_archive(archive_path)
    count = controller.prepare_dialogs({"2"})

    assert [dialog.title for dialog in dialogs] == ["Саша", "Аня"]
    assert count == 1
    assert [dialog.title for dialog in controller.store.list_conversations()] == ["Аня"]
    assert controller.store.list_candidates()[0].canonical_url == "https://example.test/b.jpg"


class RecordingPipeline:
    """Records handed-out candidates and can hold the first one open."""

    def __init__(self, hold: threading.Event | None = None, *, step_seconds: float = 0.0) -> None:
        self.processed: list[str] = []
        self.hold = hold
        self.step_seconds = step_seconds
        self.release = threading.Event()
        self.lock = threading.Lock()

    def process_candidate(self, candidate_id: str) -> None:
        with self.lock:
            self.processed.append(candidate_id)
            first = len(self.processed) == 1
        if self.step_seconds:
            time.sleep(self.step_seconds)
        if self.hold is not None and first:
            self.hold.set()
            self.release.wait(2.0)


class GatedPipeline(RecordingPipeline):
    """Honours the shared gate, the way the real pipeline does."""

    def __init__(
        self,
        gate: RunGate,
        hold: threading.Event | None = None,
        *,
        step_seconds: float = 0.0,
    ) -> None:
        super().__init__(hold=hold, step_seconds=step_seconds)
        self.gate = gate

    def process_candidate(self, candidate_id: str) -> None:
        if not self.gate.wait():
            return
        super().process_candidate(candidate_id)


def test_stop_after_current_is_not_a_pause(tmp_path: Path) -> None:
    """`Остановить` used to leave the pause flag engaged, so the button lied."""
    runner = PipelineRunner(RecordingPipeline(), max_workers=1)

    runner.start(["a", "b", "c"])
    runner.stop_after_current()
    assert runner._thread is not None
    runner._thread.join(timeout=10)

    assert runner.paused is False
    assert runner.stopping is True
    assert len(runner.pipeline.processed) < 3


def test_pause_flag_reflects_state(tmp_path: Path) -> None:
    runner = PipelineRunner(RecordingPipeline(), max_workers=1)

    assert runner.paused is False
    runner.start(["a"])
    runner.pause()
    assert runner.paused is True
    runner.resume()
    assert runner.paused is False
    assert runner._thread is not None
    runner._thread.join(timeout=10)


def test_pause_stops_handing_out_new_candidates(tmp_path: Path) -> None:
    """The old pause let every already-submitted download run to the end."""
    pipeline = RecordingPipeline(hold=threading.Event())
    # One worker means the coordinator may hold at most one more candidate than
    # is being processed, so the pause has to be the thing that stops progress.
    runner = PipelineRunner(pipeline, max_workers=1)

    runner.start([f"c{index}" for index in range(8)])
    deadline = time.monotonic() + 5
    while not pipeline.hold.is_set() and time.monotonic() < deadline:
        time.sleep(0.01)
    runner.pause()

    # The queue must not drain while paused, however long we wait.
    time.sleep(1.0)
    while_paused = len(pipeline.processed)
    time.sleep(0.5)
    assert len(pipeline.processed) == while_paused, "paused run kept handing out work"
    assert while_paused <= 2, f"pause handed out {while_paused} candidates"

    pipeline.release.set()
    runner.resume()
    assert runner._thread is not None
    runner._thread.join(timeout=10)

    assert pipeline.processed == [f"c{index}" for index in range(8)]


def test_every_worker_honours_the_pause_not_just_the_coordinator(tmp_path: Path) -> None:
    """Reproduces the defect: in-flight futures used to run through the pause."""
    gate = RunGate()
    # Each candidate takes real time, so the queue cannot drain in the window
    # between the pause click and the assertion.
    pipeline = GatedPipeline(gate, step_seconds=0.03)
    runner = PipelineRunner(pipeline, max_workers=4, gate=gate)

    runner.start([f"c{index}" for index in range(40)])
    deadline = time.monotonic() + 5
    while len(pipeline.processed) < 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    runner.pause()

    time.sleep(0.2)
    while_paused = len(pipeline.processed)
    time.sleep(0.4)

    assert len(pipeline.processed) == while_paused, "workers kept starting candidates while paused"
    assert while_paused < 40, f"pause did nothing: all {while_paused} candidates ran"

    runner.resume()
    assert runner._thread is not None
    runner._thread.join(timeout=30)
    assert len(pipeline.processed) == 40


class StubProbe:
    """Answers instantly: the gate is under test here, not the network."""

    def __init__(self) -> None:
        self.calls = 0

    def probe(self, url: str):
        from vk_meme_collector.domain import JobStatus
        from vk_meme_collector.network import ProbeResult

        self.calls += 1
        return ProbeResult(JobStatus.READY, url, "text/html")


def test_pipeline_candidate_waits_instead_of_starting_while_paused(tmp_path: Path) -> None:
    """A candidate already handed to a worker must not start while paused."""
    from vk_meme_collector.domain import CandidateKind, MediaCandidate
    from vk_meme_collector.pipeline import DownloadPipeline
    from vk_meme_collector.storage import CollectorStore

    store = CollectorStore(tmp_path / "state.sqlite3")
    store.replace_archive(
        [], [MediaCandidate("link", "https://example.test/x", CandidateKind.LINK, ())]
    )
    probe = StubProbe()
    gate = RunGate()
    gate.pause()
    pipeline = DownloadPipeline(store, tmp_path / "output", probe=probe, pause_gate=gate.should_run)

    pipeline.process_candidate("link")

    assert store.get_job("link").status.value == "queued", "paused pipeline must not touch the job"
    assert probe.calls == 0, "a paused candidate must not reach the network"

    gate.resume()
    pipeline.process_candidate("link")

    assert probe.calls == 1
    assert store.get_job("link").status.value == "ready"

