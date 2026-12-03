'''Import staged uploads and discover stable invoice files under the selected root.'''

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import logging
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread, current_thread
from time import monotonic
from typing import Literal

from .classify import folder_for_seller
from .config import AppConfig, SAMPLE_FILENAME
from .models import Invoice, InvoiceMetadata, RegistrationResult
from .paths import absolute_path, directory_chain, is_reparse_point
from .recognition import FORMATS, inspect_content
from .repository import InvoiceRepository


_LOG = logging.getLogger(__name__)
MAX_FILE_BYTES = 20 * 1024 * 1024
_CHUNK_SIZE = 128 * 1024
_TEMP_FOLDERS = {'temp', 'tmp', '.temp', '.tmp', '.upload-staging', '临时'}
Source = Literal['upload', 'external']
_Fingerprint = tuple[int, int, int, int, int]
_FileStamp = tuple[tuple[tuple[int, int], ...], _Fingerprint]


@dataclass(frozen=True, slots=True)
class IngestResult:
    invoice: Invoice
    created: bool
    possible_duplicate_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LedgerChange:
    action: Literal['registered', 'metadata_confirmed']
    invoice_id: str


@dataclass(frozen=True, slots=True)
class ScanIssue:
    relative_path: Path
    message: str


@dataclass(frozen=True, slots=True)
class ScanResult:
    registrations: tuple[IngestResult, ...]
    waiting: tuple[Path, ...]
    issues: tuple[ScanIssue, ...]


class _FileChanged(OSError):
    pass


def _fingerprint(entry: os.stat_result) -> _Fingerprint:
    return entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns


def _check_components(path: Path) -> None:
    # Reject Windows aliases (including ADS and trimmed names), even in tests on POSIX.
    windows_path = PureWindowsPath(path)
    for part in windows_path.parts[bool(windows_path.anchor):]:
        reserved = (ntpath.isreserved(part) if hasattr(ntpath, 'isreserved')
                    else PureWindowsPath(part).is_reserved())
        if ':' in part or part.endswith((' ', '.')) or reserved:
            raise ValueError('Ambiguous file path component')


def _upload_names(name: str):
    '''Prefer the original filename; disambiguate collisions with a second-precision stamp.'''
    yield name
    stem, suffix = Path(name).stem, Path(name).suffix
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    yield f'{stem}-{stamp}{suffix}'
    index = 2
    while True:
        yield f'{stem}-{stamp}-{index}{suffix}'
        index += 1


def _file_stamp(path: Path) -> _FileStamp:
    chain = directory_chain(path.parent)
    entry = path.lstat()
    if not stat.S_ISREG(entry.st_mode) or is_reparse_point(entry):
        raise ValueError('Invoice source must be a regular file, not a link')
    return chain, _fingerprint(entry)


class InvoiceIngestor:
    def __init__(
        self, config: AppConfig, repository: InvoiceRepository, *,
        on_change: Callable[[LedgerChange], None] | None = None,
        max_bytes: int = MAX_FILE_BYTES, settle_seconds: float = 2,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if max_bytes < 1 or settle_seconds < 0:
            raise ValueError('Invalid size or stability limit')
        self.config = AppConfig(absolute_path(config.root_dir))
        if absolute_path(repository.db_path) != self.config.db_path:
            raise ValueError('Repository must belong to the selected root')
        self.repository = repository
        self._on_change = on_change
        self._max_bytes = max_bytes
        self._settle_seconds = settle_seconds
        self._clock = clock
        self._scan_lock = Lock()
        self._register_lock = Lock()
        self._observed: dict[Path, tuple[_FileStamp, float]] = {}
        self._processed: dict[Path, _FileStamp] = {}

    def _notify(self, action, invoice_id):
        if self._on_change is not None:
            try:
                self._on_change(LedgerChange(action, invoice_id))
            except Exception:
                _LOG.exception('Invoice ledger change callback failed')

    def possible_duplicates(self, invoice: Invoice) -> tuple[str, ...]:
        number = invoice.metadata.invoice_number
        if not number or not number.strip():
            return ()
        return tuple(other.id for other in self.repository.list()
                     if other.id != invoice.id and other.metadata.invoice_number
                     and other.metadata.invoice_number.strip().casefold() == number.strip().casefold())

    def confirm_metadata(self, invoice_id: str, metadata: InvoiceMetadata) -> Invoice:
        invoice = self.repository.confirm_metadata(invoice_id, metadata)
        self._notify('metadata_confirmed', invoice.id)
        return invoice

    def _ignored_directory(self, name: str) -> bool:
        return name.casefold() in _TEMP_FOLDERS | {
            self.config.batches_dir.name.casefold(), self.config.data_dir.name.casefold(),
        }

    def ingest(
        self, path: str | Path, source: Source, *, original_name: str | None = None,
    ) -> IngestResult:
        '''Upload takes a server-owned staging path, never a client-supplied path.

        External takes a root-relative or absolute in-root path. The monitor
        waits for stability before calling this shared registration path.
        '''
        result = self._ingest(Path(path), source, original_name=original_name)
        if result.created:
            self._notify('registered', result.invoice.id)
        return result

    def _ingest(
        self, path: Path, source: Source, *, original_name: str | None = None,
        expected_stamp: _FileStamp | None = None,
    ) -> IngestResult:
        root = self.config.root_dir
        if source == 'external':
            path = absolute_path(root / path)
            relative = path.relative_to(root)
            if (not relative.parts or original_name is not None
                    or path.name.casefold() == SAMPLE_FILENAME.casefold()
                    or any(self._ignored_directory(part) for part in relative.parts[:-1])):
                raise ValueError('External source is excluded from ingestion')
        elif source == 'upload':
            if not path.is_absolute():
                raise ValueError('Upload requires an absolute server staging path')
            path = absolute_path(path)
            relative = None
        else:
            raise ValueError('Unknown invoice source')
        _check_components(path)
        name = path.name if original_name is None else original_name
        if not name or PureWindowsPath(name).name != name:
            raise ValueError('Original name must be a file name, not a path')
        _check_components(Path(name))
        suffix = Path(name).suffix.lower()
        if suffix not in FORMATS:
            raise ValueError('Unsupported invoice extension')

        before = _file_stamp(path)
        if expected_stamp is not None and before != expected_stamp:
            raise _FileChanged('Invoice changed after the stability check')
        digest = sha256()
        payload = bytearray()
        with path.open('rb') as file:
            opened = _fingerprint(os.fstat(file.fileno()))
            # Windows path and descriptor stat can give different meanings to ctime.
            if opened[:4] != before[1][:4] or _file_stamp(path) != before:
                raise _FileChanged('Invoice changed before it could be read')
            while chunk := file.read(min(_CHUNK_SIZE, self._max_bytes - len(payload) + 1)):
                if len(payload) + len(chunk) > self._max_bytes:
                    raise ValueError('Invoice exceeds the file size limit')
                digest.update(chunk)
                payload.extend(chunk)
            if _fingerprint(os.fstat(file.fileno())) != opened:
                raise _FileChanged('Invoice changed while it was being read')
        mime, metadata = inspect_content(suffix, payload)
        # Do not let this monitor claim a just-published upload as an external file.
        with self._register_lock:
            if _file_stamp(path) != before:
                raise _FileChanged('Invoice changed while it was being read')
            if relative is None:
                result = self._publish_upload(name, payload, digest.hexdigest(), mime, metadata)
            else:
                result = self.repository.register_file(original_name=name, relative_path=relative,
                    sha256=digest.hexdigest(), mime_type=mime, source=source, metadata=metadata)
                if not result.created and result.invoice.relative_path != relative:
                    current = self.config.root_dir / result.invoice.relative_path
                    if not current.is_file():
                        # The registered original was moved or renamed inside the root;
                        # keep tracking it at its new location instead of reporting it missing.
                        result = RegistrationResult(
                            self.repository.relocate(result.invoice.id, relative), False)
        return IngestResult(result.invoice, result.created, self.possible_duplicates(result.invoice))

    @staticmethod
    def _file_digest(path: Path) -> str:
        digest = sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(_CHUNK_SIZE), b''):
                digest.update(chunk)
        return digest.hexdigest()

    def _publish_upload(
        self, name: str, payload: bytearray, digest: str, mime: str,
        metadata: InvoiceMetadata,
    ) -> RegistrationResult:
        originals = self.config.originals_dir
        folder = folder_for_seller(metadata.seller, self.config.data_dir)
        destination_root = originals
        if folder and folder.casefold() not in {
            self.config.data_dir.name.casefold(), self.config.batches_dir.name.casefold(),
        }:
            destination_root = self.config.root_dir / folder
        destination_root.mkdir(parents=True, exist_ok=True)
        original_chain = directory_chain(destination_root)
        if len(original_chain) != len(destination_root.parents) + 1:
            raise FileNotFoundError(destination_root)
        stage = self.config.data_dir / '.upload-staging'
        directory_chain(stage)
        stage.mkdir(exist_ok=True)
        stage_chain = directory_chain(stage)
        with NamedTemporaryFile(dir=stage, suffix='.part', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                if directory_chain(destination_root) != original_chain or directory_chain(stage) != stage_chain:
                    raise _FileChanged('Upload directories changed during intake')
                for candidate in _upload_names(name):
                    destination = destination_root / candidate
                    try:
                        # Same-volume publication: atomic and never replaces a destination.
                        os.link(temporary, destination)
                        break
                    except FileExistsError:
                        continue
                relative = destination.relative_to(self.config.root_dir)
                try:
                    result = self.repository.register_file(original_name=name, relative_path=relative,
                        sha256=digest, mime_type=mime, source='upload', metadata=metadata)
                except Exception:
                    destination.unlink(missing_ok=True)
                    raise
                if not result.created:
                    existing = result.invoice
                    current = self.config.root_dir / existing.relative_path
                    try:
                        intact = current.is_file() and self._file_digest(current) == digest
                    except OSError:
                        intact = False
                    if intact or existing.relative_path == relative:
                        destination.unlink(missing_ok=True)
                    else:
                        # The ledger lost its original (moved or deleted); adopt this copy.
                        updated = self.repository.relocate(existing.id, relative)
                        return RegistrationResult(updated, False)
                return result
            finally:
                stream.close()
                if directory_chain(stage) == stage_chain:
                    temporary.unlink(missing_ok=True)

    def rescan(self) -> ScanResult:
        '''Inspect the root once; unsettled files stay queued for the next pass.'''
        registrations, waiting, issues = [], [], []
        with self._scan_lock:
            root = self.config.root_dir
            chain = directory_chain(root)
            if len(chain) != len(root.parents) + 1:
                raise FileNotFoundError(root)
            seen = set()

            def scan_error(error):
                if error.filename is None or Path(error.filename) == root:
                    raise error
                issues.append(ScanIssue(Path(error.filename).relative_to(root), str(error)))

            for location, children, files in os.walk(root, onerror=scan_error):
                folder = Path(location)
                try:
                    directory_chain(folder)
                except (OSError, ValueError) as error:
                    children.clear()
                    if folder == root:
                        raise
                    issues.append(ScanIssue(folder.relative_to(root), str(error)))
                    continue
                allowed = []
                for child in sorted(children):
                    if self._ignored_directory(child):
                        continue
                    try:
                        if not is_reparse_point((folder / child).lstat()):
                            allowed.append(child)
                    except OSError as error:
                        issues.append(ScanIssue((folder / child).relative_to(root), str(error)))
                children[:] = allowed
                for name in sorted(files):
                    path = folder / name
                    if path.suffix.lower() not in FORMATS or name.casefold() == SAMPLE_FILENAME.casefold():
                        continue
                    relative = path.relative_to(root)
                    seen.add(relative)
                    try:
                        stamp = _file_stamp(path)
                        now = self._clock()
                        previous, since = self._observed.get(relative, (None, now))
                        if previous != stamp:
                            since = now
                            self._observed[relative] = stamp, since
                        if self._processed.get(relative) == stamp:
                            continue
                        if now - since < self._settle_seconds:
                            waiting.append(relative)
                            continue
                        registrations.append(self._ingest(path, 'external', expected_stamp=stamp))
                        self._processed[relative] = stamp
                    except (_FileChanged, FileNotFoundError):
                        self._observed.pop(relative, None)
                        waiting.append(relative)
                    except (OSError, ValueError) as error:
                        issues.append(ScanIssue(relative, str(error)))
            for invoice in self.repository.list():
                relative = invoice.relative_path
                if relative in seen:
                    continue
                try:
                    _file_stamp(root / relative)
                except FileNotFoundError:
                    issues.append(ScanIssue(relative, 'Registered original is missing'))
                except (OSError, ValueError) as error:
                    issues.append(ScanIssue(relative, str(error)))
            for cache in (self._observed, self._processed):
                for relative in cache.keys() - seen:
                    del cache[relative]
        for result in registrations:
            if result.created:
                self._notify('registered', result.invoice.id)
        return ScanResult(tuple(registrations), tuple(waiting), tuple(issues))


@dataclass(frozen=True, slots=True)
class MonitorHealth:
    running: bool
    last_scan_at: datetime | None
    last_error: str | None
    issue_count: int


class DirectoryMonitor:
    '''Poll locally, scanning on startup and reconciling files missed while stopped.'''

    def __init__(self, ingestor: InvoiceIngestor, *, poll_interval: float = 1) -> None:
        if poll_interval <= 0:
            raise ValueError('Polling interval must be positive')
        self.ingestor = ingestor
        self._interval = poll_interval
        self._stop = Event()
        self._lock = Lock()
        self._thread: Thread | None = None
        self._last_scan_at: datetime | None = None
        self._last_error: str | None = None
        self._issue_count = 0

    @property
    def health(self) -> MonitorHealth:
        with self._lock:
            return MonitorHealth(bool(self._thread and self._thread.is_alive()),
                                 self._last_scan_at, self._last_error, self._issue_count)

    def rescan(self) -> ScanResult:
        try:
            result = self.ingestor.rescan()
        except Exception as error:
            with self._lock:
                self._last_error = str(error)
            raise
        with self._lock:
            self._last_scan_at = datetime.now(UTC)
            self._last_error = None
            self._issue_count = len(result.issues)
        return result

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = Thread(target=self._poll, name='invoice-directory-monitor', daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not current_thread():
            thread.join()

    def _poll(self) -> None:
        while not self._stop.is_set():
            try:
                self.rescan()
            except Exception:
                _LOG.debug('Invoice directory scan failed', exc_info=True)
            self._stop.wait(self._interval)
