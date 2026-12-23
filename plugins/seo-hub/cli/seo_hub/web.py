from __future__ import annotations

import html
import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from seo_hub.auth import Principal, require_scope
from seo_hub.client import HubAPI

TEMPLATE_DIR = Path(__file__).parent / "templates"
LABELS = {
    "observer": "SEO report", "credentials": "Data access",
    "elmo": "Elmo", "openseo": "OpenSEO",
    "observer.report": "SEO report", "observer.actions": "SEO recommendations",
    "elmo.ai_visibility": "AI visibility (Elmo)",
    "openseo.evidence": "Search data (OpenSEO)",
    "queued": "Queued", "running": "Running", "succeeded": "Finished",
    "partial": "Partial", "failed": "Failed", "cancelled": "Cancelled",
    "skipped": "Skipped", "complete": "Complete", "stale": "Stale",
    "not_comparable": "Not comparable", "missing": "No data",
    "google_search_console": "Google Search Console", "yandex_metrica": "Yandex Metrica",
    "yandex_webmaster": "Yandex Webmaster", "ga4": "Google Analytics",
    "serp": "Search results", "observer.snapshot": "SEO snapshot",
    "observer.doctor": "Settings check", "observer.ai-readiness": "AI-search readiness",
    "comparable": "Comparable", "insufficient_coverage": "Insufficient coverage",
    "provisional": "Provisional conclusions", "confirmed": "Confirmed", "unknown": "Unconfirmed",
}


def render_index(api: HubAPI, principal: Principal) -> str:
    require_scope(principal, "ui")
    payload = api.projects(principal)
    rows = []
    for project in payload["projects"]:
        status = api.project_status(project["id"], principal)
        readiness = _readiness(status["readiness"], status["history"])
        latest = status["latest_run"]
        latest_cell = _run_link(project["id"], latest) if latest else "No runs yet"
        links = " ".join(filter(None, (
            _external_link(project['deep_links'].get('elmo'), 'Elmo'),
            _external_link(project['deep_links'].get('openseo'), 'OpenSEO'),
        ))) or '<span class="muted">No links available</span>'
        rows.append(
            "<tr>"
            f"<td><a href=\"/projects/{_segment(project['id'])}\">{_esc(project['label'])}</a></td>"
            f"<td>{readiness}</td><td>{latest_cell}</td>"
            f"<td>{links}</td>"
            "</tr>"
        )
    return _page("Projects", '<h1>Projects</h1><table><thead><tr>'
                 '<th scope="col">Project</th><th scope="col">Data sources</th>'
                 '<th scope="col">Latest run</th><th scope="col">Services</th>'
                 '</tr></thead><tbody>' + "".join(rows) + "</tbody></table>")


def render_project(api: HubAPI, principal: Principal, project_id: str) -> str:
    require_scope(principal, "ui")
    payload = api.project_status(project_id, principal)
    history = "".join(
        f"<li>{_run_link(project_id, run)}</li>"
        for run in payload["history"]
    )
    readiness = _readiness(payload["readiness"], payload["history"])
    latest = payload.get("latest_run")
    selected = None
    first = None
    for run in payload["history"]:
        candidate = api.report(project_id, principal, run_id=run["run_id"])
        if first is None:
            first = candidate
        if _has_renderable_report(candidate.get("report")):
            selected = candidate
            break
    selected = selected or first
    overview = _report_body(selected) if selected else ""
    if latest and selected and latest["run_id"] != selected["run"]["run_id"]:
        overview = f'<p class="notice">Latest run: {_label(latest["state"])}. No report; the previous summary is shown.</p>' + overview
    body = (f"<h1>{_esc(payload['project']['label'])}</h1>" + overview
            + f'<section><h2>Connections</h2>{readiness}</section>'
            + '<details class="history"><summary>Run history</summary>'
            + (f'<ul class="run-history">{history}</ul>' if history else '<p>No runs yet.</p>') + '</details>')
    return _page(payload["project"]["label"], _project_nav(api) + body)


def render_run(api: HubAPI, principal: Principal, project_id: str, run_id: str) -> str:
    require_scope(principal, "ui")
    payload = api.report(project_id, principal, run_id=run_id)
    label = next(project.label for project in api.registry.projects if project.id == project_id)
    body = (
        _project_nav(api)
        + f"<p><a href=\"/projects/{_segment(project_id)}\">Project history</a></p>"
        + f"<h1>{_esc(label)}</h1>" + _report_body(payload)
    )
    return _page(run_id, body)


def _number(value: Any, *, percent: bool = False) -> str:
    if type(value) not in (int, float) or not math.isfinite(value):
        return "No data"
    return f"{value * 100 if percent else value:,.2f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",") + ("%" if percent else "")


def _evidence_table(entries: list[dict[str, Any]]) -> str:
    rows = []
    ranks = []
    for entry in entries:
        name = _label(entry.get("source", "missing"))
        basket = entry.get("keyword_set_id") or entry.get("reporting_period_id")
        if basket:
            name += f'<small>{_esc(basket)}</small>'
        quality = entry.get("quality", "missing")
        tone = "warning" if quality in {"stale", "missing", "not_comparable"} else "neutral"
        observed = _date(entry["observed_at"]) if isinstance(entry.get("observed_at"), str) else "Date unknown"
        start, end = entry.get("effective_start"), entry.get("effective_end")
        if start or end:
            observed += f'<small>Period: {_esc(start or "?")} — {_esc(end or "?")}</small>'
        coverage = entry.get("coverage")
        if not isinstance(coverage, dict):
            coverage = {}
        ratio = coverage.get("coverage")
        coverage_html = _number(ratio, percent=True)
        if isinstance(ratio, (float, int)) and not isinstance(ratio, bool) and 0 <= ratio <= 1:
            coverage_html += f'<progress max="1" value="{ratio}" aria-label="Coverage"></progress>'
        if coverage.get("observed_slots") is not None and coverage.get("expected_slots") is not None:
            coverage_html += f'<small>{_number(coverage["observed_slots"])} / {_number(coverage["expected_slots"])}</small>'
        count = _number(entry.get("row_count"))
        rows.append(f'<tr><th scope="row">{name}</th><td><span class="status {tone}">{_label(quality)}</span></td>'
                    f'<td>{observed}</td><td>{coverage_html}</td><td>{count}</td></tr>')
        owned = entry.get("owned")
        if not isinstance(owned, list):
            continue
        for index, metrics in enumerate(owned):
            if not isinstance(metrics, dict):
                continue
            ranks.append(f'<tr><th scope="row">{name}' + (f'<small>Property {index + 1}</small>' if len(owned) > 1 else '')
                         + f'</th><td>{_number(metrics.get("best_rank"))}</td><td>{_number(metrics.get("median_rank"))}</td>'
                         + f'<td>{_number(metrics.get("coverage"), percent=True)}</td>'
                         + f'<td>{_label(entry.get("comparability", "unknown"))}<small>{_label(entry.get("conclusion_status", "unknown"))}</small></td></tr>')
    body = '<section><h2>Source data</h2>' + _table(
        ("Source / sample", "Quality", "Measured at", "Coverage", "Rows"), rows) + '</section>'
    if ranks:
        body += '<section><h2>Search rankings</h2>' + _table(
            ("Sample", "Best rank", "Median rank", "Coverage", "Conclusion limits"), ranks) + '</section>'
    return body


def _table(headings: tuple[str, ...], rows: list[str]) -> str:
    return '<div class="table-scroll" tabindex="0" role="region" aria-label="' + _esc(headings[0]) + '"><table class="evidence-table"><thead><tr>' + ''.join(
        f'<th scope="col">{heading}</th>' for heading in headings) + '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div>'


def _evidence_entries(report: Any) -> list[dict[str, Any]]:
    entries = report.get("evidence") if isinstance(report, dict) and report.get("schema") == "seo-hub.observer_evidence.v1" else None
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _summary_text(report: Any) -> str | None:
    if not isinstance(report, dict):
        return None
    summary = report.get("summary")
    if isinstance(summary, str):
        return summary
    # `summary: []` is not a summary: without the emptiness check it renders as an
    # empty string, which counts as "renderable" and stops the search for an older
    # report that actually has text.
    if isinstance(summary, list) and summary and all(isinstance(part, str) for part in summary):
        return "\n\n".join(summary)
    return None


def _has_renderable_report(report: Any) -> bool:
    return bool(_evidence_entries(report)) or _summary_text(report) is not None


def _report_body(payload: dict[str, Any]) -> str:
    run = payload["run"]
    report = payload.get("report")
    body = f'<p class="run-meta">Summary from {_date(run["created_at"])} · {_label(run["state"])}</p>'
    entries = _evidence_entries(report)
    summary = _summary_text(report)
    if entries:
        stale = sum(entry.get("quality") == "stale" for entry in entries)
        missing = sum(entry.get("quality", "missing") == "missing" for entry in entries)
        body += '<dl class="metrics">' + ''.join(
            f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in (
                ("Datasets", len(entries)), ("Stale", stale), ("Without confirmed data", missing))) + '</dl>'
        if stale or missing:
            body += '<p class="notice">Some data is stale or unconfirmed. Current results for it are undefined.</p>'
        body += _evidence_table(entries)
    elif summary is not None:
        body += '<section><h2>Report</h2>' + ''.join(f'<p>{_esc(part)}</p>' for part in summary.split("\n\n") if part.strip()) + '</section>'
    else:
        body += '<p title="No report content available">No report text for this run yet.</p>'
    source_rows = []
    for name, source in run.get("sources", {}).items():
        error = source.get("error")
        error_text = error.get("message", error.get("code", "Source error")) if isinstance(error, dict) else error
        source_rows.append(f'<tr title="{_esc(name)}: {_esc(source["status"])}, quality {_esc(source["quality"])}">'
                           f'<th scope="row">{_label(name)}</th><td>{_source_label(source)}'
                           + (f'<p class="source-error">{_esc(error_text)}</p>' if error_text else '') + '</td></tr>')
    body += '<section><h2>Check status</h2>' + _table(("Check", "Result"), source_rows) + '</section>'
    body += '<details class="technical"><summary>Technical data</summary><pre>' + _esc(
        json.dumps(payload, ensure_ascii=False, indent=2)) + '</pre></details>'
    return body


def _page(title: str, body: str) -> str:
    template = (TEMPLATE_DIR / "base.html").read_text(encoding="utf-8")
    return template.replace("{{ title }}", _esc(title)).replace("{{ body }}", body)


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _segment(value: Any) -> str:
    return quote(str(value), safe="")


def _project_nav(api: HubAPI) -> str:
    links = "".join(
        f"<a href=\"/projects/{_segment(project.id)}\">{_esc(project.label)}</a>"
        for project in api.registry.projects
    )
    return f'<nav aria-label="Projects"><a href="/">All projects</a>{links}</nav>'


def _external_link(url: str, label: str) -> str:
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        safe = (parsed.scheme in {"http", "https"} and bool(hostname)
                and hostname != "invalid" and not hostname.endswith(".invalid"))
    except ValueError:
        safe = False
    if not safe:
        return ""
    return f'<a href="{_esc(url)}">{_esc(label)}</a>'


def _label(value: str) -> str:
    return _esc(LABELS.get(value, value))


def _source_label(source: dict[str, Any]) -> str:
    if source["status"] == "succeeded" and source["quality"] == "missing":
        return "Connected, no measurements"
    return f"{_label(source['status'])}. Data: {_label(source['quality'])}"


def _readiness(values: dict[str, bool], history: list[dict[str, Any]]) -> str:
    source_names = {"observer": "observer.report", "elmo": "elmo.ai_visibility", "openseo": "openseo.evidence"}
    rows = []
    for key, value in values.items():
        name = source_names.get(key)
        source = next((run["sources"][name] for run in history if name in run.get("sources", {})), None)
        label = _source_label(source) if source else ("Ready" if value else "Not configured")
        available = (source["status"] == "succeeded" and source["quality"] != "missing") if source else value
        rows.append(
            f'<li title="{_esc(key)}:{"ready" if value else "missing"}">'
            f'{_label(key)}: <span class="{"available" if available else "muted"}">{label}</span></li>'
        )
    return '<ul class="readiness">' + "".join(rows) + '</ul>'


def _date(value: str) -> str:
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return _esc(value)
    zone = instant.strftime("%z")
    zone_label = "UTC" if zone == "+0000" else (f"UTC{zone[:3]}:{zone[3:]}" if zone else "")
    return f'<time datetime="{_esc(value)}">{instant:%d.%m.%Y %H:%M} {zone_label}</time>'


def _run_link(project_id: str, run: dict[str, Any]) -> str:
    return (
        f'<a href="/projects/{_segment(project_id)}/runs/{_segment(run["run_id"])}">{_esc(run["run_id"])}</a>'
        f'<div class="run-meta" title="{_esc(run["state"])}">{_label(run["state"])} · {_date(run["created_at"])}</div>'
    )
