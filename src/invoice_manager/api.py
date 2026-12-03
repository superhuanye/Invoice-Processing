"""Same-origin local API and static UI for invoice management."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path, PureWindowsPath
import secrets
import stat
from uuid import uuid4

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from .batches import BatchService
from .config import AppConfig, initialize_root, preview_root
from .db import connect, initialize_database
from .export import export_csv, export_xlsx
from .ingest import DirectoryMonitor, InvoiceIngestor, MAX_FILE_BYTES
from .models import InvoiceMetadata, InvoiceState
from .paths import directory_chain, is_reparse_point
from .repository import InvoiceRepository
from .runtime_lock import LedgerInUseError, ledger_lock


_STATES = tuple(state.value for state in InvoiceState)


def default_config_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    return Path(base) / "InvoiceProcessing" / "config.json"


def _invoice_json(invoice):
    metadata = asdict(invoice.metadata)
    return {
        "id": invoice.id, "original_name": invoice.original_name,
        "relative_path": invoice.relative_path.as_posix(), "sha256": invoice.sha256,
        "mime_type": invoice.mime_type, "source": invoice.source,
        "imported_at": invoice.imported_at, "state": invoice.state.value,
        "created_at": invoice.created_at, "updated_at": invoice.updated_at,
        "metadata": metadata, **metadata,
    }


def _safe_bytes(config: AppConfig, relative: Path, expected_digest: str) -> bytes:
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(404, "Invoice file path is invalid")
    root = config.root_dir
    path = root / relative
    try:
        directory_chain(path.parent)
        entry = path.lstat()
    except OSError as error:
        raise HTTPException(404, "Registered original is unavailable") from error
    if is_reparse_point(entry) or not stat.S_ISREG(entry.st_mode):
        raise HTTPException(404, "Registered original is not a regular file")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected_digest:
        raise HTTPException(409, "Registered original content has changed")
    return raw


def create_app(config_file: Path | None = None) -> FastAPI:
    config_path = Path(config_file) if config_file is not None else default_config_path()
    app_token = secrets.token_urlsafe(32)
    previews = {}
    state = {"config": None, "repository": None, "ingestor": None, "monitor": None, "batches": None, "lock_context": None, "started": False}

    def activate(config: AppConfig, *, initializing: bool = False):
        old_config = state.get("config")
        same_root = old_config is not None and old_config.root_dir == config.root_dir
        if same_root:
            return
        if not initializing and (not config.root_dir.is_dir() or not config.db_path.is_file()):
            raise HTTPException(409, "Configured invoice directory or ledger is unavailable; choose the directory and preview setup")
        lock_context = state.get("lock_context") if same_root else ledger_lock(config)
        acquired = not same_root
        if acquired:
            try:
                lock_context.__enter__()
            except LedgerInUseError as error:
                raise HTTPException(409, "This invoice directory is already open in another instance.") from error
        if not initializing:
            try:
                directory_chain(config.root_dir)
                initialize_database(config.db_path)
            except Exception as error:
                if acquired:
                    lock_context.__exit__(None, None, None)
                raise HTTPException(409, f"Ledger validation failed: {error}") from error
        monitor = None
        try:
            repository = InvoiceRepository(config.db_path)
            ingestor = InvoiceIngestor(config, repository)
            monitor = DirectoryMonitor(ingestor, poll_interval=1)
            batches = BatchService(repository, config.root_dir, config.batches_dir)
            # Recovery is a startup-only operation and is protected by the per-ledger runtime lock.
            batches.reconcile()
            try:
                monitor.rescan()
            except OSError:
                pass
            monitor.start()
        except Exception:
            if monitor is not None:
                monitor.stop()
            if acquired:
                lock_context.__exit__(None, None, None)
            raise
        old_monitor = state.get("monitor")
        if old_monitor is not None and old_monitor is not monitor:
            old_monitor.stop()
        old_lock = state.get("lock_context")
        state.update(config=config, repository=repository, ingestor=ingestor, monitor=monitor, batches=batches, lock_context=lock_context, started=True)
        if old_lock is not None and old_lock is not lock_context:
            old_lock.__exit__(None, None, None)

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
                state["startup_error"] = "此发票目录已在另一个应用实例打开。请切换到现有窗口。" if in_use else "配置目录或台账不可用，请检查备份后重新选择目录。"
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
        if host not in {"127.0.0.1", "localhost", "::1", "testserver"}:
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
            rows = [row for row in rows if row.metadata.amount_cents is not None and row.metadata.amount_cents >= low_value]
        if high_value is not None:
            rows = [row for row in rows if row.metadata.amount_cents is not None and row.metadata.amount_cents <= high_value]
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
            value = row.metadata.invoice_number if sort == "invoice_number" else row.metadata.issue_date if sort == "issue_date" else row.metadata.seller if sort == "seller" else row.metadata.amount_cents if sort == "amount_cents" else row.state.value if sort == "state" else row.imported_at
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
        entry = previews.pop(preview_id, None)
        if entry is None:
            raise HTTPException(409, "Setup preview expired; preview again")
        root, preview = entry
        try:
            initialized = initialize_root(root, preview.candidates, preview=preview)
            activate(initialized.config, initializing=True)
            for relative in initialized.selected_files:
                state["ingestor"].ingest(initialized.config.root_dir / relative, "external")
            state["monitor"].rescan()
            initialized.config.save(config_path)
        except HTTPException:
            raise
        except Exception as error:
            raise HTTPException(422, f"Setup could not be completed safely: {error}") from error
        return {"configured": True, "root_dir": str(initialized.config.root_dir), "registered": len(initialized.selected_files)}

    @app.get("/api/invoices")
    async def invoices(request: Request):
        config = need_config()
        rows = filtered_rows(request, current_rows(request.query_params.get("state")))
        limit = min(max(int(request.query_params.get("limit", "250")), 1), 1000)
        offset = max(int(request.query_params.get("offset", "0")), 0)
        return {"items": [_invoice_json(row) for row in rows[offset:offset + limit]], "total": len(rows), "offset": offset, "limit": limit, "root_dir": str(config.root_dir)}

    @app.get("/api/invoices/{invoice_id}")
    async def invoice_detail(invoice_id: str):
        repository = state["repository"]
        if repository is None:
            raise HTTPException(409, "Setup is required")
        invoice = repository.get(invoice_id)
        if invoice is None:
            raise HTTPException(404, "Invoice not found")
        return {"invoice": _invoice_json(invoice)}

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

    @app.patch("/api/invoices/{invoice_id}")
    async def update_invoice(invoice_id: str, request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        body = await request.json()
        allowed = set(InvoiceMetadata.__dataclass_fields__)
        if not set(body).issubset(allowed):
            raise HTTPException(422, "Unsupported metadata field")
        try:
            result = state["ingestor"].confirm_metadata(invoice_id, InvoiceMetadata(**body))
        except KeyError as error:
            raise HTTPException(404, "Invoice not found") from error
        except (TypeError, ValueError) as error:
            raise HTTPException(422, str(error)) from error
        return {"invoice": _invoice_json(result)}

    @app.post("/api/uploads", status_code=201)
    async def upload(request: Request, file: UploadFile = File(...), x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        config = need_config()
        payload = bytearray()
        while chunk := await file.read(128 * 1024):
            payload.extend(chunk)
            if len(payload) > MAX_FILE_BYTES:
                raise HTTPException(413, "Upload exceeds 20 MiB")
        if not payload:
            raise HTTPException(422, "Empty upload")
        basename = PureWindowsPath(file.filename or "").name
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
        return {"invoice": _invoice_json(result.invoice), "created": result.created, "possible_duplicate_ids": list(result.possible_duplicate_ids)}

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
        return list(dict.fromkeys(ids))

    @app.post("/api/batches/preview")
    async def batch_preview(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        config = need_config()
        body = await request.json()
        ids = valid_ids(body.get("invoice_ids"))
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
            total += invoice.metadata.amount_cents or 0
            items.append(_invoice_json(invoice))
            sources.append({"invoice_id": invoice.id, "name": invoice.original_name, "page_count": pages, "requires_page_choice": pages > 1, "relative_path": invoice.relative_path.as_posix()})
        return {"items": items, "invoice_ids": ids, "sources": sources, "invoice_count": len(items), "page_count": sum(source["page_count"] for source in sources), "total_cents": total, "page_choices": ["all", "cancel"], "rotations": [0, 90, 180, 270]}

    @app.get("/api/batches")
    async def list_batches():
        config = need_config()
        with connect(config.db_path) as db:
            rows = db.execute("SELECT b.id,b.created_at,b.output_path,b.page_count,b.generated_at,b.invoice_count,b.total_cents,b.state,b.confirmed_at,group_concat(i.invoice_number,', ') AS invoice_numbers FROM batches b LEFT JOIN batch_items bi ON bi.batch_id=b.id LEFT JOIN invoices i ON i.id=bi.invoice_id GROUP BY b.id ORDER BY b.created_at DESC").fetchall()
        return {"items": [dict(row) for row in rows]}

    @app.post("/api/batches", status_code=201)
    async def generate_batch(request: Request, x_invoice_token: str | None = Header(default=None)):
        require_write(request, x_invoice_token)
        config = need_config()
        body = await request.json()
        ids = valid_ids(body.get("invoice_ids"))
        choices_by_id, rotations_by_id = body.get("page_choices", {}), body.get("page_rotations", {})
        if not isinstance(choices_by_id, dict) or not isinstance(rotations_by_id, dict) or not set(choices_by_id).issubset(ids) or not set(rotations_by_id).issubset(ids):
            raise HTTPException(422, "Page decisions must reference selected invoice IDs")
        page_choices, page_rotations = {}, {}
        for invoice_id in ids:
            invoice = state["repository"].get(invoice_id)
            if invoice is None:
                raise HTTPException(404, "Invoice not found")
            page_choices[str(config.root_dir / invoice.relative_path)] = choices_by_id.get(invoice_id)
            if invoice_id in rotations_by_id:
                rotation = rotations_by_id[invoice_id]
                if isinstance(rotation, bool) or rotation not in {0, 90, 180, 270}:
                    raise HTTPException(422, "Rotation must be 0, 90, 180, or 270 degrees")
                page_rotations[str(config.root_dir / invoice.relative_path)] = rotation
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
