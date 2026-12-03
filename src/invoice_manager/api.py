"""Same-origin local API and static UI for invoice management."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path, PureWindowsPath
import subprocess
import secrets
import stat
from tempfile import SpooledTemporaryFile
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect

from .batches import BatchService
from .config import AppConfig, initialize_root, preview_root
from .db import connect, initialize_database
from .export import export_csv, export_xlsx
from .ingest import DirectoryMonitor, InvoiceIngestor, MAX_FILE_BYTES
from .models import InvoiceMetadata, InvoiceState
from .recognition import inspect_content
from .paths import directory_chain, is_reparse_point
from .repository import InvoiceRepository
from .runtime_lock import LedgerInUseError, ledger_lock


_STATES = tuple(state.value for state in InvoiceState)


def default_config_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    return Path(base) / "InvoiceProcessing" / "config.json"


def _total_cents(metadata):
    if metadata.amount_cents is None:
        return None
    return metadata.amount_cents + (metadata.tax_cents or 0)


def _invoice_json(invoice, root_dir=None):
    metadata = asdict(invoice.metadata)
    data = {
        "id": invoice.id, "original_name": invoice.original_name,
        "relative_path": invoice.relative_path.as_posix(), "sha256": invoice.sha256,
        "mime_type": invoice.mime_type, "source": invoice.source,
        "imported_at": invoice.imported_at, "state": invoice.state.value,
        "created_at": invoice.created_at, "updated_at": invoice.updated_at,
        "total_cents": _total_cents(invoice.metadata),
        "metadata": metadata, **metadata,
    }
    if root_dir is not None:
        data["file_available"] = (Path(root_dir) / invoice.relative_path).is_file()
    return data


def _reveal_in_explorer(path: Path) -> None:
    if os.name != "nt":
        raise HTTPException(501, "Revealing a folder is only supported on Windows")
    subprocess.Popen(["explorer", f"/select,{path}"], close_fds=True)


def _safe_bytes(config: AppConfig, relative: Path, expected_digest: str) -> bytes:
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(404, "Invoice file path is invalid")
    root = config.root_dir
    path = root / relative
    try:
        directory_chain(path.parent)
        entry = path.lstat()
        if is_reparse_point(entry) or not stat.S_ISREG(entry.st_mode):
            raise HTTPException(404, "Registered original is not a regular file")
        raw = path.read_bytes()
    except (OSError, ValueError) as error:
        raise HTTPException(404, "Registered original is unavailable") from error
    if sha256(raw).hexdigest() != expected_digest:
        raise HTTPException(409, "Registered original content has changed")
    return raw


def create_app(config_file: Path | None = None) -> FastAPI:
    config_path = Path(config_file) if config_file is not None else default_config_path()
    app_token = secrets.token_urlsafe(32)
    previews = {}
    batch_previews = {}
    state = dict.fromkeys(("config", "repository", "ingestor", "monitor", "batches", "lock_context"))

    def acquire(config, *, create_parent=False):
        context = ledger_lock(config, create_parent=create_parent)
        try:
            context.__enter__()
        except LedgerInUseError as error:
            raise HTTPException(409, "This invoice directory is already open in another instance.") from error
        return context

    def activate(config: AppConfig, *, setup=None):
        old_config = state["config"]
        if setup is not None and old_config and old_config.root_dir == config.root_dir:
            root, preview = setup
            initialized = initialize_root(root, preview.candidates, preview=preview)
            for relative in initialized.selected_files:
                state["ingestor"].ingest(config.root_dir / relative, "external")
            state["monitor"].rescan()
            config.save(config_path)
            return len(initialized.selected_files)

        lock_context = monitor = None

        def lock_before_write(candidate):
            nonlocal lock_context
            lock_context = acquire(candidate, create_parent=True)

        try:
            selected_files = ()
            if setup is not None:
                root, preview = setup
                initialized = initialize_root(root, preview.candidates, preview=preview, before_write=lock_before_write)
                selected_files = initialized.selected_files
            else:
                if not config.root_dir.is_dir() or not config.db_path.is_file():
                    raise HTTPException(409, "Configured invoice directory or ledger is unavailable; choose the directory and preview setup")
                lock_context = acquire(config)
                directory_chain(config.root_dir)
                initialize_database(config.db_path)
            repository = InvoiceRepository(config.db_path)
            ingestor = InvoiceIngestor(config, repository)
            monitor = DirectoryMonitor(ingestor, poll_interval=1)
            batches = BatchService(repository, config.root_dir, config.batches_dir)
            batches.reconcile()
            for relative in selected_files:
                ingestor.ingest(config.root_dir / relative, "external")
            try:
                monitor.rescan()
            except OSError:
                if setup is not None:
                    raise
            monitor.start()
            if setup is not None:
                config.save(config_path)
        except Exception:
            try:
                if monitor is not None:
                    monitor.stop()
            finally:
                if lock_context is not None:
                    lock_context.__exit__(None, None, None)
            raise

        old_monitor, old_lock = state["monitor"], state["lock_context"]
        if old_monitor is not None:
            old_monitor.stop()
        if old_lock is not None:
            old_lock.__exit__(None, None, None)
        state.update(config=config, repository=repository, ingestor=ingestor, monitor=monitor, batches=batches, lock_context=lock_context, startup_error=None, startup_error_code=None)
        batch_previews.clear()
        return len(selected_files)

    @asynccontextmanager
    async def lifespan(_app):
        if config_path.is_file():
            try:
                config = AppConfig.load(config_path)
                state["attempted_root"] = str(config.root_dir)
                activate(config)
            except Exception as error:
                # Keep the UI available for a safe reconfiguration; health reports the error.
                in_use = "already open" in str(error).casefold()
                state["startup_error"] = "此发票目录已在另一个应用实例打开。请切换到现有窗口。" if in_use else "配置目录或电子发票台账不可用，请检查备份后重新选择目录。"
                state["startup_error_code"] = "directory_in_use" if in_use else "configuration_error"
        yield
        monitor = state.get("monitor")
        if monitor is not None:
            monitor.stop()
        lock_context = state.get("lock_context")
        if lock_context is not None:
            lock_context.__exit__(None, None, None)

    app = FastAPI(title="Invoice Manager", lifespan=lifespan)
    app.state.invoice_manager = state
    app.state.config_path = config_path
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    @app.middleware("http")
    async def guard_host(request: Request, call_next):
        host = (request.url.hostname or "").casefold()
        if host not in {"127.0.0.1", "localhost", "::1"} and not (
            host == "testserver" and request.client and request.client.host == "testclient"
        ):
            return Response("Untrusted Host", status_code=400)
        return await call_next(request)

    def require_write(request: Request, token: str | None):
        origin = request.headers.get("origin")
        host = request.headers.get("host")
        if not origin or origin.casefold() not in {f"http://{host}".casefold(), f"https://{host}".casefold()}:
            raise HTTPException(403, "Cross-origin write rejected")
        if request.headers.get("x-requested-with") != "InvoiceManager" or not secrets.compare_digest(token or "", app_token):
            raise HTTPException(403, "Local write token missing or invalid")

    def need_config():
        if state["config"] is None:
            raise HTTPException(409, "Setup is required")
        return state["config"]

    def current_rows(state_filter=None):
        repository = state["repository"]
        if repository is None:
            raise HTTPException(409, "Setup is required")
        if state_filter and state_filter not in _STATES:
            raise HTTPException(400, "Unknown invoice state")
        return repository.list(InvoiceState(state_filter) if state_filter else None)

    def filtered_rows(request: Request, rows):
        query = request.query_params.get("q", "").casefold().strip()
        if query:
            rows = [row for row in rows if query in " ".join((row.original_name, row.metadata.invoice_number or "", row.metadata.seller or "", row.metadata.issue_date or "")).casefold()]
        low, high = request.query_params.get("min_cents"), request.query_params.get("max_cents")
        try:
            low_value = int(low) if low else None
            high_value = int(high) if high else None
        except ValueError as error:
            raise HTTPException(422, "Amount filters must be integer cents") from error
        if low_value is not None:
            rows = [row for row in rows if _total_cents(row.metadata) is not None and _total_cents(row.metadata) >= low_value]
        if high_value is not None:
            rows = [row for row in rows if _total_cents(row.metadata) is not None and _total_cents(row.metadata) <= high_value]
        start, end = request.query_params.get("from"), request.query_params.get("to")
        if start:
            rows = [row for row in rows if row.metadata.issue_date and row.metadata.issue_date >= start]
        if end:
            rows = [row for row in rows if row.metadata.issue_date and row.metadata.issue_date <= end]
        sort = request.query_params.get("sort", "imported_at")
        allowed = {"imported_at", "issue_date", "invoice_number", "seller", "amount_cents", "state"}
        if sort not in allowed:
            raise HTTPException(400, "Unsupported sort field")
        reverse = request.query_params.get("direction", "desc") == "desc"
        def key(row):
            if sort == "invoice_number":
                value = row.metadata.invoice_number
            elif sort == "issue_date":
                value = row.metadata.issue_date
            elif sort == "seller":
                value = row.metadata.seller
            elif sort == "amount_cents":
                value = _total_cents(row.metadata)
            elif sort == "state":
                value = row.state.value
            else:
                value = row.imported_at
            return (value is None, value if value is not None else "")
        return sorted(rows, key=key, reverse=reverse)

    @app.get("/", response_class=HTMLResponse)
    async def index():
        index_path = Path(__file__).parent / "static" / "index.html"
        return HTMLResponse(index_path.read_text(encoding="utf-8"))

    @app.get("/api/session-token")
    async def session_token():
        return {"token": app_token}

    @app.get("/api/health")
    async def health():
        config = state["config"]
        counts = {name: 0 for name in _STATES}
        if config:
            try:
                for invoice in state["repository"].list():
                    counts[invoice.state.value] += 1
            except Exception:
                return {"service": "invoice-manager", "status": "error", "health": "ledger_unavailable", "root_dir": str(config.root_dir), "monitor_running": False, "last_scan_at": None, "issue_count": 0, "invoices_by_state": counts}
        monitor = state["monitor"]
        monitor_health = monitor.health if monitor else None
        return {"service": "invoice-manager", "status": "ok" if config else "setup_required", "health": "healthy" if config and not state.get("startup_error") else "setup_required" if not config else "degraded", "root_dir": str(config.root_dir) if config else state.get("attempted_root"), "error_code": state.get("startup_error_code"), "monitor_running": bool(monitor_health and monitor_health.running), "last_scan_at": monitor_health.last_scan_at.isoformat() if monitor_health and monitor_health.last_scan_at else None, "last_error": monitor_health.last_error if monitor_health else state.get("startup_error"), "issue_count": monitor_health.issue_count if monitor_health else 0, "invoices_by_state": counts}

    @app.get("/api/setup")
    async def setup_status():
        config = state["config"]
        return {"configured": bool(config), "root_dir": str(config.root_dir) if config else None, "default_root": str(AppConfig().root_dir)}

    @app.post("/api/setup/preview")
    async def setup_preview(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        body = await request.json()
        root = body.get("root_dir")
        if not isinstance(root, str) or not root.strip():
            raise HTTPException(422, "Choose a directory")
        try:
            preview = preview_root(Path(root))
        except (OSError, ValueError) as error:
            raise HTTPException(422, str(error)) from error
        preview_id = uuid4().hex
        previews[preview_id] = (Path(root), preview)
        return {"preview_id": preview_id, "root_dir": str(preview.root_dir), "candidates": [path.as_posix() for path in preview.candidates], "count": len(preview.candidates)}

    @app.post("/api/setup/confirm")
    async def setup_confirm(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        body = await request.json()
        preview_id = body.get("preview_id")
        entry = previews.pop(preview_id, None) if isinstance(preview_id, str) else None
        if entry is None:
            raise HTTPException(409, "Setup preview expired; preview again")
        root, preview = entry
        try:
            registered = activate(AppConfig(preview.root_dir), setup=(root, preview))
        except HTTPException:
            raise
        except Exception as error:
            raise HTTPException(422, f"Setup could not be completed safely: {error}") from error
        return {"configured": True, "root_dir": str(preview.root_dir), "registered": registered}

    @app.get("/api/invoices")
    async def invoices(request: Request):
        config = need_config()
        rows = filtered_rows(request, current_rows(request.query_params.get("state")))
        limit = min(max(int(request.query_params.get("limit", "250")), 1), 1000)
        offset = max(int(request.query_params.get("offset", "0")), 0)
        return {"items": [_invoice_json(row, config.root_dir) for row in rows[offset:offset + limit]], "total": len(rows), "offset": offset, "limit": limit, "root_dir": str(config.root_dir)}

    @app.get("/api/invoices/{invoice_id}")
    async def invoice_detail(invoice_id: str):
        repository = state["repository"]
        if repository is None:
            raise HTTPException(409, "Setup is required")
        invoice = repository.get(invoice_id)
        if invoice is None:
            raise HTTPException(404, "Invoice not found")
        payload = {"invoice": _invoice_json(invoice, need_config().root_dir)}
        # Pre-fill a not-yet-reviewed invoice with unconfirmed candidates from its original.
        # The user still reviews and saves them; nothing is written here.
        if invoice.state == InvoiceState.PENDING_REVIEW and not any((
            invoice.metadata.invoice_number, invoice.metadata.issue_date,
            invoice.metadata.seller, invoice.metadata.amount_cents,
        )):
            try:
                raw = _safe_bytes(need_config(), invoice.relative_path, invoice.sha256)
                _mime, candidate = inspect_content(invoice.relative_path.suffix.lower(), raw)
            except (HTTPException, ValueError):
                candidate = None
            if candidate is not None and candidate.recognition_source:
                payload["candidates"] = asdict(candidate)
        return payload

    @app.get("/api/invoices/{invoice_id}/file")
    async def invoice_file(invoice_id: str):
        repository = state["repository"]
        if repository is None:
            raise HTTPException(409, "Setup is required")
        invoice = repository.get(invoice_id)
        if invoice is None:
            raise HTTPException(404, "Invoice not found")
        raw = _safe_bytes(need_config(), invoice.relative_path, invoice.sha256)
        media = invoice.mime_type if invoice.mime_type in {"application/pdf", "image/jpeg", "image/png"} else "application/octet-stream"
        return Response(raw, media_type=media, headers={"Content-Disposition": f'inline; filename="{invoice.id}{invoice.relative_path.suffix.lower()}"', "X-Content-Type-Options": "nosniff"})

    @app.get("/api/invoices/{invoice_id}/events")
    async def invoice_events(invoice_id: str):
        config = need_config()
        if state["repository"].get(invoice_id) is None:
            raise HTTPException(404, "Invoice not found")
        with connect(config.db_path) as db:
            rows = db.execute("SELECT occurred_at,action,result,details,batch_id FROM events WHERE invoice_id=? ORDER BY id DESC LIMIT 200", (invoice_id,)).fetchall()
        return {"items": [dict(row) for row in rows]}

    @app.post("/api/invoices/{invoice_id}/reveal")
    async def reveal_invoice(invoice_id: str, request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        config = need_config()
        invoice = state["repository"].get(invoice_id)
        if invoice is None:
            raise HTTPException(404, "Invoice not found")
        relative = invoice.relative_path
        if relative.is_absolute() or ".." in relative.parts:
            raise HTTPException(404, "Invoice file is unavailable")
        path = config.root_dir / relative
        try:
            directory_chain(path.parent)
            entry = path.lstat()
            if is_reparse_point(entry) or not stat.S_ISREG(entry.st_mode):
                raise ValueError("not a regular file")
        except (OSError, ValueError) as error:
            raise HTTPException(404, "Invoice file is unavailable") from error
        _reveal_in_explorer(path)
        return {"revealed": relative.as_posix()}

    @app.patch("/api/invoices/{invoice_id}")
    async def update_invoice(invoice_id: str, request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        body = await request.json()
        allowed = set(InvoiceMetadata.__dataclass_fields__)
        if not set(body).issubset(allowed):
            raise HTTPException(422, "Unsupported metadata field")
        repository = state["repository"]
        invoice = repository.get(invoice_id) if repository is not None else None
        if invoice is None:
            raise HTTPException(404, "Invoice not found")
        if invoice.state == InvoiceState.REIMBURSED:
            # Once reimbursement is confirmed, only the free-text note may change.
            current = asdict(invoice.metadata)
            for field, value in body.items():
                if field != "notes" and current.get(field) != value:
                    raise HTTPException(409, "Only notes can be changed after reimbursement")
            notes = body.get("notes", invoice.metadata.notes or "")
            if not isinstance(notes, str) or len(notes) > 500:
                raise HTTPException(422, "Notes must be text up to 500 characters")
            try:
                result = repository.update_notes(invoice_id, notes)
            except KeyError as error:
                raise HTTPException(404, "Invoice not found") from error
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            return {"invoice": _invoice_json(result, need_config().root_dir)}
        try:
            result = state["ingestor"].confirm_metadata(invoice_id, InvoiceMetadata(**body))
        except KeyError as error:
            raise HTTPException(404, "Invoice not found") from error
        except (TypeError, ValueError) as error:
            raise HTTPException(422, str(error)) from error
        return {"invoice": _invoice_json(result)}

    async def read_upload(request: Request):
        # Admit the entire bounded body before the multipart parser sees any bytes.
        limit = MAX_FILE_BYTES + 64 * 1024
        length = request.headers.get("content-length")
        if length is not None:
            try:
                declared = int(length)
                if declared < 0:
                    raise ValueError
            except ValueError as error:
                raise HTTPException(400, "Invalid Content-Length") from error
            if declared > limit:
                raise HTTPException(413, "Upload body exceeds size limit")
        with SpooledTemporaryFile(max_size=128 * 1024) as body:
            try:
                received = 0
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > limit:
                        raise HTTPException(413, "Upload body exceeds size limit")
                    if chunk:
                        body.write(chunk)
            except ClientDisconnect as error:
                raise HTTPException(400, "Upload disconnected") from error
            body.seek(0)

            async def receive():
                chunk = body.read(128 * 1024)
                return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}

            admitted = Request(request.scope, receive)
            try:
                async with admitted.form(max_files=1, max_fields=0) as form:
                    file = form.get("file")
                    if not isinstance(file, UploadFile):
                        raise HTTPException(422, "Choose one file")
                    payload = await file.read(MAX_FILE_BYTES + 1)
                    if len(payload) > MAX_FILE_BYTES:
                        raise HTTPException(413, "Upload exceeds 20 MiB")
                    return payload, file.filename
            except ValueError as error:
                raise HTTPException(400, "Invalid multipart upload") from error

    @app.post("/api/uploads", status_code=201)
    async def upload(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        config = need_config()
        payload, filename = await read_upload(request)
        if state["config"] is not config:
            raise HTTPException(409, "Invoice directory changed during upload; retry")
        if not payload:
            raise HTTPException(422, "Empty upload")
        basename = PureWindowsPath(filename or "").name
        if basename in {"", ".", ".."} or Path(basename).suffix.casefold() not in {".pdf", ".jpg", ".jpeg", ".png"}:
            raise HTTPException(422, "Unsupported upload filename")
        staging = config.data_dir / ".upload-staging"
        staging.mkdir(exist_ok=True)
        directory_chain(staging)
        upload_dir = staging / uuid4().hex
        upload_dir.mkdir()
        temporary = upload_dir / basename
        try:
            with temporary.open("xb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            result = state["ingestor"].ingest(temporary, "upload")
        except (OSError, ValueError) as error:
            raise HTTPException(422, str(error)) from error
        finally:
            temporary.unlink(missing_ok=True)
            upload_dir.rmdir()
        return {"invoice": _invoice_json(result.invoice, config.root_dir), "created": result.created, "possible_duplicate_ids": list(result.possible_duplicate_ids)}

    @app.post("/api/scan")
    async def scan(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        need_config()
        try:
            result = state["monitor"].rescan()
        except (OSError, ValueError) as error:
            raise HTTPException(503, str(error)) from error
        return {"registered": [{"invoice": _invoice_json(item.invoice), "created": item.created} for item in result.registrations], "waiting": [path.as_posix() for path in result.waiting], "issues": [{"path": item.relative_path.as_posix(), "message": item.message} for item in result.issues]}

    def valid_ids(ids):
        if not isinstance(ids, list) or not ids or len(ids) > 500 or any(not isinstance(item, str) for item in ids):
            raise HTTPException(422, "Select one or more invoices")
        if len(set(ids)) != len(ids):
            raise HTTPException(422, "Invoice IDs must be unique")
        return ids

    def batch_snapshot(config, ids):
        items, sources = [], []
        total = 0
        import pymupdf
        for invoice_id in ids:
            invoice = state["repository"].get(invoice_id)
            if invoice is None or invoice.state != InvoiceState.REIMBURSABLE:
                raise HTTPException(422, f"Invoice {invoice_id} is not eligible")
            raw = _safe_bytes(config, invoice.relative_path, invoice.sha256)
            if invoice.mime_type == "application/pdf":
                try:
                    with pymupdf.open(stream=raw, filetype="pdf") as doc:
                        pages = doc.page_count
                except Exception as error:
                    raise HTTPException(422, f"Cannot preview {invoice.original_name}: {error}") from error
            else:
                pages = 1
            total += _total_cents(invoice.metadata) or 0
            items.append(_invoice_json(invoice))
            sources.append({"invoice_id": invoice.id, "name": invoice.original_name, "page_count": pages, "requires_page_choice": pages > 1, "relative_path": invoice.relative_path.as_posix()})
        return {"items": items, "invoice_ids": ids, "sources": sources, "invoice_count": len(items), "page_count": sum(source["page_count"] for source in sources), "total_cents": total, "page_choices": ["all", "cancel"], "rotations": [0, 90, 180, 270]}

    @app.post("/api/batches/preview")
    async def batch_preview(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        body = await request.json()
        snapshot = batch_snapshot(need_config(), valid_ids(body.get("invoice_ids")))
        now = monotonic()
        for key, (expires, _) in list(batch_previews.items()):
            if expires <= now:
                del batch_previews[key]
        if len(batch_previews) >= 64:
            del batch_previews[next(iter(batch_previews))]
        preview_id = uuid4().hex
        batch_previews[preview_id] = (now + 5 * 60, snapshot)
        return {"preview_id": preview_id, **snapshot}

    @app.get("/api/batches")
    async def list_batches():
        config = need_config()
        with connect(config.db_path) as db:
            rows = db.execute("SELECT b.id,b.created_at,b.output_path,b.page_count,b.generated_at,b.invoice_count,b.total_cents,b.state,b.confirmed_at,group_concat(i.invoice_number,', ') AS invoice_numbers FROM batches b LEFT JOIN batch_items bi ON bi.batch_id=b.id LEFT JOIN invoices i ON i.id=bi.invoice_id GROUP BY b.id ORDER BY b.created_at DESC").fetchall()
        return {"items": [dict(row) for row in rows]}

    @app.post("/api/batches", status_code=201)
    async def generate_batch(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        body = await request.json()
        config = need_config()
        ids = valid_ids(body.get("invoice_ids"))
        preview_id = body.get("preview_id")
        if not isinstance(preview_id, str) or not preview_id:
            raise HTTPException(422, "A batch preview ID is required")
        entry = batch_previews.pop(preview_id, None)
        if not entry or entry[0] <= monotonic() or entry[1]["invoice_ids"] != ids:
            raise HTTPException(409, "Batch preview expired, was already used, or selection changed; preview again")
        try:
            snapshot = batch_snapshot(config, ids)
        except HTTPException as error:
            raise HTTPException(409, "Invoice eligibility or original changed; preview again") from error
        if snapshot != entry[1]:
            raise HTTPException(409, "Invoice details changed; preview the batch again")
        choices_by_id, rotations_by_id = body.get("page_choices", {}), body.get("page_rotations", {})
        if not isinstance(choices_by_id, dict) or not isinstance(rotations_by_id, dict) or not set(choices_by_id).issubset(ids) or not set(rotations_by_id).issubset(ids):
            raise HTTPException(422, "Page decisions must reference selected invoice IDs")
        page_choices, page_rotations = {}, {}
        for source in snapshot["sources"]:
            invoice_id = source["invoice_id"]
            path = str(config.root_dir / source["relative_path"])
            choice = choices_by_id.get(invoice_id)
            if choice not in (None, "all") or (source["requires_page_choice"] and choice != "all"):
                raise HTTPException(422, "Include all pages of each multi-page invoice or cancel generation")
            page_choices[path] = choice
            if invoice_id in rotations_by_id:
                rotation = rotations_by_id[invoice_id]
                if type(rotation) is not int or rotation not in (0, 90, 180, 270):
                    raise HTTPException(422, "Rotation must be 0, 90, 180, or 270 degrees")
                page_rotations[path] = rotation
        try:
            batch = state["batches"].generate(ids, page_choices, body.get("request_id"), page_rotations)
        except KeyError as error:
            raise HTTPException(404, f"Invoice not found: {error}") from error
        except (ValueError, OSError) as error:
            raise HTTPException(422, str(error)) from error
        return {"id": batch.id, "output_path": str(batch.output_path), "page_count": batch.page_count, "generated_at": batch.generated_at, "invoice_count": batch.invoice_count, "total_cents": batch.total_cents, "state": batch.state}

    def verified_batch_bytes(config: AppConfig, batch_id: str) -> bytes:
        with connect(config.db_path) as db:
            row = db.execute("SELECT output_path,state FROM batches WHERE id=?", (batch_id,)).fetchone()
            identity = db.execute("SELECT details FROM events WHERE batch_id=? AND action='batch_artifact_prepared' AND result='success' ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
        if row is None or row["state"] not in {"generated", "confirmed"} or identity is None:
            raise HTTPException(404, "Generated batch PDF not found")
        path = Path(row["output_path"])
        if path.absolute().parent != config.batches_dir.absolute() or not path.name.startswith("batch-") or path.suffix.casefold() != ".pdf":
            raise HTTPException(404, "Batch output path is outside the managed batch directory")
        try:
            directory_chain(config.batches_dir)
            entry = path.lstat()
            if is_reparse_point(entry) or not stat.S_ISREG(entry.st_mode):
                raise ValueError("Not a regular output file")
            raw = path.read_bytes()
        except (OSError, ValueError) as error:
            raise HTTPException(404, "Generated PDF is unavailable") from error
        if sha256(raw).hexdigest() != identity["details"]:
            raise HTTPException(409, "Generated PDF no longer matches its validated artifact; refusing to read or confirm")
        return raw

    @app.get("/api/batches/{batch_id}/pdf")
    async def batch_pdf(batch_id: str):
        raw = verified_batch_bytes(need_config(), batch_id)
        return Response(raw, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="batch-{batch_id}.pdf"', "X-Content-Type-Options": "nosniff"})

    @app.post("/api/batches/{batch_id}/confirm")
    async def confirm_batch(batch_id: str, request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        verified_batch_bytes(need_config(), batch_id)
        try:
            batch = state["batches"].confirm(batch_id)
        except KeyError as error:
            raise HTTPException(404, "Batch not found") from error
        except (ValueError, OSError) as error:
            raise HTTPException(422, str(error)) from error
        return {"id": batch.id, "state": batch.state, "confirmed_at": batch.confirmed_at}

    @app.get("/api/export")
    async def export_ledger(format: str = "csv"):
        rows = current_rows()
        if format == "csv":
            payload, media, suffix = export_csv(rows), "text/csv; charset=utf-8", "csv"
        elif format == "xlsx":
            payload, media, suffix = export_xlsx(rows), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"
        else:
            raise HTTPException(400, "format must be csv or xlsx")
        return Response(payload, media_type=media, headers={"Content-Disposition": f"attachment; filename=invoice-ledger.{suffix}", "X-Content-Type-Options": "nosniff"})

    return app
