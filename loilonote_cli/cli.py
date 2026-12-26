import json
import logging
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import click

try:
    import fitz  # PyMuPDF
    _HAS_PYMUPDF = True
except Exception:
    _HAS_PYMUPDF = False

try:
    import pytesseract
    from PIL import Image as _PILImage
    _HAS_TESSERACT = True
except Exception:
    _HAS_TESSERACT = False

from . import api
from .api import (
    ApiError,
    LoiLoClient,
    BASE_URL,
    CACHE_DIR,
    parse_course_id,
    parse_note_id,
    is_shared_notes_url,
    load_courses_cache,
    save_courses_cache,
    load_note_text_cache,
    save_note_text_cache,
)

logger = logging.getLogger("loilonote.cli")
__version__ = "0.4.0"

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

OUT_DIR = CACHE_DIR / "out"


def out_dir():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    return OUT_DIR


def emit(ctx, obj, human=None):
    """Print result. Default JSON (AI-friendly). --human for readable."""
    if ctx.obj.get("human"):
        if human:
            click.echo(human)
        else:
            click.echo(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        click.echo(json.dumps(obj, ensure_ascii=False))


def fail(ctx, msg, code=1, extra=None):
    obj = {"ok": False, "error": msg}
    if extra:
        obj.update(extra)
    emit(ctx, obj)
    sys.exit(code)


def get_client(ctx):
    timeout_s = max(10, int((ctx.obj.get("timeout") or 60000) / 1000))
    return LoiLoClient(timeout=timeout_s)


def api_call(ctx, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ApiError as e:
        fail(ctx, str(e), 2 if e.status == 401 else 1)
    except Exception as e:
        fail(ctx, str(e))


# ---------- browser-only helpers (login and legacy mutation commands) ----------
def _browser_page(ctx, headless=True, block_resources=False):
    from . import browser
    pw, br, ctxb, page = browser.new_page(
        headless=headless,
        slow_mo=ctx.obj.get("slow", 0),
        block_resources=block_resources,
    )
    return browser, pw, br, ctxb, page


def _goto(page, url, timeout=60000, wait_selector=None):
    from playwright.sync_api import TimeoutError as PWTimeout
    page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    if wait_selector:
        try:
            page.locator(wait_selector).first.wait_for(state="visible", timeout=10000)
        except PWTimeout:
            pass
    time.sleep(0.1)


def _close_browser(browser, ctx_obj, pw, br, ctxb, page):
    if not ctx_obj.get("headed"):
        browser.close_all(pw, br, ctxb, page)


@click.group()
@click.option("--headed", is_flag=True, help="Show browser window (login/legacy browser commands only).")
@click.option("--slow", type=int, default=0, help="Slow motion ms.")
@click.option("--human", is_flag=True, help="Human-readable output instead of JSON.")
@click.option("--timeout", type=int, default=60000, help="Request/navigation timeout ms.")
@click.option("--dump", is_flag=True, help="Save page HTML + screenshot for legacy browser commands.")
@click.version_option(__version__, prog_name="loilonote")
@click.pass_context
def cli(ctx, headed, slow, human, timeout, dump):
    """LoiLoNote CLI (AI-first, direct API). Default output is JSON."""
    ctx.ensure_object(dict)
    ctx.obj["headed"] = headed
    ctx.obj["slow"] = slow
    ctx.obj["human"] = human
    ctx.obj["timeout"] = timeout
    ctx.obj["dump"] = dump
    ctx.obj["block_resources"] = False

    def _handle_sigint(sig, frame):
        logger.info("Interrupted by user")
        sys.exit(130)

    signal.signal(signal.SIGINT, _handle_sigint)


# ---------- status ----------
@cli.command()
@click.pass_context
def status(ctx):
    """Check session validity. Returns JSON with usable:true/false."""
    if not api.has_state():
        emit(ctx, {"ok": True, "session": False, "usable": False})
        sys.exit(2)
    client = get_client(ctx)
    try:
        client.load_session()
        client.get_courses()
        res = {
            "ok": True,
            "session": True,
            "usable": True,
            "url": BASE_URL + "/_/",
            "user_id": client.user_info.get("user_id"),
            "school_name": client.user_info.get("school_name"),
            "mode": "api",
        }
        emit(ctx, res)
        sys.exit(0)
    except Exception as e:
        res = {
            "ok": True,
            "session": True,
            "usable": False,
            "url": BASE_URL + "/_/",
            "error": str(e),
            "mode": "api",
        }
        emit(ctx, res)
        sys.exit(2)


# ---------- doctor ----------
@cli.command()
@click.pass_context
def doctor(ctx):
    """Check dependencies and environment."""
    res = {"ok": True}
    try:
        import click as _c
        res["click"] = _c.__version__
    except Exception as e:
        res["click"] = f"MISSING: {e}"
        res["ok"] = False
    try:
        import playwright
        res["playwright"] = getattr(playwright, "__version__", "installed")
    except Exception as e:
        res["playwright"] = f"MISSING: {e}"
        res["ok"] = False
    import platform as _platform
    home = Path(os.path.expanduser("~"))
    if _platform.system() == "Windows":
        chromium_dir = home / "AppData" / "Local" / "ms-playwright"
    elif _platform.system() == "Darwin":
        chromium_dir = home / "Library" / "Caches" / "ms-playwright"
    else:
        chromium_dir = home / ".cache" / "ms-playwright"
    res["chromium_installed"] = chromium_dir.exists()
    if not chromium_dir.exists():
        res["ok"] = False
    res["chromium_path"] = str(chromium_dir)
    res["session_exists"] = api.has_state()
    res["api_mode"] = True
    emit(ctx, res)
    sys.exit(0 if res["ok"] else 1)


# ---------- login ----------
@cli.command()
@click.pass_context
def login(ctx):
    """Interactive login. Only command that requires human input."""
    try:
        browser, pw, br, ctxb, page = _browser_page(ctx, headless=False)
    except Exception as e:
        fail(ctx, f"failed to launch browser: {e}")
    _goto(page, BASE_URL + "/_/", timeout=ctx.obj["timeout"])
    click.echo("Log in manually, then press Enter...")
    input()
    browser.save_state(ctxb.storage_state())
    browser.close_all(pw, br, ctxb, page)
    emit(ctx, {"ok": True, "saved": str(browser.STATE_FILE)})


# ---------- courses ----------
@cli.command()
@click.option("--refresh", is_flag=True, help="Re-discover course URLs.")
@click.option("--limit", type=int, default=0, help="Max courses to return.")
@click.pass_context
def courses(ctx, refresh, limit):
    """List courses with URLs. Cached after first run."""
    if not api.has_state():
        fail(ctx, "no session; run login first", 2)
    cached = load_courses_cache()
    if cached and not refresh:
        if limit:
            cached = cached[:limit]
        emit(ctx, {"ok": True, "count": len(cached), "courses": cached, "cached": True})
        return
    client = get_client(ctx)
    all_courses = api_call(ctx, client.get_courses)
    save_courses_cache(all_courses)
    result = all_courses[:limit] if limit else all_courses
    emit(ctx, {"ok": True, "count": len(result), "courses": result, "cached": False})


# ---------- notes ----------
@cli.command()
@click.argument("url")
@click.pass_context
def notes(ctx, url):
    """List notes in a course (API)."""
    cid = parse_course_id(url)
    if not cid:
        fail(ctx, f"could not parse course id from URL: {url}")
    client = get_client(ctx)
    items = api_call(ctx, client.get_notes, cid, shared=is_shared_notes_url(url))
    result = [
        {"id": n["id"], "title": n["title"], "updated": n["updated"]}
        for n in items
    ]
    emit(ctx, {"ok": True, "url": url, "course_id": cid, "count": len(result), "notes": result})


@cli.command()
@click.argument("url")
@click.pass_context
def note(ctx, url):
    """Get text content of a note by URL."""
    nid = parse_note_id(url)
    if not nid:
        fail(ctx, f"could not parse note id from URL: {url}")
    client = get_client(ctx)
    parsed, text = api_call(ctx, client.note_text, nid)
    emit(ctx, {
        "ok": True,
        "url": url,
        "note_id": nid,
        "text": text[:8000],
        "length": len(text),
        "frame_count": parsed["frame_count"],
    })


# ---------- timeline ----------
@cli.command()
@click.argument("url")
@click.option("--limit", type=int, default=0, help="Max timeline items to return (0 = all).")
@click.pass_context
def timeline(ctx, url, limit):
    """Get timeline/feed content of a course (API)."""
    cid = parse_course_id(url)
    if not cid:
        fail(ctx, f"could not parse course id from URL: {url}")
    client = get_client(ctx)
    items = api_call(ctx, client.get_timeline, cid, limit)
    emit(ctx, {"ok": True, "url": url, "count": len(items), "items": items})


@cli.command("timeline-extract")
@click.argument("urls", nargs=-1)
@click.option("--all-courses", is_flag=True, help="Process all cached courses (run `courses` first).")
@click.option("--limit", type=int, default=0, help="Max timeline entries selected per course before extraction (0 = all).")
@click.option("--max-results", type=int, default=0, help="Max returned items after query/error filtering, across all courses (0 = all).")
@click.option("--max-per-course", type=int, default=0, help="Max returned items per course after query/error filtering (0 = all).")
@click.option("--teachers-only", is_flag=True, help="Only entries shared by teachers.")
@click.option("--since", default=None, help="Only entries on/after this ISO date (e.g. 2026-09-01).")
@click.option("--until", default=None, help="Only entries on/before this ISO date.")
@click.option("--query", "queries", multiple=True, help="Filter extracted text by keyword (case-insensitive). Can be repeated.")
@click.option("--query-mode", type=click.Choice(["any", "all"]), default="any", show_default=True, help="How multiple --query values are matched.")
@click.option("--include-submissions", is_flag=True, help="Include submission-related timeline entries.")
@click.option("--include-errors", is_flag=True, help="Include extraction/download errors in items (default: reported separately).")
@click.option("--no-text", is_flag=True, help="Omit full text from items (keeps metadata and text_count). Note: takes precedence over --fields +text.")
@click.option("--text-max-chars", type=int, default=0, help="Truncate item text to this many chars (0 = no limit).")
@click.option("--include-asset-pdfs/--no-asset-pdfs", default=True, show_default=True, help="Download and extract text from PDF/image-asset frames (e.g. PDF attachments).")
@click.option("--fields", default=None, help="Comma-separated item fields to return (e.g. timestamp,author,document_id,text_count). Supports +field/-field. Common: course_id,course_name,timestamp,author,is_teacher,shared_with_count,document_id,extension,text,text_count,cached")
@click.option("--fetch-count", type=int, default=200, show_default=True, help="Timeline API count per course.")
@click.option("--workers", type=int, default=8, show_default=True, help="Parallel download workers.")
@click.option("--no-cache", is_flag=True, help="Do not read or write document cache.")
@click.option("--refresh", is_flag=True, help="Ignore existing document cache and re-download (writes fresh cache unless --no-cache).")
@click.option("--cache-ttl", type=int, default=0, show_default=True, help="Treat cached docs older than N hours as stale (0 = no TTL).")
@click.option("--cache-max-mb", type=int, default=0, show_default=True, help="Prune oldest cache files when doc_cache exceeds N MB (0 = no limit).")
@click.option("--output", "output_path", default=None, help="Write output to file instead of stdout (JSON or NDJSON).")
@click.option("--format", "output_format", type=click.Choice(["json", "ndjson"]), default="json", show_default=True, help="Output format.")
@click.option("--progress", is_flag=True, help="Print progress to stderr.")
@click.option("--progress-mode", type=click.Choice(["verbose", "compact"]), default="verbose", show_default=True, help="Progress verbosity on stderr.")
@click.pass_context
def timeline_extract(ctx, urls, all_courses, limit, max_results, max_per_course, teachers_only, since, until, queries, query_mode, include_submissions, include_errors, no_text, text_max_chars, include_asset_pdfs, fields, fetch_count, workers, no_cache, refresh, cache_ttl, cache_max_mb, output_path, output_format, progress, progress_mode):
    """Extract, filter, and export shared-note text from course timeline(s) (parallel + cached)."""
    if not api.has_state():
        fail(ctx, "no session; run login first", 2)
    client = get_client(ctx)
    try:
        client.load_session()
    except ApiError as e:
        fail(ctx, str(e), 2)

    import re as _re

    # Resolve target courses
    course_targets = []
    if all_courses:
        cached = load_courses_cache()
        if not cached:
            fail(ctx, "no cached courses; run `courses` first", 2)
        for c in cached:
            cid = c.get("id") if c.get("id") is not None else c.get("course_id")
            if cid is None:
                m = _re.search(r"/_/(\d+)", c.get("url") or "")
                cid = m.group(1) if m else None
            if cid is None:
                continue
            course_targets.append({"course_id": str(cid), "name": c.get("name"), "url": c.get("url")})
    for u in urls:
        m = _re.search(r"/_/(\d+)", u)
        if not m:
            fail(ctx, f"could not extract course id from url: {u}", 2)
        cid = m.group(1)
        name = None
        for c in load_courses_cache() or []:
            if str(c.get("id", c.get("course_id"))) == cid or (c.get("url") and f"/_/{cid}" in c["url"]):
                name = c.get("name")
                break
        course_targets.append({"course_id": cid, "name": name, "url": u})

    # Dedupe courses by id, preserving order
    seen_cids = set()
    deduped = []
    for c in course_targets:
        if c["course_id"] in seen_cids:
            continue
        seen_cids.add(c["course_id"])
        deduped.append(c)
    course_targets = deduped

    if not course_targets:
        fail(ctx, "provide course URL(s) or --all-courses", 2)

    # Date filters
    since_dt = None
    until_dt = None
    if since:
        since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    if until:
        until_dt = datetime.fromisoformat(until.replace("Z", "+00:00"))

    omit = "false" if include_submissions else "true"

    def _fetch_timeline(course_id):
        return client.get_json(
            f"/api/courses/{course_id}/timeline_entries",
            params={"omit_submission_related": omit, "count": int(fetch_count)},
        )

    def _progress(msg):
        if progress:
            print(msg, file=sys.stderr, flush=True)

    # Collect targets across courses
    all_targets = []  # each has course_id/course_name
    per_course = []
    errors = []
    total_entries = 0
    for idx, ct in enumerate(course_targets, 1):
        cid = ct["course_id"]
        cname = ct.get("name") or cid
        if progress_mode == "verbose" or idx == 1 or idx == len(course_targets) or idx % 5 == 0:
            _progress(f"[timeline-extract] fetch course {idx}/{len(course_targets)} {cname} ({cid})")
        try:
            data = _fetch_timeline(cid)
        except Exception as e:
            msg = str(e)
            per_course.append({"course_id": cid, "name": ct.get("name"), "ok": False, "total_entries": 0, "selected": 0, "error_count": 1})
            errors.append({"type": "timeline_fetch", "course_id": cid, "course_name": ct.get("name"), "message": msg})
            continue

        entries = data.get("entries", []) if isinstance(data, dict) else []
        total_entries += len(entries)
        targets = []
        for e in entries:
            if e.get("type") != "share":
                continue
            sh = e.get("share", {}) or {}
            author = sh.get("author", {}) or {}
            if teachers_only and not author.get("is_teacher"):
                continue
            ts = e.get("timestamp")
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except Exception:
                dt = None
            if since_dt and (dt is None or dt < since_dt):
                continue
            if until_dt and (dt is None or dt > until_dt):
                continue
            doc = sh.get("document", {}) or {}
            doc_id = doc.get("id")
            if not doc_id:
                continue
            targets.append({
                "course_id": cid,
                "course_name": ct.get("name"),
                "timestamp": ts,
                "author": author.get("display_name"),
                "is_teacher": author.get("is_teacher"),
                "shared_with_count": len(sh.get("shared_with", []) or []),
                "document_id": doc_id,
                "extension": doc.get("extension"),
            })
        if limit and limit > 0:
            targets = targets[:limit]
        per_course.append({"course_id": cid, "name": ct.get("name"), "ok": True, "total_entries": len(entries), "selected": len(targets), "error_count": 0})
        all_targets.extend(targets)

    # Cache helpers
    doc_cache_dir = CACHE_DIR / "doc_cache"
    if not no_cache:
        doc_cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_path(doc_id):
        return doc_cache_dir / f"{doc_id}.json"

    text_cache = {}  # doc_id -> (text, texts, cached)

    def _cache_fresh(cp):
        if not cp.exists():
            return False
        if cache_ttl and cache_ttl > 0:
            age_hours = (time.time() - cp.stat().st_mtime) / 3600.0
            if age_hours > cache_ttl:
                return False
        return True

    asset_text_cache_dir = doc_cache_dir / "asset_texts"
    if not no_cache:
        try:
            asset_text_cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    def _extract_one(doc_id):
        cp = _cache_path(doc_id)
        if (not no_cache) and (not refresh) and _cache_fresh(cp):
            try:
                cached = json.loads(cp.read_text(encoding="utf-8"))
                if include_asset_pdfs and not cached.get("asset_pdfs_extracted"):
                    pass  # stale cache format; re-download to enrich
                else:
                    t, ts = cached.get("text", ""), cached.get("texts", [])
                    return t, ts, True
            except Exception:
                _progress(f"[timeline-extract] cache corrupt, re-download: {doc_id}")
        raw, _ = client.get_bytes(f"/api/documents/{doc_id}")
        parsed = api.parse_note_zip(raw)
        if include_asset_pdfs:
            try:
                client.enrich_texts_with_asset_pdfs(parsed, asset_cache_dir=asset_text_cache_dir)
            except Exception:
                pass
        texts = parsed.get("texts", [])
        text = "\n---\n".join(texts)
        if not no_cache:
            try:
                cp.write_text(json.dumps({"text": text, "texts": texts, "asset_pdfs_extracted": bool(include_asset_pdfs)}, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        return text, texts, False

    # Dedupe downloads by document_id but keep all target rows
    unique_doc_ids = list(dict.fromkeys(t["document_id"] for t in all_targets))
    _progress(f"[timeline-extract] courses={len(course_targets)} targets={len(all_targets)} unique_docs={len(unique_doc_ids)}")

    from concurrent.futures import ThreadPoolExecutor, as_completed
    done_n = err_n = cache_n = dl_n = 0
    total_n = len(unique_doc_ids)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(_extract_one, did): did for did in unique_doc_ids}
        for fut in as_completed(futs):
            did = futs[fut]
            try:
                text, texts, was_cached = fut.result()
                text_cache[did] = (text, texts, was_cached)
                done_n += 1
                if was_cached:
                    cache_n += 1
                else:
                    dl_n += 1
            except Exception as e:
                text_cache[did] = ("", [], False)
                text_cache[str(did) + "__error"] = str(e)
                done_n += 1
                err_n += 1
            step = 25 if progress_mode == "verbose" else 100
            if progress and (done_n == total_n or done_n % step == 0):
                _progress(f"[timeline-extract] docs {done_n}/{total_n} cached={cache_n} downloaded={dl_n} errors={err_n}")

    if cache_max_mb and cache_max_mb > 0 and (not no_cache) and doc_cache_dir.exists():
        try:
            files = []
            total_bytes = 0
            for p in doc_cache_dir.glob("*.json"):
                try:
                    st = p.stat()
                except Exception:
                    continue
                files.append((st.st_mtime, st.st_size, p))
                total_bytes += st.st_size
            limit_bytes = cache_max_mb * 1024 * 1024
            if total_bytes > limit_bytes:
                files.sort(key=lambda x: x[0])  # oldest first
                pruned = 0
                for _, sz, p in files:
                    if total_bytes <= limit_bytes:
                        break
                    try:
                        p.unlink()
                        total_bytes -= sz
                        pruned += 1
                    except Exception:
                        pass
                _progress(f"[timeline-extract] cache pruned {pruned} files, now ~{total_bytes // 1024}KB")
        except Exception:
            pass

    def _matches_query(text):
        if not queries:
            return True
        hay = (text or "").lower()
        ql = [q.lower() for q in queries if q]
        if not ql:
            return True
        if query_mode == "all":
            return all(q in hay for q in ql)
        return any(q in hay for q in ql)

    results = []
    for t in all_targets:
        did = t["document_id"]
        err_key = str(did) + "__error"
        if err_key in text_cache:
            err_msg = str(text_cache[err_key])
            err_row = dict(t)
            err_row["error"] = err_msg
            err_row["type"] = "download_parse"
            err_row["message"] = err_msg
            errors.append(err_row)
            if include_errors:
                results.append(err_row)
            continue
        text, texts, cached = text_cache.get(did, ("", [], False))
        if not _matches_query(text):
            continue
        row = dict(t)
        if not no_text:
            if text_max_chars and text_max_chars > 0 and len(text) > text_max_chars:
                row["text"] = text[:text_max_chars]
                row["text_truncated"] = True
            else:
                row["text"] = text
        row["text_count"] = len(texts)
        row["cached"] = cached
        results.append(row)

    # Sort by timestamp descending, then course
    results.sort(key=lambda x: (x.get("timestamp") or "", str(x.get("course_id") or "")), reverse=True)
    if max_per_course and max_per_course > 0:
        counts = {}
        capped = []
        for r in results:
            k = str(r.get("course_id") or "")
            counts[k] = counts.get(k, 0) + 1
            if counts[k] <= max_per_course:
                capped.append(r)
        results = capped
    if max_results and max_results > 0:
        results = results[:max_results]

    if fields:
        raw_fields = [f.strip() for f in fields.split(",") if f.strip()]
        default_fields = ["course_id", "course_name", "timestamp", "author", "is_teacher", "shared_with_count", "document_id", "extension", "text", "text_count", "cached"]
        if any(f.startswith("+") or f.startswith("-") for f in raw_fields):
            sel = list(default_fields)
            for f in raw_fields:
                if f.startswith("+"):
                    k = f[1:].strip()
                    if k and k not in sel:
                        sel.append(k)
                elif f.startswith("-"):
                    k = f[1:].strip()
                    if k in sel:
                        sel.remove(k)
                else:
                    if f and f not in sel:
                        sel.append(f)
            req_fields = sel
        else:
            req_fields = raw_fields
        known = set(default_fields) | {"text_truncated", "error", "type", "message"}
        for r in results:
            known.update(r.keys())
        unknown = [f for f in req_fields if f not in known]
        if unknown:
            print(f"[timeline-extract] warning: unknown fields ignored in output if absent: {', '.join(unknown)}", file=sys.stderr, flush=True)
        if no_text and "text" in req_fields:
            print("[timeline-extract] warning: --no-text is set; 'text' field will be omitted", file=sys.stderr, flush=True)
        if req_fields:
            results = [{k: r[k] for k in req_fields if k in r} for r in results]

    # Update per-course error counts from canonical errors
    err_counts = {}
    for e in errors:
        k = str(e.get("course_id") or "")
        err_counts[k] = err_counts.get(k, 0) + 1
    for pc in per_course:
        k = str(pc.get("course_id") or "")
        if k in err_counts:
            pc["error_count"] = err_counts[k]
            pc["ok"] = pc.get("ok", True) and err_counts[k] == 0

    out = {
        "ok": True,
        "course_count": len(course_targets),
        "total_entries": total_entries,
        "processed": len(all_targets),
        "returned": len(results),
        "error_count": len(errors),
        "per_course": per_course,
        "items": results,
    }
    out["errors"] = errors  # canonical machine-readable errors
    # Backward-compatible single-course fields
    if len(course_targets) == 1:
        out["course_id"] = course_targets[0]["course_id"]
        out["course_name"] = course_targets[0].get("name")
    _progress(f"[timeline-extract] done returned={len(results)} errors={len(errors)}")

    if output_format == "ndjson":
        if ctx.obj.get("human"):
            print("[timeline-extract] note: --human is ignored for --format ndjson (machine output)", file=sys.stderr, flush=True)
        summary = {k: v for k, v in out.items() if k != "items"}
        summary["type"] = "summary"
        lines = [json.dumps(r, ensure_ascii=False) for r in results]
        lines.append(json.dumps(summary, ensure_ascii=False))
        text_out = "\n".join(lines)
        if output_path:
            op = Path(output_path)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(text_out + "\n", encoding="utf-8")
            click.echo(json.dumps({"ok": True, "output": str(op), "format": "ndjson", "returned": len(results), "error_count": len(errors)}, ensure_ascii=False))
        else:
            click.echo(text_out)
    else:
        if output_path:
            op = Path(output_path)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            click.echo(json.dumps({"ok": True, "output": str(op), "format": "json", "returned": len(results), "error_count": len(errors)}, ensure_ascii=False))
        else:
            emit(ctx, out)


# ---------- cache-stats / cache-prune ----------
@cli.command("cache-stats")
@click.option("--validate", is_flag=True, help="Validate each cache JSON and report corrupt files.")
@click.pass_context
def cache_stats(ctx, validate):
    """Show document cache statistics."""
    doc_cache_dir = CACHE_DIR / "doc_cache"
    files = list(doc_cache_dir.glob("*.json")) if doc_cache_dir.exists() else []
    total_bytes = 0
    oldest = None
    newest = None
    corrupt_files = []
    for p in files:
        try:
            st = p.stat()
        except Exception:
            continue
        total_bytes += st.st_size
        mt = st.st_mtime
        oldest = mt if oldest is None or mt < oldest else oldest
        newest = mt if newest is None or mt > newest else newest
        if validate:
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(obj, dict) or "text" not in obj:
                    corrupt_files.append({"file": p.name, "reason": "missing_keys"})
            except Exception as e:
                corrupt_files.append({"file": p.name, "reason": str(e)})
    out = {
        "ok": True,
        "cache_dir": str(doc_cache_dir),
        "files": len(files),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "oldest_mtime": datetime.fromtimestamp(oldest, tz=timezone.utc).isoformat() if oldest else None,
        "newest_mtime": datetime.fromtimestamp(newest, tz=timezone.utc).isoformat() if newest else None,
    }
    if validate:
        out["corrupt_count"] = len(corrupt_files)
        out["corrupt_files"] = corrupt_files[:50]
    emit(ctx, out)


@cli.command("cache-prune")
@click.option("--max-mb", type=int, default=0, show_default=True, help="Prune oldest files until cache is <= N MB (0 = no size prune).")
@click.option("--older-than-days", type=int, default=0, show_default=True, help="Prune files older than N days (0 = no age prune).")
@click.option("--dry-run", is_flag=True, help="Show what would be deleted without deleting.")
@click.pass_context
def cache_prune(ctx, max_mb, older_than_days, dry_run):
    """Prune document cache by age or size."""
    doc_cache_dir = CACHE_DIR / "doc_cache"
    files = []
    if doc_cache_dir.exists():
        for p in doc_cache_dir.glob("*.json"):
            try:
                st = p.stat()
            except Exception:
                continue
            files.append({"path": p, "mtime": st.st_mtime, "size": st.st_size})
    files.sort(key=lambda x: x["mtime"])  # oldest first
    total_bytes = sum(f["size"] for f in files)
    now = time.time()
    to_delete = []
    reasons = {}

    if older_than_days and older_than_days > 0:
        cutoff = now - older_than_days * 86400
        for f in files:
            if f["mtime"] < cutoff:
                to_delete.append(f)
                reasons[str(f["path"])] = "age"

    if max_mb and max_mb > 0:
        limit_bytes = max_mb * 1024 * 1024
        # simulate remaining after age deletions
        remaining = [f for f in files if f not in to_delete]
        rem_bytes = sum(f["size"] for f in remaining)
        if rem_bytes > limit_bytes:
            for f in remaining:
                if rem_bytes <= limit_bytes:
                    break
                to_delete.append(f)
                reasons[str(f["path"])] = "size"
                rem_bytes -= f["size"]

    # dedupe
    seen = set()
    uniq = []
    for f in to_delete:
        k = str(f["path"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(f)
    to_delete = uniq

    deleted = 0
    freed = 0
    for f in to_delete:
        if dry_run:
            deleted += 1
            freed += f["size"]
            continue
        try:
            f["path"].unlink()
            deleted += 1
            freed += f["size"]
        except Exception:
            pass

    emit(ctx, {
        "ok": True,
        "cache_dir": str(doc_cache_dir),
        "files_before": len(files),
        "total_bytes_before": total_bytes,
        "deleted": deleted,
        "freed_bytes": freed,
        "freed_mb": round(freed / (1024 * 1024), 2),
        "dry_run": dry_run,
    })


# ---------- note-text / note-inspect / note-download ----------
@cli.command("note-text")
@click.argument("note_id")
@click.pass_context
def note_text(ctx, note_id):
    """Extract all text content from a note by its ID (downloads and parses the note ZIP)."""
    if not api.has_state():
        fail(ctx, "no session; run login first", 2)
    client = get_client(ctx)
    parsed, text = api_call(ctx, client.note_text, int(note_id))
    emit(ctx, {
        "ok": True,
        "note_id": note_id,
        "text": text,
        "length": len(text),
        "text_count": len(parsed["texts"]),
        "frame_count": parsed["frame_count"],
    })


@cli.command("note-inspect")
@click.argument("note_id")
@click.pass_context
def note_inspect(ctx, note_id):
    """Download and parse a note, showing its internal structure (cards, gadgets, frames)."""
    if not api.has_state():
        fail(ctx, "no session; run login first", 2)
    client = get_client(ctx)
    parsed = api_call(ctx, client.note_text, int(note_id))[0]
    emit(ctx, {
        "ok": True,
        "note_id": note_id,
        "version": parsed["version"],
        "header": parsed["header"],
        "frame_count": parsed["frame_count"],
        "frame_types": parsed["frame_types"],
        "text_count": len(parsed["texts"]),
        "texts": parsed["texts"][:20],
        "asset_count": len(parsed["assets"]),
        "assets": parsed["assets"],
        "zip_files": parsed["zip_files"],
    })


@cli.command("note-download")
@click.argument("note_id")
@click.option("--output", "-o", default="", help="Output file path (default: ~/.loilonote/backups/note_{id}_{timestamp}.zip)")
@click.pass_context
def note_download(ctx, note_id, output):
    """Download a note as a ZIP file."""
    if not api.has_state():
        fail(ctx, "no session; run login first", 2)
    client = get_client(ctx)
    data = api_call(ctx, client.fetch_note_zip, int(note_id))
    if output:
        out_path = Path(output)
    else:
        backup_dir = CACHE_DIR / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = backup_dir / f"note_{note_id}_{ts}.zip"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    emit(ctx, {"ok": True, "note_id": note_id, "path": str(out_path), "size": len(data)})


# ---------- notes-search ----------
@cli.command("notes-search")
@click.argument("query")
@click.option("--course-url", default="", help="Limit to course URL.")
@click.pass_context
def notes_search(ctx, query, course_url):
    """Search note titles across cached courses (API)."""
    courses_cached = load_courses_cache()
    if not courses_cached:
        fail(ctx, "no cached courses; run `courses` first", 2)
    if course_url:
        target_cid = parse_course_id(course_url)
        targets = [
            c for c in courses_cached
            if c.get("url") == course_url or (target_cid and parse_course_id(c.get("url", "")) == target_cid)
        ]
    else:
        targets = courses_cached
    client = get_client(ctx)
    results = []
    for c in targets:
        url = c.get("url") or ""
        cid = c.get("id") or parse_course_id(url)
        if not cid:
            continue
        try:
            notes_list = client.get_notes(int(cid))
        except Exception:
            continue
        for n in notes_list:
            if query.lower() in (n.get("title") or "").lower():
                results.append({
                    "course": c.get("name"),
                    "note_id": n.get("id"),
                    "title": n.get("title"),
                    "url": f"{BASE_URL}/_/{cid}/{n.get('id')}",
                    "course_url": url,
                })
    emit(ctx, {"ok": True, "query": query, "count": len(results), "matches": results})


# ---------- notes-search-full ----------
@cli.command("notes-search-full")
@click.argument("query")
@click.option("--refresh", is_flag=True, help="Re-download and re-index all notes.")
@click.pass_context
def notes_search_full(ctx, query, refresh):
    """Full-text search across note contents (API, cached)."""
    if not api.has_state():
        fail(ctx, "no session; run login first", 2)
    courses_cached = load_courses_cache()
    if not courses_cached:
        fail(ctx, "no cached courses; run `courses` first", 2)
    client = get_client(ctx)
    cache = {} if refresh else load_note_text_cache()
    results = []
    for c in courses_cached:
        url = c.get("url") or ""
        cid = c.get("id") or parse_course_id(url)
        if not cid:
            continue
        try:
            notes_list = client.get_notes(int(cid))
        except Exception:
            continue
        for n in notes_list:
            nid = n.get("id")
            if nid is None:
                continue
            key = str(nid)
            title = n.get("title") or ""
            text = cache.get(key)
            if text is None or refresh:
                try:
                    parsed, text = client.note_text(int(nid))
                    text = "\n".join(parsed["texts"])
                except Exception:
                    text = ""
                cache[key] = text
            if query.lower() in (text or "").lower() or query.lower() in title.lower():
                results.append({
                    "course": c.get("name"),
                    "note_id": nid,
                    "title": title,
                    "snippet": (text or "")[:200],
                    "url": f"{BASE_URL}/_/{cid}/{nid}",
                })
    save_note_text_cache(cache)
    emit(ctx, {"ok": True, "query": query, "count": len(results), "matches": results})


# ---------- local PDF commands ----------
@cli.command("pdf-text")
@click.argument("file", type=click.Path(exists=True))
@click.pass_context
def pdf_text(ctx, file):
    """Extract text from a local PDF file (text-based PDFs only)."""
    p = Path(file)
    try:
        full = api.extract_text_from_bytes(p.read_bytes(), ".pdf", "application/pdf")
        emit(ctx, {"ok": True, "file": str(p), "length": len(full), "text": full[:20000]})
    except Exception as e:
        fail(ctx, f"failed to extract text: {e}")


@cli.command("pdf-ocr")
@click.argument("file", type=click.Path(exists=True))
@click.option("--lang", default="jpn", help="Tesseract language (default: jpn).")
@click.pass_context
def pdf_ocr(ctx, file, lang):
    """OCR a (possibly scanned) PDF using Tesseract. Requires tesseract installed."""
    if not _HAS_TESSERACT:
        fail(ctx, "pytesseract/Pillow not installed; run: pip install pytesseract Pillow")
    if not _HAS_PYMUPDF:
        fail(ctx, "PyMuPDF not installed; run: pip install pymupdf")
    p = Path(file)
    try:
        doc = fitz.open(str(p))
        texts = []
        for i, page in enumerate(doc):
            pix = page.get_pixmap(dpi=200)
            img = _PILImage.frombytes("RGB", [pix.width, pix.height], pix.samples)
            try:
                t = pytesseract.image_to_string(img, lang=lang)
            except Exception as e:
                t = f"[OCR error on page {i+1}: {e}]"
            texts.append(f"--- page {i+1} ---\n{t}")
        doc.close()
        full = "\n".join(texts)
        emit(ctx, {"ok": True, "file": str(p), "pages": len(texts), "text": full[:30000]})
    except Exception as e:
        fail(ctx, f"OCR failed: {e}")


# ---------- materials (API) ----------
@cli.command()
@click.argument("url", default="https://loilonote.app/_/material-box")
@click.option("--folder", default="", help="Open sub-folder by name.")
@click.option("--path", default="", help="Navigate by path (e.g. '学内共有/81期国語科/１年次').")
@click.pass_context
def materials(ctx, url, folder, path):
    """List files/folders in materials box (API)."""
    client = get_client(ctx)
    res = api_call(ctx, client.materials_listing, url=url, path=path, folder=folder)
    emit(ctx, res)


@cli.command("materials-tree")
@click.option("--depth", type=int, default=4)
@click.pass_context
def materials_tree(ctx, depth):
    """Recursively list entire materials box as tree (API)."""
    if not api.has_state():
        fail(ctx, "no session", 2)
    client = get_client(ctx)
    tree = api_call(ctx, client.crawl_materials, max_depth=depth)
    emit(ctx, {"ok": True, "root": "material-box", "children": tree})


@cli.command("materials-search")
@click.argument("query")
@click.option("--open", "open_first", is_flag=True, help="Open first matching file and return its text.")
@click.pass_context
def materials_search(ctx, query, open_first):
    """Search materials box by name via API."""
    if not api.has_state():
        fail(ctx, "no session", 2)
    client = get_client(ctx)
    matches = api_call(ctx, client.search_materials, query)
    items = [m.get("name") or "" for m in matches]
    if open_first:
        file_match = next((m for m in matches if m.get("type") == "file"), None)
        if file_match:
            text, _ = api_call(ctx, client.get_material_text, file_match)
            emit(ctx, {
                "ok": True,
                "query": query,
                "opened": file_match.get("name"),
                "url": client.material_url(file_match),
                "text": text,
                "length": len(text),
                "path": file_match.get("path"),
                "document_id": file_match.get("id"),
            })
            return
    emit(ctx, {
        "ok": True,
        "query": query,
        "count": len(matches),
        "items": items,
        "matches": [
            {
                "name": m.get("name"),
                "type": m.get("type"),
                "path": m.get("path"),
                "id": m.get("id"),
                "extension": m.get("extension"),
                "asset_proxy": m.get("asset_proxy"),
            }
            for m in matches
        ],
    })


@cli.command("materials-get")
@click.argument("query")
@click.pass_context
def materials_get(ctx, query):
    """Search materials and open first matching file, returning its text content."""
    if not api.has_state():
        fail(ctx, "no session", 2)
    client = get_client(ctx)
    matches = api_call(ctx, client.search_materials, query)
    file_match = next((m for m in matches if m.get("type") == "file"), None)
    if not file_match:
        fail(ctx, f"no file match for {query}", 1)
    text, _ = api_call(ctx, client.get_material_text, file_match)
    emit(ctx, {
        "ok": True,
        "query": query,
        "opened": file_match.get("name"),
        "url": client.material_url(file_match),
        "text": text,
        "length": len(text),
        "path": file_match.get("path"),
        "document_id": file_match.get("id"),
    })


@cli.command("materials-download")
@click.argument("query")
@click.option("--output", "-o", default="", help="Output file/directory (default: current directory with original name).")
@click.option("--all", "download_all", is_flag=True, help="Download all matching files (default: first file only).")
@click.pass_context
def materials_download(ctx, query, output, download_all):
    """Search materials by name and download original file(s)."""
    if not api.has_state():
        fail(ctx, "no session", 2)
    client = get_client(ctx)
    matches = api_call(ctx, client.search_materials, query)
    files = [m for m in matches if m.get("type") == "file"]
    if not files:
        fail(ctx, f"no file match for {query}", 1)
    selected = files if download_all else files[:1]

    def _safe_name(name):
        name = (name or "download").replace("\\", "/").split("/")[-1].strip()
        return name or "download"

    out_arg = (output or "").strip()
    results = []
    for node in selected:
        name = _safe_name(node.get("name"))
        ext = (node.get("extension") or "").strip()
        if ext:
            if not ext.startswith("."):
                ext = "." + ext
            if not name.lower().endswith(ext.lower()):
                name += ext
        if out_arg:
            op = Path(out_arg).expanduser()
            if download_all or out_arg.endswith(("/", os.sep)) or op.is_dir():
                op.mkdir(parents=True, exist_ok=True)
                dest = op / name
            else:
                dest = op
        else:
            dest = Path.cwd() / name
        data, ctype = api_call(ctx, client.download_material, node)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        results.append({
            "name": node.get("name"),
            "path": str(dest),
            "size": len(data),
            "content_type": ctype,
            "document_id": node.get("id"),
            "materials_path": node.get("path"),
            "url": client.material_url(node),
        })
    emit(ctx, {
        "ok": True,
        "query": query,
        "count": len(results),
        "candidates": len(files),
        "files": results,
    })


# ---------- submissions ----------
@cli.command("submissions")
@click.argument("url")
@click.pass_context
def submissions(ctx, url):
    """List submission boxes on a course's submissionBox tab (API)."""
    cid = parse_course_id(url)
    if not cid:
        fail(ctx, f"could not parse course id from URL: {url}")
    client = get_client(ctx)
    items = api_call(ctx, client.get_submissions, cid)
    emit(ctx, {"ok": True, "url": url, "count": len(items), "submissions": items})


# ---------- materials-upload ----------
@cli.command("materials-upload")
@click.argument("files", nargs=-1, type=click.Path(exists=True))
@click.option("--path", default="", help="Target folder path in material box (e.g. 'マイフォルダ/同期用').")
@click.option("--folder-url", default="", help="Direct folder URL or folder id.")
@click.option("--url", default="https://loilonote.app/_/material-box", help="Material box URL.")
@click.pass_context
def materials_upload(ctx, files, path, folder_url, url):
    """Upload files to material box via API."""
    if not files:
        fail(ctx, "no files specified")
    if not api.has_state():
        fail(ctx, "no session; run login first", 2)
    client = get_client(ctx)
    try:
        if folder_url:
            m = re.search(r"/material-box/([^/?#]+)", folder_url)
            if m and m.group(1).isdigit():
                group_id = int(m.group(1))
            elif str(folder_url).isdigit():
                group_id = int(folder_url)
            else:
                loc = client.resolve_material_location(url=folder_url)
                group_id = loc.get("group_id")
                if not group_id:
                    raise ApiError(f"could not parse folder from: {folder_url}")
            # Validate the folder
            client.get_group(group_id)
            folder_name = None
            loc_url = f"{BASE_URL}/_/material-box/{group_id}"
            display_path = path or None
        else:
            target_path = path
            if not target_path:
                roots = client.get_material_roots()
                target_path = roots[0]["name"] if roots else ""
            loc = None
            last_err = None
            candidate = target_path
            while candidate:
                try:
                    loc = client.resolve_material_location(path=candidate, url=url)
                    break
                except ApiError as e:
                    last_err = e
                    if "/" not in candidate:
                        break
                    candidate = candidate.rsplit("/", 1)[0]
            if loc is None:
                raise last_err or ApiError(f"folder not found: {target_path}")
            if loc.get("root_listing"):
                raise ApiError("target folder not specified")
            group_id = loc["group_id"]
            folder_name = loc.get("folder_name")
            loc_url = loc.get("url")
            display_path = loc.get("path") or path or None
    except ApiError as e:
        fail(ctx, str(e))

    file_paths = [str(Path(f).resolve()) for f in files]
    uploaded_docs = []
    errors = []
    for f in file_paths:
        try:
            res = client.upload_material(Path(f), group_id)
            uploaded_docs.append(res)
        except Exception as e:
            errors.append({"file": f, "error": str(e)})
    ok = len(errors) == 0
    result = {
        "ok": ok,
        "files": file_paths,
        "count": len(file_paths),
        "path": display_path,
        "folder": folder_name,
        "folder_id": group_id,
        "url": loc_url,
        "uploaded": len(uploaded_docs),
        "documents": uploaded_docs,
        "method": "api",
    }
    if errors:
        result["errors"] = errors
        result["error"] = errors[0]["error"]
    emit(ctx, result)
    if not ok:
        sys.exit(1)


# ---------- dump (legacy browser helper) ----------
@cli.command()
@click.argument("url")
@click.pass_context
def dump(ctx, url):
    """Save page HTML + screenshot (browser helper)."""
    try:
        browser, pw, br, ctxb, page = _browser_page(ctx, headless=not ctx.obj["headed"])
        _goto(page, url, timeout=ctx.obj["timeout"])
        d = out_dir()
        ts = int(time.time())
        html_path = d / f"dump_{ts}.html"
        png_path = d / f"dump_{ts}.png"
        html_path.write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(png_path), full_page=True)
        browser.close_all(pw, br, ctxb, page)
        emit(ctx, {"ok": True, "url": page.url, "html": str(html_path), "png": str(png_path)})
    except Exception as e:
        fail(ctx, f"dump failed: {e}")


# ---------- legacy browser mutations ----------
@cli.command("create-note")
@click.argument("title")
@click.argument("url")
@click.pass_context
def create_note(ctx, title, url):
    """Create a new note with TITLE at note list URL (browser helper)."""
    try:
        from . import selectors
        browser, pw, br, ctxb, page = _browser_page(ctx, headless=not ctx.obj["headed"])
        _goto(page, url, timeout=ctx.obj["timeout"])
        btn = None
        for sel in selectors.CREATE_NOTE_BUTTON.split(","):
            btn = page.query_selector(sel.strip())
            if btn:
                break
        clicked = False
        if btn:
            btn.click()
            clicked = True
            time.sleep(0.5)
        ti = None
        for sel in selectors.NOTE_TITLE_INPUT.split(","):
            ti = page.query_selector(sel.strip())
            if ti:
                break
        filled = False
        if ti:
            ti.fill(title)
            filled = True
            time.sleep(0.3)
            for sel in [
                "button[aria-label*='保存']", "button[aria-label*='save']",
                "button[aria-label*='確定']", "button[aria-label*='confirm']",
                "button:has-text('保存')", "button:has-text('作成')",
                "button:has-text('OK')", "button:has-text('完了')",
            ]:
                save_btn = page.query_selector(sel)
                if save_btn:
                    try:
                        save_btn.click()
                        break
                    except Exception:
                        pass
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        browser.close_all(pw, br, ctxb, page)
        emit(ctx, {"ok": True, "title": title, "create_clicked": clicked, "title_filled": filled})
    except Exception as e:
        fail(ctx, str(e))


@cli.command()
@click.argument("file", type=click.Path(exists=True))
@click.argument("url")
@click.pass_context
def submit(ctx, file, url):
    """Upload file to submission box at URL (browser helper)."""
    try:
        browser, pw, br, ctxb, page = _browser_page(ctx, headless=not ctx.obj["headed"])
        _goto(page, url, timeout=ctx.obj["timeout"])
        fi = page.query_selector("input[type='file']")
        uploaded = False
        if fi:
            fi.set_input_files(file)
            uploaded = True
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            time.sleep(0.5)
        browser.close_all(pw, br, ctxb, page)
        emit(ctx, {"ok": True, "file": file, "uploaded": uploaded})
    except Exception as e:
        fail(ctx, str(e))


@cli.command()
@click.argument("file", type=click.Path(exists=True))
@click.argument("url")
@click.option("--to", default="", help="Recipient name.")
@click.pass_context
def send(ctx, file, url, to):
    """Send file to individual at URL (browser helper)."""
    try:
        browser, pw, br, ctxb, page = _browser_page(ctx, headless=not ctx.obj["headed"])
        _goto(page, url, timeout=ctx.obj["timeout"])
        fi = page.query_selector("input[type='file']")
        uploaded = False
        if fi:
            fi.set_input_files(file)
            uploaded = True
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            time.sleep(0.5)
        recipient_filled = False
        if to:
            for sel in ["input[placeholder*='宛先']", "input[placeholder*='recipient']", "select"]:
                el = page.query_selector(sel)
                if el:
                    try:
                        el.fill(to)
                        recipient_filled = True
                        break
                    except Exception:
                        try:
                            el.select_option(label=to)
                            recipient_filled = True
                            break
                        except Exception:
                            pass
        browser.close_all(pw, br, ctxb, page)
        emit(ctx, {
            "ok": True, "file": file, "to": to or None,
            "uploaded": uploaded, "recipient_filled": recipient_filled,
        })
    except Exception as e:
        fail(ctx, str(e))


if __name__ == "__main__":
    cli()
