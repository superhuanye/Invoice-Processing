"""Values exchanged with the invoice repository."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class InvoiceState(StrEnum):
    PENDING_REVIEW = "pending_review"
    REIMBURSABLE = "reimbursable"
    PENDING_REIMBURSEMENT = "pending_reimbursement"
    REIMBURSED = "reimbursed"


@dataclass(frozen=True, slots=True)
class InvoiceMetadata:
    invoice_number: str | None = None
    issue_date: str | None = None
    seller: str | None = None
    amount_cents: int | None = None
    tax_cents: int | None = None
    recognition_source: str | None = None
    notes: str | None = None


@dataclass(frozen=True, slots=True)
class Invoice:
    id: str
    original_name: str
    relative_path: Path
    sha256: str
    mime_type: str
    source: str
    imported_at: str
    state: InvoiceState
    created_at: str
    updated_at: str
    metadata: InvoiceMetadata = field(default_factory=InvoiceMetadata)


@dataclass(frozen=True, slots=True)
class RegistrationResult:
    invoice: Invoice
    created: bool
