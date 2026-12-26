"""Direct HTTP API client for LoiLoNote.

All read operations and material uploads use the web API with the auth token
embedded in the authenticated page's initial state. The browser is only needed
for interactive login.
"""
import base64
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

try:
    import fitz  # PyMuPDF
    _HAS_PYMUPDF = True
except Exception:
    _HAS_PYMUPDF = False

try:
    import pypdf
    _HAS_PYPDF = True
except Exception:
    _HAS_PYPDF = False

try:
    import pytesseract
    from PIL import Image as _PILImage
    _HAS_TESSERACT = True
except Exception:
    _HAS_TESSERACT = False

HOME = Path(os.path.expanduser("~"))
CACHE_DIR = HOME / ".loilonote"
STATE_FILE = CACHE_DIR / "state.json"
COURSES_CACHE = CACHE_DIR / "courses.json"
NOTE_TEXT_CACHE = CACHE_DIR / "note_text_cache.json"
AUTH_TOKEN_FILE = CACHE_DIR / "auth_token.json"
BASE_URL = "https://loilonote.app"
API_URL = "https://n.loilo.tv"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
JST = timezone(timedelta(hours=9))
WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]


class ApiError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


def has_state() -> bool:
    return STATE_FILE.exists()


def load_cookies_header() -> str:
    if not STATE_FILE.exists():
        raise ApiError("no session; run `loilonote login` first")
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        raise ApiError(f"failed to read state.json: {e}")
    cookies = state.get("cookies") or []
    return "; ".join(f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name"))


def _decode_initial_state(html: str) -> Dict[str, Any]:
    m = re.search(r'<script id="initial-state" data-json="([^"]+)"', html)
    if not m:
        raise ApiError("auth token not found (login expired?)")
    raw = base64.b64decode(m.group(1)).decode("utf-8")
    # The attribute is base64(percent-encoded JSON).
    for _ in range(4):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        raw = urllib.parse.unquote(raw)
    raise ApiError("failed to decode initial state")


class LoiLoClient:
    def __init__(self, state_file: Optional[Path] = None, timeout: int = 60):
        self.state_file = Path(state_file) if state_file else STATE_FILE
        self.timeout = timeout
        self.cookie_header = ""
        self.auth_token: Optional[str] = None
        self.user_info: Dict[str, Any] = {}
        self.device_id: Optional[str] = None
        self._loaded = False
        self._roots: Optional[List[Dict[str, Any]]] = None

    # ---------- bootstrap / request ----------
    def load_session(self, force: bool = False) -> None:
        if self._loaded and not force:
            return
        if not self.state_file.exists():
            raise ApiError("no session; run `loilonote login` first")
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as e:
            raise ApiError(f"failed to read state.json: {e}")
        cookies = state.get("cookies") or []
        self.cookie_header = "; ".join(
            f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name")
        )
        req = urllib.request.Request(
            BASE_URL + "/_/",
            headers={"User-Agent": USER_AGENT, "Cookie": self.cookie_header},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                html = resp.read().decode("utf-8", "replace")
                final_url = resp.geturl()
        except urllib.error.HTTPError as e:
            raise ApiError(f"failed to load page: HTTP {e.code}", e.code)
        except Exception as e:
            raise ApiError(f"failed to load page: {e}")
        if "/login" in final_url:
            raise ApiError("session expired; run `loilonote login` first", 401)
        data = _decode_initial_state(html)
        token = data.get("authToken")
        if not token:
            raise ApiError("auth token not found (login expired?)", 401)
        self.auth_token = token
        self.user_info = data.get("userInfo") or {}
        self.device_id = data.get("deviceId")
        self._loaded = True
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            AUTH_TOKEN_FILE.write_text(
                json.dumps({"auth_token": token}, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    def _url(self, path: str, params: Optional[Dict[str, Any]] = None) -> str:
        if path.startswith("http"):
            url = path
        else:
            url = API_URL + (path if path.startswith("/") else "/" + path)
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if params:
            for k, v in params.items():
                if v is not None:
                    query[k] = [str(v)]
        if self.auth_token and "auth_token" not in query:
            query["auth_token"] = [self.auth_token]
        flat = []
        for k, vals in query.items():
            for v in vals:
                flat.append((k, v))
        return urllib.parse.urlunparse(
            parsed._replace(query=urllib.parse.urlencode(flat))
        )

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = None,
        form_body: Optional[Dict[str, Any]] = None,
        raw_body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        raw: bool = False,
        retries: int = 2,
        retry_auth: bool = True,
    ) -> Any:
        self.load_session()
        headers = {"User-Agent": USER_AGENT, "Cookie": self.cookie_header}
        data: Optional[bytes] = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = content_type or "application/json;charset=UTF-8"
        elif form_body is not None:
            data = urllib.parse.urlencode(form_body).encode("utf-8")
            headers["Content-Type"] = content_type or "application/x-www-form-urlencoded"
        elif raw_body is not None:
            data = raw_body
            if content_type:
                headers["Content-Type"] = content_type
        url = self._url(path, params)
        last_err: Optional[Exception] = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read()
                    if raw:
                        return body, dict(resp.headers), resp.status
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if not body:
                        return {}
                    if "json" in ctype or body[:1] in (b"{", b"["):
                        try:
                            return json.loads(body.decode("utf-8"))
                        except Exception:
                            pass
                    return body
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                if e.code == 401 and retry_auth:
                    self.load_session(force=True)
                    return self.request(
                        method, path, params=params, json_body=json_body,
                        form_body=form_body, raw_body=raw_body,
                        content_type=content_type, raw=raw, retries=retries,
                        retry_auth=False,
                    )
                last_err = ApiError(f"HTTP {e.code} on {path}: {detail}", e.code, detail)
                if attempt < retries and e.code >= 500:
                    time.sleep(1)
                    continue
                raise last_err
            except Exception as e:
                last_err = ApiError(f"request failed on {path}: {e}")
                if attempt < retries:
                    time.sleep(1)
                    continue
                raise last_err
        raise last_err or ApiError("request failed")

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self.request("GET", path, params=params)

    def get_bytes(self, path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[bytes, Dict[str, str]]:
        body, headers, _ = self.request("GET", path, params=params, raw=True)
        return body, headers

    # ---------- session / user ----------
    @property
    def user_id(self) -> Optional[int]:
        return self.user_info.get("user_id")

    @property
    def school_document_group_id(self) -> Optional[int]:
        return self.user_info.get("school_document_group_id")

    # ---------- courses ----------
    def get_courses(self) -> List[Dict[str, Any]]:
        groups = self.get_json("/api/courses/v3")
        if isinstance(groups, dict):
            groups = groups.get("courses") or groups.get("groups") or []
        out: List[Dict[str, Any]] = []
        seen = set()
        for g in groups or []:
            if not isinstance(g, dict):
                continue
            gname = g.get("user_group_name") or ""
            for c in g.get("courses") or []:
                if not isinstance(c, dict):
                    continue
                cid = c.get("course_id") or c.get("id")
                if cid is None or cid in seen:
                    continue
                seen.add(cid)
                name = c.get("name") or c.get("course_name") or str(cid)
                out.append({
                    "name": name,
                    "url": f"{BASE_URL}/_/{cid}?tab=standardNoteList",
                    "id": cid,
                    "group": gname,
                    "subject_id": c.get("subject_id"),
                    "course_root_document_group_id": c.get("course_root_document_group_id"),
                    "subject_root_document_group_id": c.get("subject_root_document_group_id"),
                })
        return out

    # ---------- notes ----------
    def get_notes(self, course_id: int, shared: bool = False) -> List[Dict[str, Any]]:
        path = "/api/notes/shared/v3" if shared else "/api/notes/v3"
        data = self.get_json(
            path,
            params={"course_id": course_id, "order_by": "update_time_desc"},
        )
        entities = data.get("entities", []) if isinstance(data, dict) else data
        out = []
        for ent in entities or []:
            if not isinstance(ent, dict):
                continue
            note = ent.get("notes") if ent.get("entity_type") == "notes" else ent
            if not isinstance(note, dict) or note.get("is_deleted"):
                continue
            out.append({
                "id": note.get("id"),
                "title": note.get("name") or "",
                "updated": note.get("updated_at") or note.get("created_at") or "",
                "updated_at": note.get("updated_at"),
                "created_at": note.get("created_at"),
                "is_shared": bool(note.get("is_shared")),
            })
        return out

    def fetch_note_zip(self, note_id: int) -> bytes:
        body, _ = self.get_bytes(f"/api/notes/{note_id}")
        return body

    def note_text(
        self,
        note_id: int,
        include_asset_pdfs: bool = True,
        asset_cache_dir: Optional[Path] = None,
    ) -> Tuple[Dict[str, Any], str]:
        data = self.fetch_note_zip(note_id)
        parsed = parse_note_zip(data)
        if include_asset_pdfs:
            try:
                self.enrich_texts_with_asset_pdfs(parsed, asset_cache_dir=asset_cache_dir)
            except Exception:
                parsed["asset_pdfs_extracted"] = False
        else:
            parsed["asset_pdfs_extracted"] = False
        text = "\n---\n".join(parsed["texts"])
        return parsed, text

    def enrich_texts_with_asset_pdfs(
        self,
        parsed: Dict[str, Any],
        asset_cache_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Download PDF/image assets referenced by frames and append extracted text."""
        assets = parsed.get("assets") or []
        texts = parsed.get("texts") if isinstance(parsed.get("texts"), list) else []
        seen = set(t.strip() for t in texts if isinstance(t, str))
        candidates = []
        for a in assets:
            rid = a.get("remote_id")
            if not rid:
                continue
            ext = (a.get("extension") or "").lower()
            ftype = (a.get("frame_type") or "").lower()
            if ext:
                if ext != ".pdf":
                    continue
            elif "pdf" not in ftype:
                continue
            candidates.append((a, rid))

        def _extract_asset(item):
            a, rid = item
            cache_path = Path(asset_cache_dir) / f"asset_{rid}.txt" if asset_cache_dir else None
            if cache_path and cache_path.exists():
                try:
                    t = cache_path.read_text(encoding="utf-8")
                    if t.strip():
                        return t
                except Exception:
                    pass
            try:
                data, headers = self.get_bytes(f"/api/assets/{rid}")
                if not data.lstrip().startswith(b"%PDF"):
                    return ""
                ctype = ""
                for k, v in headers.items():
                    if k.lower() == "content-type":
                        ctype = v
                        break
                t = extract_text_from_bytes(data, ".pdf", ctype or "application/pdf")
            except Exception:
                return ""
            if cache_path:
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(t or "", encoding="utf-8")
                except Exception:
                    pass
            return t

        extra: List[str] = []
        if candidates:
            workers = min(8, len(candidates))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                results = list(ex.map(_extract_asset, candidates))
            for t in results:
                if t and t.strip() and t.strip() not in seen:
                    seen.add(t.strip())
                    extra.append(t)
        if extra:
            parsed["texts"] = texts + extra
            parsed["asset_pdf_texts"] = extra
        parsed["asset_pdfs_extracted"] = True
        return parsed

    # ---------- timeline ----------
    def get_timeline(self, course_id: int, limit: int = 0) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        seen = set()
        before = None
        pages = 0
        while pages < 50:
            params: Dict[str, Any] = {"count": 100}
            if before is not None:
                params["before"] = before
            try:
                data = self.get_json(f"/api/courses/{course_id}/timeline_entries", params=params)
            except ApiError:
                if entries:
                    break
                raise
            page_entries = data.get("entries", []) if isinstance(data, dict) else data
            if not page_entries:
                break
            added = 0
            for e in page_entries:
                eid = e.get("id")
                if eid in seen:
                    continue
                seen.add(eid)
                entries.append(e)
                added += 1
            pages += 1
            if limit and len(entries) >= limit:
                break
            if added == 0 or len(page_entries) < 100:
                break
            before = page_entries[-1].get("id")
            if before is None:
                break
        entries.sort(key=lambda e: e.get("timestamp") or "", reverse=True)
        if limit and limit > 0:
            entries = entries[:limit]
        return [self._format_timeline_entry(e) for e in entries]

    @staticmethod
    def _format_date(iso: str, include_time: bool = True) -> str:
        if not iso:
            return ""
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(JST)
            if include_time:
                return dt.strftime("%Y-%m-%d %H:%M")
            return f"{dt.year}年{dt.month}月{dt.day}日({WEEKDAYS[dt.weekday()]})"
        except Exception:
            return iso

    def _format_timeline_entry(self, e: Dict[str, Any]) -> Dict[str, Any]:
        typ = e.get("type") or ""
        ts = self._format_date(e.get("timestamp") or "")
        author = ""
        recipients = ""
        summary = ""
        if typ == "share":
            s = e.get("share") or {}
            author = (s.get("author") or {}).get("display_name") or ""
            sw = s.get("shared_with")
            if isinstance(sw, list):
                recipients = f"{len(sw)}人"
            doc = s.get("document") or {}
            summary = f"共有: {doc.get('extension', '')} ({doc.get('page_count', 0)}ページ)"
        elif typ == "assignment":
            a = e.get("assignment") or {}
            author = (a.get("author") or {}).get("display_name") or ""
            summary = a.get("message") or ""
            recipients = f"提出番号 {a.get('submission_number', '')}"
        elif typ == "submission":
            s = e.get("submission") or {}
            author = (s.get("author") or {}).get("display_name") or ""
            summary = s.get("submission_message") or ""
            recipients = f"提出番号 {s.get('submission_number', '')}"
        else:
            summary = json.dumps(e, ensure_ascii=False)[:200]
        return {
            "author": author,
            "date": ts,
            "recipients": recipients,
            "summary": summary,
            "type": typ,
            "timestamp": e.get("timestamp"),
        }

    # ---------- submissions ----------
    def get_submissions(self, course_id: int) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        next_key = None
        pages = 0
        while pages < 50:
            params: Dict[str, Any] = {"limit": 100}
            if next_key:
                params["next_page_key"] = next_key
            data = self.get_json(f"/api/courses/{course_id}/submissions/v2", params=params)
            if not isinstance(data, dict):
                break
            for s in data.get("submissions") or []:
                num = s.get("submission_number")
                if num in seen:
                    continue
                seen.add(num)
                expiry = s.get("expiry") or s.get("submit_date") or s.get("open_at")
                out.append({
                    "deadline": self._format_date(expiry, include_time=False),
                    "deadline_iso": expiry,
                    "title": s.get("message") or s.get("name") or "",
                    "submission_number": num,
                    "submitted": bool(s.get("submitted")),
                })
            next_key = data.get("next_page_key")
            pages += 1
            if not next_key:
                break
        return out

    # ---------- materials ----------
    def get_group(self, group_id: Any) -> Dict[str, Any]:
        return self.get_json(f"/api/document_groups/{group_id}/contents")

    def get_material_roots(self, refresh: bool = False) -> List[Dict[str, Any]]:
        if self._roots is not None and not refresh:
            return self._roots
        roots: List[Dict[str, Any]] = []
        try:
            priv = self.get_group("private")
            roots.append({
                "key": "private",
                "name": "マイフォルダ",
                "id": priv.get("id") or 276963716,
                "aliases": ["マイフォルダ", "private", "マイフォルダ"],
            })
        except Exception:
            pass
        school_id = self.school_document_group_id
        if school_id:
            roots.append({
                "key": "school",
                "name": "学内共有",
                "id": school_id,
                "aliases": ["学内共有", "school", "学内共有"],
            })
        self._roots = roots
        return roots

    def _root_alias(self, name: str) -> Optional[Dict[str, Any]]:
        n = (name or "").strip()
        for root in self.get_material_roots():
            if n == root["name"] or n in root.get("aliases", []):
                return root
        return None

    @staticmethod
    def parse_material_group_id(url: str) -> Optional[int]:
        if not url:
            return None
        m = re.search(r"/material-box/([^/?#]+)", url)
        if not m:
            return None
        val = m.group(1)
        if val == "private":
            return None
        if val.isdigit():
            return int(val)
        return None

    def resolve_material_location(
        self, path: str = "", folder: str = "", url: str = ""
    ) -> Dict[str, Any]:
        """Resolve material box location.

        Returns dict with either ``root_listing=True`` (top-level roots) or
        ``group_id``, ``folder_name`` and ``path_parts``.
        """
        roots = self.get_material_roots()
        current_group_id: Optional[int] = self.parse_material_group_id(url)
        current_name: Optional[str] = None
        path_parts: List[str] = []
        parts = [p.strip() for p in (path or "").split("/") if p.strip()]
        if parts:
            root = self._root_alias(parts[0])
            if root:
                current_group_id = root["id"]
                current_name = root["name"]
                path_parts.append(root["name"])
                parts = parts[1:]
            elif current_group_id is None:
                # Unknown first segment: try each root later? Error for clarity.
                raise ApiError(f"folder not found: {parts[0]}")
        if folder:
            parts.append(folder.strip())
        parsed_url_group = self.parse_material_group_id(url)
        if parsed_url_group is not None and current_group_id is None:
            current_group_id = parsed_url_group

        if current_group_id is None and not parts:
            return {
                "root_listing": True,
                "roots": roots,
                "path": "",
                "url": f"{BASE_URL}/_/material-box",
            }
        if current_group_id is None:
            raise ApiError(f"folder not found: {path or folder}")

        location_url = f"{BASE_URL}/_/material-box/{current_group_id}"
        if not current_name:
            try:
                info = self.get_group(current_group_id)
                current_name = info.get("name") or None
            except Exception:
                pass
        if current_name:
            path_parts = [current_name] + path_parts[1:] if path_parts and path_parts[0] == current_name else path_parts

        for part in parts:
            data = self.get_group(current_group_id)
            subfolders = data.get("subfolders") or []
            match = None
            for sf in subfolders:
                if sf.get("name") == part:
                    match = sf
                    break
            if match is None:
                for sf in subfolders:
                    if part in (sf.get("name") or ""):
                        match = sf
                        break
            if match is None:
                raise ApiError(f"folder not found: {part}")
            current_group_id = match.get("id")
            current_name = match.get("name")
            path_parts.append(current_name or part)
            location_url = f"{BASE_URL}/_/material-box/{current_group_id}"
        if current_name and (not path_parts or path_parts[0] != current_name):
            path_parts = path_parts[1:] if path_parts and current_name in path_parts else path_parts
        return {
            "root_listing": False,
            "group_id": current_group_id,
            "folder_name": current_name,
            "path": "/".join(path_parts) if path_parts else (current_name or ""),
            "url": location_url,
        }

    def list_material_folder(self, group_id: Any) -> Dict[str, Any]:
        data = self.get_group(group_id)
        folders = []
        for sf in data.get("subfolders") or []:
            folders.append({"id": sf.get("id"), "name": sf.get("name") or ""})
        files = []
        for d in data.get("documents") or []:
            files.append({
                "id": d.get("id"),
                "name": d.get("name") or "",
                "extension": d.get("extension") or "",
                "asset_proxy": d.get("asset_proxy"),
                "author_id": d.get("author_id"),
                "timestamp": d.get("timestamp"),
            })
        return {
            "id": data.get("id", group_id),
            "name": data.get("name") or "",
            "folders": folders,
            "files": files,
        }

    def materials_listing(
        self, url: str = "", path: str = "", folder: str = ""
    ) -> Dict[str, Any]:
        loc = self.resolve_material_location(path=path, folder=folder, url=url)
        if loc.get("root_listing"):
            roots = loc["roots"]
            items = [r["name"] for r in roots]
            return {
                "ok": True,
                "url": loc["url"],
                "folder": None,
                "path": None,
                "count": len(items),
                "items": items,
                "folders": [{"id": r["id"], "name": r["name"]} for r in roots],
                "files": [],
            }
        data = self.list_material_folder(loc["group_id"])
        items = [f["name"] for f in data["folders"]] + [f["name"] for f in data["files"]]
        return {
            "ok": True,
            "url": loc["url"],
            "folder": data.get("name") or loc.get("folder_name") or folder or None,
            "path": loc.get("path") or None,
            "count": len(items),
            "items": items,
            "folders": data["folders"],
            "files": data["files"],
            "group_id": loc["group_id"],
        }

    def crawl_materials(
        self, max_depth: int = 4, max_nodes: int = 20000, max_workers: int = 24
    ) -> List[Dict[str, Any]]:
        """Return material tree under the pseudo roots (マイフォルダ / 学内共有).

        Folders in the same level are fetched concurrently to keep requests fast.
        """
        roots = self.get_material_roots()
        root_nodes: List[Dict[str, Any]] = []
        frontier: List[Tuple[Dict[str, Any], int, str]] = []
        for root in roots:
            node: Dict[str, Any] = {
                "name": root["name"],
                "path": root["name"],
                "type": "folder",
                "id": root["id"],
                "children": [],
            }
            root_nodes.append(node)
            frontier.append((node, 0, root["name"]))

        visited = set()
        node_count = 0
        level = 0
        while frontier and level <= max_depth and node_count < max_nodes:
            batch = []
            for node, depth, path in frontier:
                gid = node.get("id")
                if gid in visited:
                    continue
                visited.add(gid)
                batch.append((node, depth, path))
            if not batch:
                break
            next_frontier: List[Tuple[Dict[str, Any], int, str]] = []
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futs = {ex.submit(self.list_material_folder, node["id"]): (node, depth, path)
                        for node, depth, path in batch}
                for fut in as_completed(futs):
                    node, depth, path = futs[fut]
                    node_count += 1
                    try:
                        data = fut.result()
                    except Exception as e:
                        node["error"] = str(e)
                        continue
                    for sf in data["folders"]:
                        sf_name = sf["name"]
                        full = (path + "/" + sf_name).strip("/")
                        child: Dict[str, Any] = {
                            "name": sf_name,
                            "path": full,
                            "type": "folder",
                            "id": sf["id"],
                            "children": [],
                        }
                        node["children"].append(child)
                        if depth < max_depth and sf["id"] not in visited:
                            next_frontier.append((child, depth + 1, full))
                    for f in data["files"]:
                        full = (path + "/" + f["name"]).strip("/")
                        node["children"].append({
                            "name": f["name"],
                            "path": full,
                            "type": "file",
                            "id": f.get("id"),
                            "extension": f.get("extension") or "",
                            "asset_proxy": f.get("asset_proxy"),
                            "group_id": node.get("id"),
                            "children": [],
                        })
            frontier = next_frontier
            level += 1
        return root_nodes

    @staticmethod
    def iter_material_nodes(nodes: List[Dict[str, Any]]):
        for node in nodes:
            yield node
            for child in node.get("children") or []:
                for sub in LoiLoClient.iter_material_nodes([child]):
                    yield sub

    def search_materials(
        self, query: str, max_depth: int = 6, max_workers: int = 24
    ) -> List[Dict[str, Any]]:
        """Search folder/file names via concurrent API traversal."""
        q = (query or "").lower()
        if not q:
            return []
        roots = self.get_material_roots()
        matches: List[Dict[str, Any]] = []
        frontier: List[Tuple[Any, str, str, int]] = []
        for root in roots:
            root_path = root["name"]
            if q in root_path.lower():
                matches.append({
                    "name": root["name"], "path": root_path, "type": "folder",
                    "id": root["id"], "children": [],
                })
            frontier.append((root["id"], root["name"], root_path, 0))

        visited = set()
        level = 0
        while frontier and level <= max_depth:
            batch = []
            for gid, name, path, depth in frontier:
                if gid in visited:
                    continue
                visited.add(gid)
                batch.append((gid, name, path, depth))
            if not batch:
                break
            next_frontier: List[Tuple[Any, str, str, int]] = []
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futs = {ex.submit(self.list_material_folder, gid): (gid, name, path, depth)
                        for gid, name, path, depth in batch}
                for fut in as_completed(futs):
                    gid, name, path, depth = futs[fut]
                    try:
                        data = fut.result()
                    except Exception:
                        continue
                    for sf in data["folders"]:
                        sf_name = sf["name"]
                        full = (path + "/" + sf_name).strip("/")
                        if q in sf_name.lower():
                            matches.append({
                                "name": sf_name, "path": full, "type": "folder",
                                "id": sf["id"], "children": [],
                            })
                        if depth < max_depth and sf["id"] not in visited:
                            next_frontier.append((sf["id"], sf_name, full, depth + 1))
                    for f in data["files"]:
                        f_name = f["name"]
                        if q in f_name.lower():
                            full = (path + "/" + f_name).strip("/")
                            matches.append({
                                "name": f_name,
                                "path": full,
                                "type": "file",
                                "id": f.get("id"),
                                "extension": f.get("extension") or "",
                                "asset_proxy": f.get("asset_proxy"),
                                "group_id": gid,
                                "children": [],
                            })
            frontier = next_frontier
            level += 1
        return matches

    def material_url(self, node: Dict[str, Any]) -> str:
        if node.get("type") == "folder":
            return f"{BASE_URL}/_/material-box/{node.get('id')}"
        gid = node.get("group_id")
        did = node.get("id")
        if gid and did:
            return f"{BASE_URL}/_/material-box/{gid}/{did}"
        return f"{BASE_URL}/_/material-box"

    def download_material(self, node: Dict[str, Any]) -> Tuple[bytes, str]:
        """Download the original bytes of a material file. Returns (data, content_type)."""
        proxy = node.get("asset_proxy")
        if not proxy:
            raise ApiError(f"document has no asset_proxy: {node.get('name')}")
        data, headers = self.get_bytes(f"/api/assets/{proxy}")
        ctype = ""
        for k, v in headers.items():
            if k.lower() == "content-type":
                ctype = v
                break
        return data, ctype

    def get_material_text(self, node: Dict[str, Any]) -> Tuple[str, str]:
        """Download a material document and extract text. Returns (text, content_type)."""
        data, ctype = self.download_material(node)
        ext = (node.get("extension") or "").lower()
        text = extract_text_from_bytes(data, ext, ctype)
        return text, ctype

    # ---------- material upload ----------
    def upload_material(
        self,
        file_path: Path,
        group_id: int,
        retries: int = 3,
    ) -> Dict[str, Any]:
        self.load_session()
        p = Path(file_path)
        if not p.exists() or not p.is_file():
            raise ApiError(f"file not found: {p}")
        ext = p.suffix
        mime = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        file_data = p.read_bytes()
        last_err: Optional[Exception] = None
        for attempt in range(retries):
            try:
                # Step 1: upload generic file
                step1 = self.request(
                    "POST",
                    "/api/generic_files",
                    params={"extension": ext},
                    raw_body=file_data,
                    content_type=mime,
                )
                generic_id = step1.get("id") if isinstance(step1, dict) else None
                if not generic_id:
                    raise ApiError(f"generic_files failed: {step1}")

                # Step 2: create asset
                if mime.startswith("image/"):
                    try:
                        from PIL import Image
                        with Image.open(io.BytesIO(file_data)) as img:
                            w, h = img.size
                        metadata_str = json.dumps([{"width": w, "height": h}])
                    except Exception:
                        metadata_str = json.dumps([{"width": 0, "height": 0}])
                else:
                    metadata_str = json.dumps([{"duration": 0}])
                step2 = self.request(
                    "POST",
                    "/api/assets",
                    json_body={
                        "generic_file_id": generic_id,
                        "page_count": 1,
                        "metadata": metadata_str,
                        "thumbnails": "[]",
                        "auth_token": self.auth_token,
                    },
                )
                asset_id = step2.get("result") if isinstance(step2, dict) else None
                if not asset_id:
                    raise ApiError(f"asset creation failed: {step2}")

                # Step 3: attach as document material
                step3 = self.request(
                    "POST",
                    "/api/documents/assets",
                    form_body={
                        "group_id": str(group_id),
                        "asset": str(asset_id),
                        "name": p.name,
                        "auth_token": self.auth_token or "",
                    },
                )
                doc_id = step3.get("id") if isinstance(step3, dict) else None
                if not doc_id:
                    raise ApiError(f"document creation failed: {step3}")
                return {
                    "file": str(p),
                    "name": p.name,
                    "document_id": doc_id,
                    "asset_id": asset_id,
                    "generic_file_id": generic_id,
                    "size": len(file_data),
                }
            except ApiError as e:
                last_err = e
                if e.status == 401:
                    break
                if attempt < retries - 1:
                    time.sleep(1)
                    continue
                raise
            except Exception as e:
                last_err = ApiError(str(e))
                if attempt < retries - 1:
                    time.sleep(1)
                    continue
                raise last_err
        raise last_err or ApiError("upload failed")


# ---------- note parsing (adapted from samcct-bit/loilonote-cli, MIT) ----------
def parse_note_zip(data):
    """Parse note ZIP bytes into structured dict."""
    zf = zipfile.ZipFile(io.BytesIO(data))
    namelist = zf.namelist()

    version = None
    header = None
    body = None

    if "version" in namelist:
        try:
            version = zf.read("version").decode("utf-8").strip()
        except Exception:
            pass
    if "header" in namelist:
        try:
            header = json.loads(zf.read("header").decode("utf-8"))
        except Exception:
            pass
    if "body" in namelist:
        try:
            body = json.loads(zf.read("body").decode("utf-8"))
        except Exception:
            pass

    frames = []
    if body and isinstance(body, dict):
        root = body.get("entire_body", body)
        if isinstance(root, dict):
            frames = root.get("data", {}).get("frames", [])
            if not frames and isinstance(root.get("frames"), list):
                frames = root.get("frames", [])

    frame_types = list(dict.fromkeys(f.get("type") for f in frames if f.get("type")))

    # Extract text
    texts = []
    for frame in frames:
        # Asset descriptions (e.g. shared PDF cards)
        content = frame.get("content", {}) if isinstance(frame.get("content"), dict) else {}
        asset = content.get("asset", {}) if isinstance(content.get("asset"), dict) else {}
        desc = asset.get("description")
        if isinstance(desc, str) and desc.strip():
            texts.append(desc.strip())
        gadgets = frame.get("gadgets", {})
        if not isinstance(gadgets, dict):
            continue
        for key in gadgets:
            gadget = gadgets[key]
            if not isinstance(gadget, dict):
                continue
            if gadget.get("text") and isinstance(gadget["text"], str):
                texts.append(gadget["text"])
            if gadget.get("html") and isinstance(gadget["html"], str):
                texts.append(re.sub(r"<[^>]+>", "", gadget["html"]))

    # Extract assets (remote_id references)
    assets = []
    seen_rids = set()
    for frame in frames:
        content = frame.get("content", {}) if isinstance(frame.get("content"), dict) else {}
        # content.asset (e.g. PDF/image frames)
        casset = content.get("asset", {}) if isinstance(content.get("asset"), dict) else {}
        rid = casset.get("remote_id")
        if rid and rid not in seen_rids:
            seen_rids.add(rid)
            assets.append({
                "frame_id": frame.get("id"),
                "frame_type": frame.get("type"),
                "remote_id": rid,
                "extension": casset.get("extension"),
                "description": casset.get("description"),
                "source": "content.asset",
            })
        gadgets = frame.get("gadgets", {})
        if not isinstance(gadgets, dict):
            continue
        drawn = gadgets.get("drawn")
        if isinstance(drawn, dict):
            asset = drawn.get("asset", {})
            if isinstance(asset, dict) and asset.get("remote_id") and asset["remote_id"] not in seen_rids:
                seen_rids.add(asset["remote_id"])
                assets.append({
                    "frame_id": frame.get("id"),
                    "frame_type": frame.get("type"),
                    "remote_id": asset["remote_id"],
                    "extension": asset.get("extension"),
                    "description": asset.get("description"),
                    "source": "drawn.asset",
                })
        bgm = gadgets.get("bgm")
        if isinstance(bgm, dict):
            img = bgm.get("image", {})
            if isinstance(img, dict) and img.get("remote_id") and img["remote_id"] not in seen_rids:
                seen_rids.add(img["remote_id"])
                assets.append({
                    "frame_id": frame.get("id"),
                    "frame_type": f"{frame.get('type')}-bg",
                    "remote_id": img["remote_id"],
                    "extension": img.get("extension"),
                    "description": img.get("description"),
                    "source": "bgm.image",
                })

    return {
        "version": version,
        "header": header,
        "body": body,
        "zip_files": namelist,
        "frame_count": len(frames),
        "frame_types": frame_types,
        "texts": texts,
        "assets": assets,
    }


def extract_text_from_bytes(data: bytes, ext: str, content_type: str = "") -> str:
    ext = (ext or "").lower()
    ctype = (content_type or "").lower()
    if ext == ".pdf" or "pdf" in ctype:
        if _HAS_PYMUPDF:
            doc = fitz.open(stream=data, filetype="pdf")
            texts = [page.get_text() for page in doc]
            full = "\n".join(texts)
            if not full.strip() and _HAS_TESSERACT:
                ocr_texts = []
                for i, page in enumerate(doc):
                    if i >= 20:
                        break
                    pix = page.get_pixmap(dpi=150)
                    img = _PILImage.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    try:
                        ocr_texts.append(pytesseract.image_to_string(img, lang="jpn"))
                    except Exception as e:
                        ocr_texts.append(f"[OCR error: {e}]")
                full = "\n".join(ocr_texts)
            doc.close()
            return full
        pdf_bin = shutil.which("pdftotext")
        if pdf_bin:
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
                    f.write(data)
                    tmp = f.name
                proc = subprocess.run(
                    [pdf_bin, "-layout", tmp, "-"],
                    capture_output=True, timeout=60,
                )
                if proc.returncode == 0:
                    return proc.stdout.decode("utf-8", "replace")
            except Exception:
                pass
            finally:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except Exception:
                        pass
        if _HAS_PYPDF:
            try:
                reader = pypdf.PdfReader(io.BytesIO(data))
                return "\n".join((pg.extract_text() or "") for pg in reader.pages)
            except Exception:
                pass
        raise ApiError("PDF extraction requires pdftotext, PyMuPDF, or pypdf")
    if ext in (".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm") or ctype.startswith("text/"):
        for enc in ("utf-8", "utf-8-sig", "shift_jis", "cp932", "euc-jp"):
            try:
                text = data.decode(enc)
                if ext in (".html", ".htm"):
                    text = re.sub(r"<script[\s\S]*?</script>", "", text, flags=re.I)
                    text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.I)
                    text = re.sub(r"<[^>]+>", " ", text)
                return text
            except Exception:
                continue
        return data.decode("utf-8", "replace")
    if ext == ".docx":
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            xml = zf.read("word/document.xml").decode("utf-8", "replace")
            xml = xml.replace("</w:p>", "\n")
            parts = re.findall(r"<w:t[^>]*>([^<]*)</w:t>", xml)
            text = "".join(parts)
            text = re.sub(r"\n+", "\n", text)
            return text
        except Exception as e:
            raise ApiError(f"failed to extract docx: {e}")
    if ext == ".pptx":
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            slides = sorted(
                [n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                key=lambda n: int(re.search(r"slide(\d+)", n).group(1)),
            )
            out = []
            for name in slides:
                xml = zf.read(name).decode("utf-8", "replace")
                texts = re.findall(r"<a:t[^>]*>([^<]*)</a:t>", xml)
                out.append("".join(texts))
            return "\n---\n".join(out)
        except Exception as e:
            raise ApiError(f"failed to extract pptx: {e}")
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff") or ctype.startswith("image/"):
        if _HAS_TESSERACT:
            try:
                img = _PILImage.open(io.BytesIO(data))
                return pytesseract.image_to_string(img, lang="jpn")
            except Exception as e:
                raise ApiError(f"OCR failed: {e}")
        return ""
    return ""


# ---------- URL helpers ----------
def parse_course_id(url: str) -> Optional[int]:
    if not url:
        return None
    m = re.search(r"/_/(\d+)", url)
    if m:
        return int(m.group(1))
    m = re.search(r"[?&]course_id=(\d+)", url)
    if m:
        return int(m.group(1))
    if url.strip().isdigit():
        return int(url.strip())
    return None


def parse_note_id(url: str) -> Optional[int]:
    if not url:
        return None
    if url.strip().isdigit():
        return int(url.strip())
    m = re.search(r"/_/\d+/(\d+)", url)
    if m:
        return int(m.group(1))
    m = re.search(r"[?&]note_id=(\d+)", url)
    if m:
        return int(m.group(1))
    return None


def is_shared_notes_url(url: str) -> bool:
    return "sharedNoteList" in (url or "")


def load_courses_cache() -> List[Dict[str, Any]]:
    if COURSES_CACHE.exists():
        try:
            data = json.loads(COURSES_CACHE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            pass
    return []


def save_courses_cache(courses: List[Dict[str, Any]]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    COURSES_CACHE.write_text(json.dumps(courses, ensure_ascii=False, indent=2), encoding="utf-8")


def load_note_text_cache() -> Dict[str, str]:
    if NOTE_TEXT_CACHE.exists():
        try:
            data = json.loads(NOTE_TEXT_CACHE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    return {}


def save_note_text_cache(cache: Dict[str, str]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    NOTE_TEXT_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
