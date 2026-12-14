import io
import csv
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import List, Optional, Any
import pandas as pd
from app.models.schemas import (
    NormalizedImportTransaction,
    DetectedStatementContact,
    ImportPreviewResponse,
    TransactionDirection,
    PaymentMethod,
    ContactResponse,
    TransactionResponse,
    NotificationParseResponse,
    ScreenshotParseResponse,
    ReceiptScanResponse,
    ReceiptItem
)
from app.services.contact_matcher import ContactMatcher

class StatementParser:
    """
    Robust Bank & UPI Statement Parser with Duplicate Detection.
    Supports CSV and tabular exports from Indian banks (HDFC, SBI, ICICI, Axis, Paytm Bank, GPay).
    """

    DATE_FORMATS = [
        "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y",
        "%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%d-%b-%Y",
        "%d %B %Y", "%d-%B-%Y", "%m/%d/%Y", "%m-%d-%Y"
    ]

    @classmethod
    def parse_date(cls, date_str: str) -> Optional[datetime]:
        """Try parsing date strings with multiple standard formats."""
        cleaned = re.sub(r'[\r\n\t]', '', str(date_str)).strip()
        # Handle formats with timestamps like 2024-05-10 14:32:00
        cleaned = cleaned.split(' ')[0]
        for fmt in cls.DATE_FORMATS:
            try:
                return datetime.strptime(cleaned, fmt)
            except ValueError:
                continue
        return None

    @classmethod
    def clean_amount(cls, amt_str: Any) -> float:
        """Parse numerical amounts handling commas and currency symbols."""
        if pd.isna(amt_str):
            return 0.0
        cleaned = re.sub(r'[^\d.]', '', str(amt_str))
        try:
            return float(cleaned) if cleaned else 0.0
        except ValueError:
            return 0.0

    @classmethod
    def detect_category(cls, narration: str) -> str:
        """Infer transaction category from narration text."""
        n_lower = narration.lower()
        if any(w in n_lower for w in ["swiggy", "zomato", "restaurant", "cafe", "food", "dining", "pizza", "burger", "mcdonald"]):
            return "Food & Dining"
        if any(w in n_lower for w in ["blinkit", "zepto", "instamart", "bigbasket", "groceries", "supermarket", "mart"]):
            return "Groceries"
        if any(w in n_lower for w in ["uber", "ola", "irctc", "flight", "makemytrip", "fuel", "petrol", "diesel", "toll"]):
            return "Travel"
        if any(w in n_lower for w in ["rent", "electricity", "broadband", "wifi", "water", "utility", "maintenance", "gas"]):
            return "Rent & Utilities"
        if any(w in n_lower for w in ["amazon", "flipkart", "myntra", "ajio", "shopping", "retail"]):
            return "Shopping"
        if any(w in n_lower for w in ["loan", "udhar", "borrow", "lend"]):
            return "Personal Loan"
        return "General"

    @classmethod
    def detect_payment_method(cls, narration: str) -> PaymentMethod:
        """Infer payment application or mode from narration text."""
        n_lower = narration.lower()
        if "gpay" in n_lower or "google pay" in n_lower or "okhdfcbank" in n_lower or "okaxis" in n_lower:
            return PaymentMethod.GPAY
        if "phonepe" in n_lower or "@ybl" in n_lower or "@ibl" in n_lower:
            return PaymentMethod.PHONEPE
        if "paytm" in n_lower:
            return PaymentMethod.PAYTM
        if "bhim" in n_lower or "@upi" in n_lower:
            return PaymentMethod.BHIM
        if "neft" in n_lower or "rtgs" in n_lower or "imps" in n_lower or "transfer" in n_lower:
            return PaymentMethod.BANK_TRANSFER
        if "cash" in n_lower or "atm" in n_lower:
            return PaymentMethod.CASH
        return PaymentMethod.OTHER

    @classmethod
    def parse_statement_text(
        cls,
        text: str,
        contacts: List[ContactResponse],
        existing_transactions: List[TransactionResponse]
    ) -> ImportPreviewResponse:
        """
        Parse text extracted from tabular PDF/DOCX statements.
        Supports comma, tab, and repeated-space column separators.
        """
        cleaned = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        if not cleaned:
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        # PDFs often extract table rows as free text. Recover rows that begin with a date
        # and end with debit/credit numeric columns before trying generic separators.
        date_prefix = re.compile(
            r"^(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2})\s+(.*?)\s+([\d,]+(?:\.\d{1,2})?)(?:\s+([\d,]+(?:\.\d{1,2})?))?$"
        )
        recovered = []
        for line in cleaned.splitlines():
            match = date_prefix.match(line.strip())
            if not match:
                continue
            raw_date, narration, first_amount, second_amount = match.groups()
            first_amount = first_amount.replace(",", "")
            second_amount = (second_amount or "").replace(",", "")
            if second_amount:
                debit, credit = first_amount, second_amount
            elif re.search(r"\b(?:CR|CREDIT)\b", narration, re.IGNORECASE):
                debit, credit = "", first_amount
            else:
                debit, credit = first_amount, ""
            recovered.append([raw_date, narration.strip(), debit, credit])

        if recovered:
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["Date", "Narration", "Debit", "Credit"])
            writer.writerows(recovered)
            result = cls.parse_csv_content(output.getvalue(), contacts, existing_transactions)
            if result.valid_transactions:
                return result

        # Try common statement table separators, then feed normalized CSV to the shared parser.
        candidates = [",", "\t", r"\s{2,}"]
        for separator in candidates:
            try:
                frame = pd.read_csv(io.StringIO(cleaned), sep=separator, engine="python")
                if frame.shape[1] >= 3:
                    normalized_csv = frame.to_csv(index=False)
                    result = cls.parse_csv_content(normalized_csv, contacts, existing_transactions)
                    if result.valid_transactions:
                        return result
            except Exception:
                continue

        raise ValueError(
            "Could not identify a transaction table. Please use a statement with columns for date, description/narration, and debit/credit or amount."
        )

    @classmethod
    def _excel_col_to_index(cls, cell_ref: str) -> int:
        letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
        index = 0
        for ch in letters:
            index = index * 26 + (ord(ch) - ord("A") + 1)
        return max(0, index - 1)

    @classmethod
    def _extract_xlsx_rows_stdlib(cls, content_bytes: bytes) -> List[List[str]]:
        """Parse first non-empty worksheet from an XLSX zip archive without external dependencies."""
        with zipfile.ZipFile(io.BytesIO(content_bytes)) as archive:
            names = archive.namelist()
            shared_strings: List[str] = []
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                for si in root:
                    if si.tag.endswith("}si") or si.tag == "si":
                        text_parts = [
                            node.text or ""
                            for node in si.iter()
                            if node.tag.endswith("}t") or node.tag == "t"
                        ]
                        shared_strings.append("".join(text_parts))

            sheet_paths = sorted(
                n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )
            for sheet_path in sheet_paths:
                sheet_root = ET.fromstring(archive.read(sheet_path))
                rows: List[List[str]] = []
                for elem in sheet_root.iter():
                    if not (elem.tag.endswith("}row") or elem.tag == "row"):
                        continue
                    row_map: dict[int, str] = {}
                    max_col = -1
                    for cell in elem:
                        if not (cell.tag.endswith("}c") or cell.tag == "c"):
                            continue
                        ref = cell.attrib.get("r", "")
                        col_idx = cls._excel_col_to_index(ref) if ref else (max_col + 1)
                        cell_type = cell.attrib.get("t", "")
                        val_text = ""
                        for child in cell:
                            if child.tag.endswith("}v") or child.tag == "v":
                                val_text = child.text or ""
                            elif child.tag.endswith("}is") or child.tag == "is":
                                val_text = "".join(
                                    t.text or ""
                                    for t in child.iter()
                                    if t.tag.endswith("}t") or t.tag == "t"
                                )
                        if cell_type == "s" and val_text.isdigit():
                            idx = int(val_text)
                            val_text = shared_strings[idx] if idx < len(shared_strings) else ""
                        row_map[col_idx] = val_text.strip()
                        if col_idx > max_col:
                            max_col = col_idx
                    if max_col >= 0:
                        row_list = [row_map.get(i, "") for i in range(max_col + 1)]
                        if any(c.strip() for c in row_list):
                            rows.append(row_list)
                if rows:
                    return rows
        return []

    @classmethod
    def parse_xlsx_bytes(
        cls,
        content_bytes: bytes,
        contacts: List[ContactResponse],
        existing_transactions: List[TransactionResponse]
    ) -> ImportPreviewResponse:
        """Parse Excel (.xlsx) bank/UPI statement workbooks with header detection."""
        rows: List[List[str]] = []
        try:
            sheets = pd.read_excel(io.BytesIO(content_bytes), sheet_name=None, header=None)
            for _, frame in sheets.items():
                if not frame.empty:
                    rows = [
                        ["" if pd.isna(v) else str(v).strip() for v in row]
                        for row in frame.values.tolist()
                    ]
                    rows = [r for r in rows if any(c for c in r)]
                    if rows:
                        break
        except Exception:
            rows = []

        if not rows:
            rows = cls._extract_xlsx_rows_stdlib(content_bytes)

        if not rows:
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        header_idx = 0
        for idx, row in enumerate(rows[:20]):
            joined = " ".join(c.lower() for c in row if c)
            has_date = any(k in joined for k in ["date", "txn", "value"])
            has_money = any(k in joined for k in ["amount", "debit", "credit", "withdrawal", "deposit", "narration", "description"])
            if has_date and has_money:
                header_idx = idx
                break

        headers = rows[header_idx]
        date_col_indices = {i for i, h in enumerate(headers) if "date" in h.lower()}
        normalized_rows = [headers]
        for raw_row in rows[header_idx + 1:]:
            padded = raw_row + [""] * max(0, len(headers) - len(raw_row))
            cleaned_row: List[str] = []
            for col_i, cell_val in enumerate(padded[:len(headers)]):
                if col_i in date_col_indices and re.fullmatch(r"\d{5}(?:\.\d+)?", cell_val):
                    try:
                        serial_days = float(cell_val)
                        if 30000 <= serial_days <= 65000:
                            dt = datetime(1899, 12, 30) + timedelta(days=int(serial_days))
                            cell_val = dt.strftime("%Y-%m-%d")
                    except Exception:
                        pass
                cleaned_row.append(cell_val)
            if any(c.strip() for c in cleaned_row):
                normalized_rows.append(cleaned_row)

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerows(normalized_rows)
        return cls.parse_csv_content(output.getvalue(), contacts, existing_transactions)

    @classmethod
    def parse_csv_content(
        cls,
        csv_text: str,
        contacts: List[ContactResponse],
        existing_transactions: List[TransactionResponse]
    ) -> ImportPreviewResponse:
        """Parse uploaded statement CSV and return preview with duplicate detection."""
        try:
            # Read into pandas dataframe
            df = pd.read_csv(io.StringIO(csv_text))
        except Exception:
            # Fallback to standard csv reader if pandas fails
            lines = csv_text.strip().splitlines()
            reader = csv.reader(lines)
            rows = list(reader)
            if not rows:
                return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])
            headers = [h.strip() for h in rows[0]]
            df = pd.DataFrame(rows[1:], columns=headers)

        if df.empty:
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        # Normalize column names to lowercase
        col_map = {col: str(col).strip().lower() for col in df.columns}
        
        date_col = next((c for c, l in col_map.items() if any(k in l for k in ["date", "txn date", "value date"])), None)
        desc_col = next((c for c, l in col_map.items() if any(k in l for k in ["narration", "description", "particulars", "remarks", "details"])), None)
        debit_col = next((c for c, l in col_map.items() if any(k in l for k in ["debit", "withdrawal", "dr"])), None)
        credit_col = next((c for c, l in col_map.items() if any(k in l for k in ["credit", "deposit", "cr"])), None)
        amount_col = next((c for c, l in col_map.items() if "amount" in l and c != debit_col and c != credit_col), None)
        ref_col = next((c for c, l in col_map.items() if any(k in l for k in ["ref", "chq", "utr", "txn id", "reference"])), None)

        items: List[NormalizedImportTransaction] = []
        duplicates_count = 0

        for _, row in df.iterrows():
            # Date
            raw_date = str(row[date_col]) if date_col and not pd.isna(row[date_col]) else ""
            parsed_date = cls.parse_date(raw_date) if raw_date else None
            if not parsed_date:
                continue

            # Narration
            raw_desc = str(row[desc_col]).strip() if desc_col and not pd.isna(row[desc_col]) else "Bank Transaction"

            # Reference ID
            ref_id = None
            if ref_col and not pd.isna(row[ref_col]):
                ref_str = str(row[ref_col]).strip()
                if ref_str and ref_str != "nan":
                    ref_id = ref_str
            if not ref_id:
                # Try extracting UPI ref number (12 digits) from narration
                ref_match = re.search(r'\b\d{12}\b', raw_desc)
                if ref_match:
                    ref_id = ref_match.group(0)

            # Amount and Direction
            debit_amt = cls.clean_amount(row[debit_col]) if debit_col else 0.0
            credit_amt = cls.clean_amount(row[credit_col]) if credit_col else 0.0
            
            if debit_amt > 0:
                amount = debit_amt
                direction = TransactionDirection.OUTGOING
            elif credit_amt > 0:
                amount = credit_amt
                direction = TransactionDirection.INCOMING
            elif amount_col:
                raw_amt = cls.clean_amount(row[amount_col])
                # Check if there is a type column (DR/CR)
                type_col = next((c for c, l in col_map.items() if "type" in l), None)
                if type_col and str(row[type_col]).strip().upper() in ["CR", "CREDIT"]:
                    amount = raw_amt
                    direction = TransactionDirection.INCOMING
                else:
                    amount = raw_amt
                    direction = TransactionDirection.OUTGOING
            else:
                continue

            if amount <= 0:
                continue

            # Payment method inference
            method = cls.detect_payment_method(raw_desc)

            # Contact Matching & UPI extraction
            matched_id, suggested_name, confidence = ContactMatcher.match_contact(raw_desc, contacts)
            extracted_upi = ContactMatcher.extract_upi_id(raw_desc)

            # Duplicate Detection
            is_dup = False
            dup_reason = None
            for ex in existing_transactions:
                # Match by reference id
                if ref_id and ex.reference_id and str(ref_id) == str(ex.reference_id):
                    is_dup = True
                    dup_reason = f"Matches existing transaction reference {ref_id}"
                    break
                # Match by exact amount, direction, and same calendar date
                if ex.amount == amount and ex.direction == direction:
                    ex_date = ex.transaction_date.date() if isinstance(ex.transaction_date, datetime) else None
                    if ex_date and abs((ex_date - parsed_date.date()).days) <= 1:
                        # If description or contact also closely aligns
                        is_dup = True
                        dup_reason = f"Duplicate {amount} on {parsed_date.strftime('%Y-%m-%d')}"
                        break

            if is_dup:
                duplicates_count += 1

            items.append(NormalizedImportTransaction(
                raw_date=raw_date,
                parsed_date=parsed_date,
                raw_description=raw_desc,
                amount=round(amount, 2),
                direction=direction,
                reference_id=ref_id,
                payment_method=method,
                suggested_contact_name=suggested_name,
                matched_contact_id=matched_id,
                extracted_upi_id=extracted_upi,
                confidence=confidence,
                is_duplicate=is_dup,
                duplicate_reason=dup_reason,
                category=cls.detect_category(raw_desc)
            ))

        # Aggregate per-person detected summary across non-duplicate rows (fallback to all if all duplicates)
        contact_buckets: dict[str, dict[str, Any]] = {}
        total_incoming = 0.0
        total_outgoing = 0.0
        for item in items:
            if item.direction == TransactionDirection.INCOMING:
                total_incoming += item.amount
            else:
                total_outgoing += item.amount

            if item.is_duplicate:
                continue
            resolved_name = (item.suggested_contact_name or "").strip()
            if not resolved_name:
                continue
            bucket_key = f"id:{item.matched_contact_id}" if item.matched_contact_id else f"name:{resolved_name.lower()}"
            bucket = contact_buckets.setdefault(
                bucket_key,
                {
                    "name": resolved_name,
                    "upi_id": item.extracted_upi_id,
                    "matched_contact_id": item.matched_contact_id,
                    "is_new_contact": item.matched_contact_id is None,
                    "transaction_count": 0,
                    "total_sent": 0.0,
                    "total_received": 0.0,
                },
            )
            if not bucket["upi_id"] and item.extracted_upi_id:
                bucket["upi_id"] = item.extracted_upi_id
            bucket["transaction_count"] += 1
            if item.direction == TransactionDirection.INCOMING:
                bucket["total_received"] += item.amount
            else:
                bucket["total_sent"] += item.amount

        detected_contacts = [
            DetectedStatementContact(
                name=b["name"],
                upi_id=b["upi_id"],
                matched_contact_id=b["matched_contact_id"],
                is_new_contact=b["is_new_contact"],
                transaction_count=b["transaction_count"],
                total_sent=round(b["total_sent"], 2),
                total_received=round(b["total_received"], 2),
                total_amount=round(b["total_sent"] + b["total_received"], 2),
                net_amount=round(b["total_received"] - b["total_sent"], 2),
            )
            for b in sorted(
                contact_buckets.values(),
                key=lambda x: x["total_sent"] + x["total_received"],
                reverse=True,
            )
        ]

        return ImportPreviewResponse(
            total_rows_parsed=len(df),
            valid_transactions=len(items),
            duplicates_detected=duplicates_count,
            total_incoming=round(total_incoming, 2),
            total_outgoing=round(total_outgoing, 2),
            total_amount=round(total_incoming + total_outgoing, 2),
            detected_contacts=detected_contacts,
            items=items
        )

    @classmethod
    def parse_notification(
        cls,
        title: str,
        body: str,
        package_name: Optional[str],
        contacts: List[ContactResponse]
    ) -> NotificationParseResponse:
        """
        Parses Android payment notification text from Google Pay, PhonePe, Paytm, BHIM, or Banking apps.
        """
        full_text = f"{title} {body}".strip()
        t_lower = full_text.lower()

        # 1. Payment App detection
        if package_name:
            p_lower = package_name.lower()
            if "paisa" in p_lower or "google" in p_lower:
                method = PaymentMethod.GPAY
            elif "phonepe" in p_lower:
                method = PaymentMethod.PHONEPE
            elif "paytm" in p_lower:
                method = PaymentMethod.PAYTM
            elif "bhim" in p_lower:
                method = PaymentMethod.BHIM
            else:
                method = cls.detect_payment_method(full_text)
        else:
            method = cls.detect_payment_method(full_text)

        # 2. Amount detection
        amt_match = re.search(r'(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)', full_text, re.IGNORECASE)
        if not amt_match:
            amt_match = re.search(r'([\d,]+(?:\.\d{1,2})?)\s*(?:rs\.?|inr|₹)', full_text, re.IGNORECASE)
        
        amount = cls.clean_amount(amt_match.group(1)) if amt_match else 0.0

        # 3. Direction detection
        if any(w in t_lower for w in ["received", "credited", "got", "deposited", "refunded"]):
            direction = TransactionDirection.INCOMING
        else:
            direction = TransactionDirection.OUTGOING

        # 4. Reference / UTR detection
        ref_match = re.search(r'(?:upi\s*ref|rrn|utr|ref\s*no|txn\s*id|id)[:\s]*([0-9a-zA-Z]{8,18})', full_text, re.IGNORECASE)
        ref_id = ref_match.group(1) if ref_match else None

        # 5. Contact matching
        matched_id, suggested_name, confidence = ContactMatcher.match_contact(full_text, contacts)

        return NotificationParseResponse(
            amount=round(amount, 2),
            direction=direction,
            payment_method=method,
            reference_id=ref_id,
            sender_receiver=suggested_name,
            matched_contact_id=matched_id,
            suggested_contact_name=suggested_name,
            confidence=confidence,
            transaction_date=datetime.now(),
            raw_text=full_text,
            category=cls.detect_category(full_text)
        )

    @classmethod
    def parse_screenshot_ocr(
        cls,
        ocr_text: str,
        contacts: List[ContactResponse]
    ) -> ScreenshotParseResponse:
        """
        Parses OCR extracted text from payment confirmation screenshots.
        Identifies app, amount, direction, UTR, date, and contact.
        """
        text_lower = ocr_text.lower()
        method = cls.detect_payment_method(ocr_text)

        # Payment App Name
        app_name = "UPI Payment App"
        if method == PaymentMethod.GPAY or "google pay" in text_lower or "gpay" in text_lower:
            app_name = "Google Pay"
        elif method == PaymentMethod.PHONEPE or "phonepe" in text_lower:
            app_name = "PhonePe"
        elif method == PaymentMethod.PAYTM or "paytm" in text_lower:
            app_name = "Paytm"
        elif method == PaymentMethod.BHIM or "bhim" in text_lower:
            app_name = "BHIM"

        # Amount extraction
        amt_match = re.search(r'(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)', ocr_text, re.IGNORECASE)
        if not amt_match:
            # Look for isolated large numbers like 1,500.00 or 500
            amt_match = re.search(r'\b([\d,]{2,7}(?:\.\d{2})?)\b', ocr_text)
        amount = cls.clean_amount(amt_match.group(1)) if amt_match else 0.0

        # Direction extraction
        if any(w in text_lower for w in ["received from", "credited", "payment received"]):
            direction = TransactionDirection.INCOMING
        else:
            direction = TransactionDirection.OUTGOING

        # UTR / UPI Ref ID
        ref_match = re.search(r'(?:upi\s*transaction\s*id|utr|ref\s*no|google\s*transaction\s*id|transaction\s*id)[\s:]*([0-9A-Za-z]{8,22})', ocr_text, re.IGNORECASE)
        ref_id = ref_match.group(1) if ref_match else None

        # Date parsing
        date_match = re.search(r'(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{2,4}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})', ocr_text)
        parsed_dt = cls.parse_date(date_match.group(1)) if date_match else datetime.now()

        # Contact Matching
        matched_id, suggested_name, confidence = ContactMatcher.match_contact(ocr_text, contacts)

        return ScreenshotParseResponse(
            amount=round(amount, 2),
            direction=direction,
            payment_method=method,
            reference_id=ref_id,
            sender_or_receiver=suggested_name,
            transaction_date=parsed_dt,
            matched_contact_id=matched_id,
            suggested_contact_name=suggested_name,
            confidence=confidence,
            is_verified=False,
            payment_app=app_name
        )

    @classmethod
    def parse_receipt_ocr(cls, ocr_text: str) -> ReceiptScanResponse:
        """
        Parses restaurant, grocery, retail, or fuel bill OCR text into structured line items.
        """
        lines = [line.strip() for line in ocr_text.splitlines() if line.strip()]
        merchant_name = lines[0] if lines else "Retail Store"
        # If first line looks like receipt header, extract it
        for line in lines[:4]:
            if any(w in line.lower() for w in ["cafe", "restaurant", "hotel", "supermarket", "store", "foods", "bazaar", "mart", "petroleum"]):
                merchant_name = line
                break

        # Total amount
        total_match = re.search(r'(?:total|amount\s*payable|grand\s*total|net\s*amount)[\s:]*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)', ocr_text, re.IGNORECASE)
        if not total_match:
            total_match = re.search(r'(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)', ocr_text, re.IGNORECASE)
        total_amt = cls.clean_amount(total_match.group(1)) if total_match else 0.0

        # Tax amount
        tax_match = re.search(r'(?:tax|gst|cgst|sgst|vat)[\s:]*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)', ocr_text, re.IGNORECASE)
        tax_amt = cls.clean_amount(tax_match.group(1)) if tax_match else 0.0

        # Items extraction
        items: List[ReceiptItem] = []
        for line in lines:
            item_match = re.search(r'([a-zA-Z\s]{3,25})\s+(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{2})?)', line)
            if item_match:
                name = item_match.group(1).strip()
                price = cls.clean_amount(item_match.group(2))
                if price > 0 and price < (total_amt or 100000) and not any(k in name.lower() for k in ["total", "tax", "gst", "subtotal", "cash"]):
                    items.append(ReceiptItem(name=name, qty=1.0, price=price))

        if not items and total_amt > 0:
            items.append(ReceiptItem(name=merchant_name, qty=1.0, price=total_amt))

        # Date extraction
        date_match = re.search(r'(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})', ocr_text)
        parsed_dt = cls.parse_date(date_match.group(1)) if date_match else datetime.now()

        return ReceiptScanResponse(
            merchant_name=merchant_name,
            total_amount=round(total_amt, 2),
            tax_amount=round(tax_amt, 2),
            date=parsed_dt,
            category=cls.detect_category(ocr_text),
            items=items,
            raw_text=ocr_text
        )
