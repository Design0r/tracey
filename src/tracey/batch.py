import logging
from collections.abc import Mapping, Sequence
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

from tracey.img import ExportResult, execute_jobs, export_workers
from tracey.overview import OverviewError, tiles_for, write_overview
from tracey.store import ExportProfile

log = logging.getLogger(__name__)


class ExportWorker(QThread):
    exported = Signal(object)
    overview_written = Signal(object, str)

    def __init__(
        self,
        jobs: list[tuple[Path, ExportProfile]],
        output_dir: Path,
        masks: dict[Path, Path] | None = None,
        shadows: dict[Path, Path] | None = None,
        names: dict[Path, str] | None = None,
        overviews: Mapping[Path, Sequence[Path]] | None = None,
        exported: Mapping[Path, Sequence[Path]] | None = None,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.jobs = jobs
        self.output_dir = output_dir
        self.masks = masks or {}
        self.shadows = shadows or {}
        self.names = names or {}
        self.overviews = overviews or {}
        self.earlier = exported or {}

    def run(self) -> None:
        results = execute_jobs(
            self.jobs,
            self.output_dir,
            self.report,
            self.masks,
            self.isInterruptionRequested,
            self.shadows,
            self.names,
            workers=export_workers(),
        )
        if self.overviews and not self.isInterruptionRequested():
            self.write_overviews(results)

    def report(self, result: ExportResult) -> bool:
        self.exported.emit(result)
        return not self.isInterruptionRequested()

    def write_overviews(self, results: list[ExportResult]) -> None:
        outputs = {**self.earlier}
        outputs.update({r.source: r.outputs for r in results if not r.error})
        for path, sources in self.overviews.items():
            tiles = tiles_for(sources, outputs)
            if not tiles:
                continue
            try:
                write_overview(path, tiles)
            except OverviewError as e:
                log.warning("failed to write overview %s: %s", path, e)
                self.overview_written.emit(path, str(e))
            except Exception as e:
                log.exception("unexpected error while writing overview %s", path)
                self.overview_written.emit(path, f"unexpected error: {e}")
            else:
                log.info("wrote overview %s", path)
                self.overview_written.emit(path, "")
