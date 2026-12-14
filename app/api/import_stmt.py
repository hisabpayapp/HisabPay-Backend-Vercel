from typing import List, Optional
from io import BytesIO
from fastapi import APIRouter, HTTPException, Query, status, Depends, UploadFile, File
from app.models.schemas import (
    ContactCreate,
    ContactResponse,
    ImportPreviewResponse,
    ImportConfirmRequest,
    ImportConfirmResponse,
    TransactionCreate,
    TransactionSource,
    TransactionStatus
)
from app.services.contact_matcher import ContactMatcher
from app.services.data_store import db
from app.services.statement_parser import StatementParser
from app.api.deps import get_current_user

router = APIRouter(prefix="/import", tags=["Statement Import"])

_CONTENT_TYPE_EXT_MAP = {
    "text/csv": "csv",
    "text/comma-separated-values": "csv",
    "application/csv": "csv",
    "text/plain": "txt",
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-excel": "xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
}


@router.post("/preview", response_model=ImportPreviewResponse)
async def preview_statement(
    file: UploadFile = File(...),
    filename: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user)
):
    """
    Parse CSV/TXT, XLSX Excel, text-based PDF, or DOCX bank statements.
    Scanned/image-only PDFs require OCR and are rejected with a helpful message.
    """
    raw_name = (filename or file.filename or "").strip().lower()
    extension = raw_name.rsplit(".", 1)[-1] if "." in raw_name else ""
    if extension not in {"csv", "txt", "xlsx", "pdf", "docx"}:
        fallback_name = (file.filename or "").strip().lower()
        extension = fallback_name.rsplit(".", 1)[-1] if "." in fallback_name else ""
    if extension not in {"csv", "txt", "xlsx", "pdf", "docx"} and file.content_type:
        extension = _CONTENT_TYPE_EXT_MAP.get(file.content_type.split(";")[0].strip().lower(), "")

    if extension not in {"csv", "txt", "xlsx", "pdf", "docx"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Supported formats: CSV, TXT, XLSX, text-based PDF, and DOCX."
        )

    content_bytes = await file.read()
    if not content_bytes:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(content_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File is too large. Maximum size is 10 MB.")

    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    transactions = db.get_transactions(user_id)

    try:
        if extension == "pdf":
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(content_bytes))
            extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
            if not extracted.strip():
                raise HTTPException(
                    status_code=422,
                    detail="This PDF contains no selectable text. Scanned PDFs need OCR; please export a text-based statement or CSV."
                )
            preview = StatementParser.parse_statement_text(extracted, contacts, transactions)
        elif extension == "xlsx":
            preview = StatementParser.parse_xlsx_bytes(content_bytes, contacts, transactions)
        elif extension == "docx":
            from docx import Document
            document = Document(BytesIO(content_bytes))
            paragraphs = [p.text for p in document.paragraphs if p.text.strip()]
            table_lines = []
            for table in document.tables:
                for row in table.rows:
                    table_lines.append(",".join(cell.text.replace(",", " ") for cell in row.cells))
            extracted = "\n".join(paragraphs + table_lines)
            if not extracted.strip():
                raise HTTPException(status_code=422, detail="No readable text was found in this Word document.")
            preview = StatementParser.parse_statement_text(extracted, contacts, transactions)
        else:
            csv_text = content_bytes.decode("utf-8-sig", errors="replace")
            preview = StatementParser.parse_csv_content(csv_text, contacts, transactions)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not read this {extension.upper()} file: {str(exc)}")

    return preview


@router.post("/confirm", response_model=ImportConfirmResponse)
def confirm_import(
    payload: ImportConfirmRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Confirm and commit reviewed statement transactions into the user's ledger.
    Automatically adds newly detected statement counterparties to the app's contact list
    without creating duplicate contacts.
    """
    user_id = current_user["uid"]
    existing_contacts = db.get_contacts(user_id)
    contacts_by_id = {c.id: c for c in existing_contacts}
    contacts_by_name = {c.name.strip().lower(): c for c in existing_contacts if c.name}
    contacts_by_upi = {c.upi_id.strip().lower(): c for c in existing_contacts if c.upi_id}

    created_items = []
    auto_created_contacts: List[ContactResponse] = []

    for item in payload.transactions:
        resolved_contact = contacts_by_id.get(item.contact_id) if item.contact_id else None

        if not resolved_contact and item.upi_id:
            resolved_contact = contacts_by_upi.get(item.upi_id.strip().lower())

        candidate_name = (
            (item.contact_name or "").strip()
            or (ContactMatcher.extract_person_name(item.description or "") or "").strip()
        )
        if not resolved_contact and candidate_name:
            resolved_contact = contacts_by_name.get(candidate_name.lower())

        if not resolved_contact:
            if not candidate_name:
                candidate_name = "Bank Statement Entry"
                resolved_contact = contacts_by_name.get(candidate_name.lower())

            if not resolved_contact:
                detected_upi = item.upi_id or ContactMatcher.extract_upi_id(item.description or "")
                new_contact = db.create_contact(
                    user_id,
                    ContactCreate(
                        name=candidate_name[:80],
                        upi_id=detected_upi,
                        notes="Auto-added from bank/UPI statement import",
                        preferred_currency=item.currency or "INR",
                    ),
                )
                contacts_by_id[new_contact.id] = new_contact
                contacts_by_name[new_contact.name.strip().lower()] = new_contact
                if new_contact.upi_id:
                    contacts_by_upi[new_contact.upi_id.strip().lower()] = new_contact
                auto_created_contacts.append(new_contact)
                resolved_contact = new_contact

        created = db.create_transaction(user_id, TransactionCreate(
            contact_id=resolved_contact.id,
            amount=item.amount,
            currency=item.currency or "INR",
            direction=item.direction,
            classification=item.classification,
            payment_method=item.payment_method,
            reference_id=item.reference_id,
            transaction_date=item.transaction_date,
            description=item.description,
            category=item.category or "General",
            source=TransactionSource.STATEMENT_IMPORT,
            status=TransactionStatus.CONFIRMED,
            confidence=1.0
        ))
        created_items.append(created)

    return ImportConfirmResponse(
        imported_count=len(created_items),
        auto_created_contacts_count=len(auto_created_contacts),
        auto_created_contacts=auto_created_contacts,
        created_transactions=created_items
    )
