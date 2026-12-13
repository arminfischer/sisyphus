from contextlib import asynccontextmanager
from concurrent.futures import as_completed, ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import quote

from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func

from agent.config import settings
from agent.digest import (
    RunInProgress,
    budget_status,
    create_digest_run,
    process_digest_run,
    refresh_sources,
    save_item_feedback,
    save_user_preference,
)
from agent.email_delivery import send_digest_email
from agent.feeds import (
    FeedFetchError,
    SourceSpec,
    ensure_initial_sources,
    ensure_private_reddit_source,
    fetch_feed_title,
    normalize_source_url,
)
from agent.memory.db import (
    Digest,
    DigestDecision,
    DigestProfile,
    DigestRun,
    FeedItem,
    FeedSource,
    ItemFeedback,
    get_session,
    init_db,
)


@asynccontextmanager
async def lifespan(_app):
    init_db()
    ensure_initial_sources()
    ensure_private_reddit_source()
    yield


app = FastAPI(title="Sisyphus Daily Digest", docs_url=None, redoc_url=None, lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _format_datetime(value: datetime | None) -> str:
    if value is None:
        return "Never"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%b %d · %H:%M UTC")


def _decode_labels(value: str | None, fallback: str) -> list[str]:
    try:
        labels = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        labels = []
    return [label for label in labels if isinstance(label, str)] or [fallback]


def _dashboard_context(
    request: Request,
    digest_id: int | None,
    notice: str,
    notice_type: str,
) -> dict:
    with get_session() as session:
        sources = (
            session.query(FeedSource)
            .filter(FeedSource.deleted_at.is_(None))
            .order_by(FeedSource.enabled.desc(), FeedSource.name.collate("NOCASE"))
            .all()
        )
        selected_digest = (
            session.get(Digest, digest_id)
            if digest_id is not None
            else session.query(Digest).order_by(Digest.id.desc()).first()
        )
        latest_run = session.query(DigestRun).order_by(DigestRun.id.desc()).first()
        profile = session.get(DigestProfile, 1)

        source_data = [
            {
                "id": source.id,
                "name": source.name,
                "url": (
                    "Private URL stored in .env"
                    if source.kind == "private_json"
                    else source.url
                ),
                "kind": source.kind,
                "private_json": source.kind == "private_json",
                "enabled": source.enabled,
                "last_checked": _format_datetime(source.last_checked),
                "last_error": source.last_error or "",
            }
            for source in sources
        ]
        digest_data = None
        if selected_digest is not None:
            run = session.get(DigestRun, selected_digest.run_id)
            selected_rows = (
                session.query(DigestDecision, FeedItem, FeedSource, ItemFeedback)
                .join(FeedItem, FeedItem.id == DigestDecision.item_id)
                .join(FeedSource, FeedSource.id == FeedItem.source_id)
                .outerjoin(
                    ItemFeedback,
                    (ItemFeedback.digest_id == DigestDecision.digest_id)
                    & (ItemFeedback.item_id == DigestDecision.item_id),
                )
                .filter(
                    DigestDecision.digest_id == selected_digest.id,
                    DigestDecision.selected.is_(True),
                )
                .order_by(DigestDecision.position)
                .all()
            )
            skipped_rows = (
                session.query(DigestDecision, FeedItem, FeedSource)
                .join(FeedItem, FeedItem.id == DigestDecision.item_id)
                .join(FeedSource, FeedSource.id == FeedItem.source_id)
                .filter(
                    DigestDecision.digest_id == selected_digest.id,
                    DigestDecision.selected.is_(False),
                )
                .order_by(FeedItem.published_at.desc(), FeedItem.id.desc())
                .limit(100)
                .all()
            )
            selected_items = []
            for decision, item, source, feedback in selected_rows:
                selected_items.append(
                    {
                        "item_id": item.id,
                        "position": decision.position,
                        "title": item.title,
                        "url": item.url,
                        "source_labels": _decode_labels(
                            decision.source_labels,
                            source.name,
                        ),
                        "source_kind": (
                            "Reddit JSON" if source.kind == "private_json" else source.kind
                        ),
                        "published_at": _format_datetime(
                            item.published_at or item.fetched_at
                        ),
                        "summary": decision.summary,
                        "selection_reason": decision.selection_reason,
                        "importance": decision.importance or 3,
                        "rating": feedback.rating if feedback else 0,
                    }
                )
            skipped_items = [
                {
                    "title": item.title,
                    "source_name": source.name,
                    "reason": decision.skip_reason,
                    "reason_label": {
                        "duplicate": "Covered by another source",
                        "low_novelty": "Less new information than selected stories",
                        "low_relevance": "Lower match for your interests and feedback",
                        "over_read_time": "Would exceed the reading-time target",
                        "stale": "Older than seven days; no longer timely",
                    }.get(decision.skip_reason, "Not selected"),
                }
                for decision, item, source in skipped_rows
            ]
            digest_data = {
                "id": selected_digest.id,
                "title": selected_digest.title,
                "intro": selected_digest.intro,
                "created_at": _format_datetime(selected_digest.created_at),
                "reading_minutes": selected_digest.reading_minutes,
                "word_count": selected_digest.word_count,
                "email_status": selected_digest.email_status,
                "email_error": selected_digest.email_error or "",
                "email_sent_at": _format_datetime(selected_digest.email_sent_at),
                "items": selected_items,
                "skipped": skipped_items,
                "run": {
                    "candidate_count": run.candidate_count if run else 0,
                    "deferred_count": run.deferred_count if run else 0,
                    "expired_count": run.expired_count if run else 0,
                    "source_errors": json.loads(run.source_errors or "[]") if run else [],
                    "input_tokens": run.input_tokens if run else 0,
                    "output_tokens": run.output_tokens if run else 0,
                    "cost_usd": run.cost_usd if run else 0,
                    "reserved_cost_usd": run.reserved_cost_usd if run else 0,
                },
            }

        archive_rows = (
            session.query(Digest)
            .order_by(Digest.id.desc())
            .limit(10)
            .all()
        )
        counts = dict(
            session.query(DigestDecision.digest_id, func.count(DigestDecision.id))
            .filter(DigestDecision.selected.is_(True))
            .group_by(DigestDecision.digest_id)
            .all()
        )
        archive = [
            {
                "id": digest.id,
                "title": digest.title,
                "created_at": _format_datetime(digest.created_at),
                "reading_minutes": digest.reading_minutes,
                "item_count": counts.get(digest.id, 0),
            }
            for digest in archive_rows
        ]
        run_data = None
        if latest_run is not None:
            run_data = {
                "id": latest_run.id,
                "status": latest_run.status,
                "stage": latest_run.stage,
                "error": latest_run.error,
                "candidate_count": latest_run.candidate_count,
                "deferred_count": latest_run.deferred_count,
                "expired_count": latest_run.expired_count,
                "selected_count": latest_run.selected_count,
                "created_at": _format_datetime(latest_run.created_at),
            }
        preference = profile.preference_text if profile else ""

    return {
        "request": request,
        "digest": digest_data,
        "sources": source_data,
        "archive": archive,
        "run": run_data,
        "preference": preference,
        "active_source_count": sum(source["enabled"] for source in source_data),
        "private_reddit_configured": bool(settings.reddit_private_json_url.strip()),
        "budget": budget_status(),
        "digest_hour": settings.digest_hour,
        "notice": notice,
        "notice_type": notice_type,
    }


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    digest_id: int | None = None,
    notice: str = "",
    notice_type: str = "",
):
    if digest_id is not None:
        with get_session() as session:
            if session.get(Digest, digest_id) is None:
                raise HTTPException(status_code=404, detail="Digest not found.")
    context = _dashboard_context(request, digest_id, notice, notice_type)
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context=context,
    )


@app.get("/digests/{digest_id}", response_class=HTMLResponse)
def digest_detail(request: Request, digest_id: int):
    return dashboard(request, digest_id=digest_id)


@app.post("/digests/{digest_id}/email")
def resend_digest_email(digest_id: int, background_tasks: BackgroundTasks):
    with get_session() as session:
        if session.get(Digest, digest_id) is None:
            raise HTTPException(status_code=404, detail="Digest not found.")
    background_tasks.add_task(send_digest_email, digest_id, force=True)
    return RedirectResponse(
        url=f"/?digest_id={digest_id}#digest",
        status_code=303,
    )


@app.post("/digest/run")
def run_digest(background_tasks: BackgroundTasks):
    try:
        run_id = create_digest_run("manual")
    except RunInProgress as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    background_tasks.add_task(process_digest_run, run_id)
    return RedirectResponse(url=f"/?notice=Digest+run+%23{run_id}+queued", status_code=303)


@app.post("/sources/import")
def import_sources(urls: str = Form(...)):
    if len(urls) > 15_000:
        raise HTTPException(status_code=413, detail="Import list is too long.")
    lines = [
        line.strip()
        for line in urls.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if len(lines) > 30:
        raise HTTPException(
            status_code=422,
            detail="Import up to 30 sources at a time.",
        )

    imported = 0
    restored = 0
    duplicates = 0
    errors: list[str] = []
    title_specs: dict[str, tuple[SourceSpec, int | None]] = {}
    with get_session() as session:
        for line in lines:
            try:
                spec = normalize_source_url(line)
            except ValueError as exc:
                errors.append(f"{line[:70]}: {exc}")
                continue
            existing = (
                session.query(FeedSource)
                .filter(FeedSource.url == spec.url)
                .first()
            )
            if existing is not None:
                if (
                    spec.kind == "rss"
                    and existing.name.strip().casefold() == spec.name.casefold()
                ):
                    title_specs.setdefault(spec.url, (spec, existing.id))
                if existing.deleted_at is not None:
                    existing.deleted_at = None
                    existing.enabled = True
                    existing.last_error = ""
                    restored += 1
                elif not existing.enabled:
                    existing.enabled = True
                    restored += 1
                else:
                    duplicates += 1
                continue
            title_specs.setdefault(spec.url, (spec, None))
        session.commit()

    title_names: dict[str, str] = {}
    rss_specs = {
        url: spec_data
        for url, spec_data in title_specs.items()
        if spec_data[0].kind == "rss"
    }
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {
            executor.submit(fetch_feed_title, spec.url): (url, spec)
            for url, (spec, _source_id) in rss_specs.items()
        }
        for future in as_completed(futures):
            url, spec = futures[future]
            try:
                title_names[url] = future.result()
            except (FeedFetchError, ValueError) as exc:
                errors.append(f"{spec.name}: feed title unavailable ({exc})")

    with get_session() as session:
        for url, (spec, source_id) in title_specs.items():
            resolved_name = title_names.get(url, spec.name)
            if source_id is not None:
                source = session.get(FeedSource, source_id)
                if (
                    source is not None
                    and source.deleted_at is None
                    and source.name.strip().casefold() == spec.name.casefold()
                ):
                    source.name = resolved_name
                continue

            existing = (
                session.query(FeedSource)
                .filter(FeedSource.url == spec.url)
                .first()
            )
            if existing is not None:
                if existing.deleted_at is not None:
                    existing.deleted_at = None
                    existing.enabled = True
                    existing.last_error = ""
                    restored += 1
                elif not existing.enabled:
                    existing.enabled = True
                    restored += 1
                else:
                    duplicates += 1
                if (
                    existing.kind == "rss"
                    and existing.name.strip().casefold() == spec.name.casefold()
                ):
                    existing.name = resolved_name
                continue

            session.add(
                FeedSource(
                    name=resolved_name,
                    url=spec.url,
                    kind=spec.kind,
                )
            )
            imported += 1
        session.commit()

    summary = f"Imported {imported}; re-enabled {restored}; already active {duplicates}."
    kind = "success"
    if errors:
        kind = "error"
        summary += " Import notes: " + " | ".join(errors[:4])
    return RedirectResponse(
        url=f"/?notice={quote(summary)}&notice_type={kind}#sources",
        status_code=303,
    )


@app.post("/sources/private-reddit/import")
def import_private_reddit(background_tasks: BackgroundTasks):
    if not settings.reddit_private_json_url.strip():
        return RedirectResponse(
            url="/?notice=Set+REDDIT_PRIVATE_JSON_URL+in+.env+to+enable+this+import.&notice_type=error#sources",
            status_code=303,
        )
    ensure_private_reddit_source(restore_deleted=True)
    background_tasks.add_task(refresh_sources, "private_json")
    return RedirectResponse(
        url="/?notice=Private+Reddit+JSON+import+started#sources",
        status_code=303,
    )


@app.post("/sources/{source_id}/edit")
def edit_source(
    source_id: int,
    name: str = Form(""),
    url: str = Form(...),
):
    try:
        spec = normalize_source_url(url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with get_session() as session:
        source = session.get(FeedSource, source_id)
        if source is None or source.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Source not found.")
        if source.kind == "private_json":
            raise HTTPException(
                status_code=409,
                detail="This source URL is managed through REDDIT_PRIVATE_JSON_URL.",
            )
        collision = (
            session.query(FeedSource.id)
            .filter(FeedSource.url == spec.url, FeedSource.id != source_id)
            .first()
        )
        if collision:
            raise HTTPException(status_code=409, detail="That source already exists.")
        source.name = name.strip()[:256] or spec.name
        source.url = spec.url
        source.kind = spec.kind
        source.last_error = ""
        session.commit()
    return RedirectResponse(url="/?notice=Source+updated#sources", status_code=303)


@app.post("/sources/{source_id}/toggle")
def toggle_source(source_id: int):
    with get_session() as session:
        source = session.get(FeedSource, source_id)
        if source is None or source.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Source not found.")
        source.enabled = not source.enabled
        session.commit()
    return RedirectResponse(url="/#sources", status_code=303)


@app.post("/sources/{source_id}/delete")
def delete_source(source_id: int):
    with get_session() as session:
        source = session.get(FeedSource, source_id)
        if source is None or source.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Source not found.")
        source.enabled = False
        source.deleted_at = datetime.now(timezone.utc).replace(tzinfo=None)
        session.commit()
    return RedirectResponse(
        url="/?notice=Source+deleted.+Previous+digest+history+is+kept#sources",
        status_code=303,
    )


@app.post("/feedback")
def submit_feedback(
    digest_id: int = Form(...),
    item_id: int = Form(...),
    rating: int = Form(...),
):
    try:
        save_item_feedback(digest_id, item_id, rating)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RedirectResponse(
        url=f"/?digest_id={digest_id}#item-{item_id}",
        status_code=303,
    )


@app.post("/preferences")
def update_preferences(preference: str = Form("")):
    try:
        save_user_preference(preference)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RedirectResponse(
        url="/?notice=Preference+saved+for+the+next+digest#feedback",
        status_code=303,
    )


@app.get("/runs/status")
def run_status():
    with get_session() as session:
        latest = session.query(DigestRun).order_by(DigestRun.id.desc()).first()
        if latest is None:
            return {"active": None, "latest": None}
        data = {
            "id": latest.id,
            "status": latest.status,
            "stage": latest.stage,
            "error": latest.error,
            "candidate_count": latest.candidate_count,
            "deferred_count": latest.deferred_count,
            "expired_count": latest.expired_count,
            "selected_count": latest.selected_count,
            "created_at": _format_datetime(latest.created_at),
        }
    active = data if data["status"] in {"queued", "running"} else None
    return {"active": active, "latest": data}


@app.get("/health")
def health():
    with get_session() as session:
        active_sources = (
            session.query(FeedSource)
            .filter(
                FeedSource.enabled.is_(True),
                FeedSource.deleted_at.is_(None),
            )
            .count()
        )
        latest = session.query(DigestRun).order_by(DigestRun.id.desc()).first()
    return {
        "status": "ok",
        "active_sources": active_sources,
        "latest_run": latest.status if latest else None,
        "daily_budget": budget_status(),
    }
