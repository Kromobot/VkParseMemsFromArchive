"""Human-readable HTML and machine-readable CSV run reports."""

from __future__ import annotations

import csv
import html
from datetime import datetime
from pathlib import Path

from .domain import JobStatus
from .storage import CollectorStore, ReportRecord
from .similarity import FingerprintItem, group_similar_fingerprints


class ReportWriter:
    def __init__(self, store: CollectorStore, output_root: str | Path) -> None:
        self.store = store
        self.output_root = Path(output_root)

    def write(self) -> tuple[Path, Path]:
        self.output_root.mkdir(parents=True, exist_ok=True)
        records = self.store.report_records()
        html_path = self.output_root / "report.html"
        csv_path = self.output_root / "failures.csv"
        html_path.write_text(self._html(records), encoding="utf-8")
        with csv_path.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["dialog", "sender", "date", "kind", "status", "url", "error"])
            for record in records:
                if record.status in {JobStatus.READY, JobStatus.DUPLICATE}:
                    continue
                writer.writerow(
                    [
                        record.conversation_title,
                        record.sender,
                        record.sent_at,
                        record.kind.value,
                        record.status.value,
                        record.source_url,
                        record.error or "",
                    ]
                )
        return html_path, csv_path

    @staticmethod
    def _html(records: list[ReportRecord]) -> str:
        rows = []
        for record in records:
            local = html.escape(record.local_path or "—")
            rows.append(
                "<tr>"
                f"<td>{html.escape(record.conversation_title or '—')}</td>"
                f"<td>{html.escape(record.sender or '—')}</td>"
                f"<td>{html.escape(record.sent_at or '—')}</td>"
                f"<td>{html.escape(record.kind.value)}</td>"
                f"<td class='status {html.escape(record.status.value)}'>{html.escape(record.status.value)}</td>"
                f"<td><a href='{html.escape(record.source_url, quote=True)}'>{html.escape(record.source_url)}</a></td>"
                f"<td>{local}</td>"
                f"<td>{html.escape(record.error or '')}</td>"
                "</tr>"
            )
        unique = {}
        for record in records:
            if record.perceptual_hash:
                unique.setdefault(
                    record.candidate_id,
                    FingerprintItem(record.candidate_id, record.kind, record.perceptual_hash),
                )
        similar = group_similar_fingerprints(list(unique.values()))
        similar_html = "".join(
            f"<li>{' · '.join(html.escape(candidate_id) for candidate_id in group)}</li>"
            for group in similar
        ) or "<li>Не найдено</li>"
        generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>VK Meme Collector — отчёт</title>
<style>
body{{font:14px system-ui;margin:24px;background:#f4f6f9;color:#18202b}}
table{{width:100%;border-collapse:collapse;background:white}}th,td{{padding:8px;border-bottom:1px solid #dde3ea;text-align:left;vertical-align:top}}
th{{position:sticky;top:0;background:#eaf0f8}}a{{color:#245fc7;word-break:break-all}}.ready{{color:#167447}}.dead,.invalid_media{{color:#b42318}}.duplicate{{color:#8a5d00}}
</style></head><body><h1>VK Meme Collector</h1><p>Сформировано: {html.escape(generated)} · записей: {len(records)}</p>
<h2>Вероятно похожие объекты</h2><ul>{similar_html}</ul>
<table><thead><tr><th>Диалог</th><th>Автор</th><th>Дата</th><th>Тип</th><th>Статус</th><th>Ссылка</th><th>Файл</th><th>Ошибка</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></body></html>"""
