import csv
from html.parser import HTMLParser
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Any, Tuple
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
        "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S",
        "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M",
        "%d/%m/%Y %I:%M %p", "%d-%m-%Y %I:%M %p",
        "%d %b %Y %H:%M:%S", "%d %b %Y %H:%M", "%d %b %Y %I:%M %p",
        "%b %d %Y %I:%M %p", "%b %d %Y %H:%M",
        "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y",
        "%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%d-%b-%Y",
        "%d %b %y", "%d-%b-%y", "%b %d %Y", "%B %d %Y",
        "%d %B %Y", "%d-%B-%Y", "%m/%d/%Y", "%m-%d-%Y",
        "%d.%m.%Y", "%d.%m.%y",
    ]

    _DATE_TOKEN_RE = re.compile(
        r"^("
        r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"
        r"|\d{4}[/-]\d{1,2}[/-]\d{1,2}"
        r"|\d{1,2}[\s\-][A-Za-z]{3,9}[\s\-,]+\d{2,4}"
        r"|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{2,4}"
        r"|\d{1,2}\.\d{1,2}\.\d{2,4}"
        r")"
    )
    _TRAIL_TIME_RE = re.compile(
        r"(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:\s*[APap][Mm])?(?:\s*(?:IST|UTC|GMT|[+-]\d{2}:?\d{2}|Z))?)$"
    )
    _BALANCE_HEADER_WORDS = ("balance", "bal", "closing", "opening", "avl", "available")

    @staticmethod
    def _to_utc_dt(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @classmethod
    def parse_date(cls, date_str: Any) -> Optional[datetime]:
        """Parse bank/UPI date strings with timestamps, month names, or Excel serial numbers."""
        if date_str is None:
            return None
        if isinstance(date_str, datetime):
            return cls._to_utc_dt(date_str)
        if hasattr(date_str, "to_pydatetime"):
            try:
                return cls._to_utc_dt(date_str.to_pydatetime())
            except Exception:
                pass

        cleaned = re.sub(r"[\r\n\t]+", " ", str(date_str)).strip()
        if not cleaned or cleaned.lower() in {"nan", "nat", "none", "null", "-"}:
            return None

        # Handle Excel numeric serial date
        if re.fullmatch(r"\d{5}(?:\.\d+)?", cleaned):
            try:
                serial = float(cleaned)
                if 30000 <= serial <= 65000:
                    return cls._to_utc_dt(datetime(1899, 12, 30) + timedelta(days=int(serial)))
            except Exception:
                pass

        # Strip optional weekday prefix ("Mon, 14 Dec 2026") and normalize commas ("Dec 14, 2026")
        cleaned = re.sub(r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+", "", cleaned, flags=re.IGNORECASE)
        normalized = re.sub(r"\s+", " ", cleaned.replace(",", " ")).strip()
        normalized_no_tz = re.sub(r"\s+(?:IST|UTC|GMT)$", "", normalized, flags=re.IGNORECASE).strip()

        # Try ISO-8601 first
        if re.match(r"^\d{4}-\d{2}-\d{2}(?:[T\s].*)?$", cleaned):
            try:
                return cls._to_utc_dt(datetime.fromisoformat(cleaned.replace("Z", "+00:00")))
            except ValueError:
                pass

        candidates = [normalized, normalized_no_tz]
        stripped_time = cls._TRAIL_TIME_RE.sub("", normalized_no_tz).strip()
        if stripped_time and stripped_time not in candidates:
            candidates.append(stripped_time)

        for candidate in candidates:
            for fmt in cls.DATE_FORMATS:
                try:
                    return cls._to_utc_dt(datetime.strptime(candidate, fmt))
                except ValueError:
                    continue
        return None

    @classmethod
    def _extract_amount_and_sign(cls, val: Any) -> Tuple[float, Optional[TransactionDirection]]:
        """Extract positive numeric amount and optional Cr/Dr/sign direction."""
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return 0.0, None
        raw = str(val).strip()
        if not raw or raw.lower() in {"nan", "none", "null", "-", "--", "nil"}:
            return 0.0, None

        explicit_dir: Optional[TransactionDirection] = None
        if re.search(r"(?:^|\b)(?:CR|CREDIT)(?:\b|$)", raw, re.IGNORECASE) or raw.startswith("+"):
            explicit_dir = TransactionDirection.INCOMING
        elif (
            re.search(r"(?:^|\b)(?:DR|DEBIT)(?:\b|$)", raw, re.IGNORECASE)
            or raw.startswith("-")
            or (raw.startswith("(") and raw.endswith(")"))
        ):
            explicit_dir = TransactionDirection.OUTGOING

        match = re.search(r"(\d[\d,]*(?:\.\d{1,2})?|\.\d{1,2})", raw)
        if not match:
            return 0.0, explicit_dir
        try:
            amt = float(match.group(1).replace(",", ""))
            return (amt if amt > 0 else 0.0), explicit_dir
        except ValueError:
            return 0.0, explicit_dir

    @classmethod
    def clean_amount(cls, amt_str: Any) -> float:
        """Parse numerical amounts handling commas and currency symbols."""
        amt, _ = cls._extract_amount_and_sign(amt_str)
        return amt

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
    def _parse_upi_card_blocks(
        cls,
        lines: List[str],
        contacts: List[ContactResponse],
        existing_transactions: List[TransactionResponse],
    ) -> Optional[ImportPreviewResponse]:
        """Extract transactions from vertical/card-style UPI PDFs (PhonePe, GPay, Paytm)."""
        records: List[List[str]] = []
        current_date: Optional[str] = None
        i = 0
        while i < len(lines):
            line = lines[i]
            m_date = cls._DATE_TOKEN_RE.match(line)
            if m_date and cls.parse_date(m_date.group(1)):
                current_date = m_date.group(1)
                window_lines = [line]
                j = i + 1
                while j < len(lines) and j < i + 6:
                    nxt = lines[j]
                    nxt_date = cls._DATE_TOKEN_RE.match(nxt)
                    if nxt_date and cls.parse_date(nxt_date.group(1)):
                        break
                    window_lines.append(nxt)
                    j += 1
                block_text = " ".join(window_lines)
                amt_match = re.search(
                    r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)",
                    block_text,
                    re.IGNORECASE,
                )
                if not amt_match:
                    amt_match = re.search(
                        r"([\d,]+(?:\.\d{1,2})?)\s*(?:₹|rs\.?|inr)",
                        block_text,
                        re.IGNORECASE,
                    )
                if amt_match:
                    amt_val = amt_match.group(1).replace(",", "")
                    is_credit = bool(
                        re.search(
                            r"\b(credit|credited|received|refund|deposit|cr)\b",
                            block_text,
                            re.IGNORECASE,
                        )
                    )
                    narration = re.sub(cls._DATE_TOKEN_RE, "", block_text).strip()
                    narration = re.sub(r"(?:₹|rs\.?|inr)\s*[\d,]+(?:\.\d{1,2})?", "", narration, flags=re.IGNORECASE).strip()
                    records.append([
                        current_date,
                        narration or "UPI Transaction",
                        "" if is_credit else amt_val,
                        amt_val if is_credit else "",
                    ])
                    i = j
                    continue
            i += 1

        if not records:
            return None
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Date", "Narration", "Debit", "Credit"])
        writer.writerows(records)
        result = cls.parse_csv_content(output.getvalue(), contacts, existing_transactions)
        return result if result.valid_transactions else None

    @classmethod
    def parse_statement_text(
        cls,
        text: str,
        contacts: List[ContactResponse],
        existing_transactions: List[TransactionResponse]
    ) -> ImportPreviewResponse:
        """
        Parse text extracted from tabular or card-layout PDF/DOCX/TXT statements.
        Supports delimited tables, single/multi-line dated rows, and UPI app exports.
        """
        raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
        cleaned = "\n".join(raw_lines)
        if not cleaned:
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        # 1. If the extracted text is already CSV/TSV/pipe-delimited, parse directly first
        for sep in [",", "\t", "|", ";"]:
            if any(line.count(sep) >= 2 for line in raw_lines[:25]):
                try:
                    result = cls.parse_csv_content(cleaned, contacts, existing_transactions, delimiter=sep)
                    if result.valid_transactions:
                        return result
                except Exception:
                    pass

        # 2. Stitch multi-line PDF bank rows anchored by leading dates
        stitched_rows: List[str] = []
        for line in raw_lines:
            if cls._DATE_TOKEN_RE.match(line):
                stitched_rows.append(line)
            elif stitched_rows and not re.match(r"^(?:page\s+\d+|statement\s+of|opening\s+balance|closing\s+balance)", line, re.IGNORECASE):
                stitched_rows[-1] = f"{stitched_rows[-1]} {line}"

        recovered = []
        num_pattern = re.compile(
            r"(?:₹|rs\.?|inr)?\s*\(?([\d,]+(?:\.\d{1,2})?)\)?(?:\s*(CR|DR))?",
            re.IGNORECASE,
        )
        for line in stitched_rows:
            m_date = cls._DATE_TOKEN_RE.match(line)
            if not m_date:
                continue
            raw_date = m_date.group(1)
            if not cls.parse_date(raw_date):
                continue
            rest = line[len(raw_date):].strip()
            # Strip trailing second value date if row starts with two dates (e.g. HDFC Txn Date + Value Date)
            m_val_date = cls._DATE_TOKEN_RE.match(rest)
            if m_val_date and cls.parse_date(m_val_date.group(1)):
                rest = rest[len(m_val_date.group(1)):].strip()

            # Look for trailing numeric columns at the end of the line
            tail_match = re.search(
                r"((?:(?:₹|rs\.?|inr)?\s*\(?[\d,]+(?:\.\d{1,2})?\)?(?:\s*(?:CR|DR))?)(?:\s+(?:₹|rs\.?|inr)?\s*\(?[\d,]+(?:\.\d{1,2})?\)?(?:\s*(?:CR|DR))?){0,2})\s*$",
                rest,
                re.IGNORECASE,
            )
            if not tail_match:
                continue
            tail_str = tail_match.group(1).strip()
            narration = rest[:tail_match.start()].strip()
            nums = num_pattern.findall(tail_str)
            amt_tokens = [
                (float(n.replace(",", "")), n.replace(",", ""), (tag or "").upper())
                for n, tag in nums
                if len(n.replace(",", "").split(".")[0]) <= 8 or "." in n
            ]
            if not any(v > 0 for v, _, _ in amt_tokens):
                curr_match = re.search(
                    r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)",
                    rest,
                    re.IGNORECASE,
                )
                if not curr_match:
                    continue
                curr_val = curr_match.group(1).replace(",", "")
                amt_tokens = [(float(curr_val), curr_val, "")]

            debit, credit = "", ""
            if len(amt_tokens) >= 3:
                # Typically [Debit, Credit, Balance]
                d_num, d_str, _ = amt_tokens[0]
                c_num, c_str, _ = amt_tokens[1]
                debit = d_str if d_num > 0 else ""
                credit = c_str if c_num > 0 else ""
                if not debit and not credit:
                    continue
            elif len(amt_tokens) == 2:
                f_num, first_val, first_tag = amt_tokens[0]
                s_num, second_val, second_tag = amt_tokens[1]
                if f_num <= 0 and s_num > 0:
                    credit = second_val
                elif s_num <= 0 and f_num > 0:
                    debit = first_val
                else:
                    is_balance_layout = bool(
                        first_tag
                        or second_tag
                        or re.search(r"\b(?:bal|closing|opening|dr|cr|credited|debited|paid|received|upi)\b", narration, re.IGNORECASE)
                    )
                    if is_balance_layout:
                        if first_tag == "CR" or (
                            not first_tag
                            and re.search(r"\b(?:cr|credit|credited|received|refund|deposit)\b", narration, re.IGNORECASE)
                        ):
                            credit = first_val
                        else:
                            debit = first_val
                    else:
                        debit, credit = first_val, second_val
            else:
                f_num, first_val, first_tag = amt_tokens[0]
                if f_num <= 0:
                    continue
                if first_tag == "CR" or re.search(r"\b(?:cr|credit|credited|received|refund|deposit)\b", narration, re.IGNORECASE):
                    credit = first_val
                else:
                    debit = first_val

            recovered.append([raw_date, narration or "Bank Statement Entry", debit, credit])

        if recovered:
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["Date", "Narration", "Debit", "Credit"])
            writer.writerows(recovered)
            result = cls.parse_csv_content(output.getvalue(), contacts, existing_transactions)
            if result.valid_transactions:
                return result

        # 3. Try vertical/card-style UPI PDF layout (PhonePe / GPay / Paytm)
        card_res = cls._parse_upi_card_blocks(raw_lines, contacts, existing_transactions)
        if card_res:
            return card_res

        # 4. Try repeated-whitespace column tables
        try:
            frame = pd.read_csv(io.StringIO(cleaned), sep=r"\s{2,}", engine="python")
            if frame.shape[1] >= 3:
                result = cls.parse_csv_content(frame.to_csv(index=False), contacts, existing_transactions)
                if result.valid_transactions:
                    return result
        except Exception:
            pass

        raise ValueError(
            "No recognizable transactions were found in this statement. Please upload a statement with Date, Description, and Amount or Debit/Credit columns."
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
    def _extract_html_table_rows(cls, content_bytes: bytes) -> List[List[str]]:
        """Parse Indian bank .xls HTML table exports using stdlib html.parser."""
        text = content_bytes.decode("utf-8", errors="replace")
        if "<table" not in text.lower() and "<tr" not in text.lower():
            return []

        class _TableParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.rows: List[List[str]] = []
                self._in_row = False
                self._in_cell = False
                self._cur_row: List[str] = []
                self._cur_cell: List[str] = []

            def handle_starttag(self, tag, attrs):
                t = tag.lower()
                if t == "tr":
                    self._in_row = True
                    self._cur_row = []
                elif t in {"td", "th"} and self._in_row:
                    self._in_cell = True
                    self._cur_cell = []

            def handle_endtag(self, tag):
                t = tag.lower()
                if t in {"td", "th"} and self._in_cell:
                    self._in_cell = False
                    cell_text = re.sub(r"\s+", " ", "".join(self._cur_cell)).strip()
                    self._cur_row.append(cell_text)
                elif t == "tr" and self._in_row:
                    self._in_row = False
                    if any(c.strip() for c in self._cur_row):
                        self.rows.append(self._cur_row)

            def handle_data(self, data):
                if self._in_cell:
                    self._cur_cell.append(data)

        parser = _TableParser()
        parser.feed(text)
        return parser.rows

    @classmethod
    def parse_xlsx_bytes(
        cls,
        content_bytes: bytes,
        contacts: List[ContactResponse],
        existing_transactions: List[TransactionResponse]
    ) -> ImportPreviewResponse:
        """Parse Excel (.xlsx / .xls) bank/UPI statement workbooks with header detection."""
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
            try:
                rows = cls._extract_xlsx_rows_stdlib(content_bytes)
            except Exception:
                rows = []

        if not rows:
            rows = cls._extract_html_table_rows(content_bytes)

        if not rows:
            # Some bank ".xls" exports are plain CSV/TSV text files.
            decoded = content_bytes.decode("utf-8-sig", errors="replace")
            if any(sep in decoded for sep in ["\t", ",", ";", "|"]):
                return cls.parse_csv_content(decoded, contacts, existing_transactions)
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        header_idx = cls._find_header_row_idx(rows)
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
    def _find_header_row_idx(cls, rows: List[List[str]]) -> int:
        for idx, row in enumerate(rows[:60]):
            joined = " ".join(c.lower() for c in row if c)
            has_date = bool(re.search(r"\b(date|txn\s*date|tran\s*date|value\s*dt|timestamp|paid\s*on|posting)\b", joined))
            has_money = bool(re.search(
                r"\b(amount|amt|debit|credit|withdrawal|withdrawals|deposit|deposits|dr|cr|narration|description|particulars|remarks|details|activity|paid|received)\b",
                joined,
            ))
            if has_date and has_money:
                return idx
        return 0

    @classmethod
    def _detect_delimiter(cls, lines: List[str]) -> str:
        sample = [ln for ln in lines[:25] if ln.strip()]
        best_delim = ","
        best_score = 0
        for delim in (",", "\t", ";", "|"):
            counts = [ln.count(delim) for ln in sample if ln.count(delim) > 0]
            if not counts:
                continue
            score = len(counts) * 10 + max(counts)
            if score > best_score:
                best_score = score
                best_delim = delim
        return best_delim

    @classmethod
    def _col_has_token(cls, label: str, words: Tuple[str, ...]) -> bool:
        if any(b in label for b in cls._BALANCE_HEADER_WORDS):
            return False
        pattern = r"(?:^|[^a-z0-9])(?:" + "|".join(re.escape(w) for w in words) + r")(?:$|[^a-z0-9])"
        return bool(re.search(pattern, label))

    @classmethod
    def parse_csv_content(
        cls,
        csv_text: str,
        contacts: List[ContactResponse],
        existing_transactions: List[TransactionResponse],
        delimiter: Optional[str] = None,
    ) -> ImportPreviewResponse:
        """Parse uploaded statement CSV/TSV (skipping bank metadata headers) with duplicate detection."""
        raw_lines = [ln for ln in csv_text.replace("\r\n", "\n").replace("\r", "\n").splitlines() if ln.strip()]
        if not raw_lines:
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        delim = delimiter or cls._detect_delimiter(raw_lines)
        parsed_rows = list(csv.reader(raw_lines, delimiter=delim))
        parsed_rows = [[cell.strip() for cell in row] for row in parsed_rows if any(c.strip() for c in row)]
        if not parsed_rows:
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        header_idx = cls._find_header_row_idx(parsed_rows)
        header_row = parsed_rows[header_idx]
        joined_header = " ".join(c.lower() for c in header_row if c)
        has_valid_header = bool(
            re.search(r"\b(date|txn|tran|value|timestamp|paid\s*on|posting)\b", joined_header)
        )

        if has_valid_header:
            # Make duplicate/blank header column names unique so DataFrame access never collides
            seen_cols: dict[str, int] = {}
            headers: List[str] = []
            for idx, col in enumerate(header_row):
                base = col.strip() or f"col_{idx}"
                count = seen_cols.get(base, 0)
                seen_cols[base] = count + 1
                headers.append(base if count == 0 else f"{base}_{count}")
            data_rows = parsed_rows[header_idx + 1:]
        else:
            # Positional fallback for headerless bank CSV files
            max_cols = max(len(r) for r in parsed_rows)
            headers = [f"col_{i}" for i in range(max_cols)]
            data_rows = parsed_rows

        normalized_data: List[List[str]] = []
        width = len(headers)
        for row in data_rows:
            if len(row) < width:
                normalized_data.append(row + [""] * (width - len(row)))
            elif len(row) > width:
                normalized_data.append(row[:width])
            else:
                normalized_data.append(row)

        df = pd.DataFrame(normalized_data, columns=headers)
        if df.empty:
            return ImportPreviewResponse(total_rows_parsed=0, valid_transactions=0, duplicates_detected=0, items=[])

        # Normalize column names to lowercase using word boundaries so 'description' never matches 'cr'
        col_map = {col: str(col).strip().lower() for col in df.columns}

        date_col = next(
            (c for c, l in col_map.items() if cls._col_has_token(l, (
                "txn date", "transaction date", "value date", "value dt", "tran date",
                "posting date", "paid on", "date & time", "date", "timestamp", "datetime"
            ))),
            None,
        )
        desc_col = next(
            (c for c, l in col_map.items() if cls._col_has_token(l, (
                "narration", "description", "particulars", "remarks", "details",
                "transaction details", "activity", "merchant", "note", "notes", "title", "payee"
            ))),
            None,
        )
        debit_col = next(
            (c for c, l in col_map.items() if c != date_col and c != desc_col and "date" not in l and cls._col_has_token(l, (
                "debit", "debits", "withdrawal", "withdrawals", "withdrawal amt",
                "debit amount", "dr", "paid", "money out", "spent", "outflow"
            ))),
            None,
        )
        credit_col = next(
            (c for c, l in col_map.items() if c != date_col and c != desc_col and "date" not in l and cls._col_has_token(l, (
                "credit", "credits", "deposit", "deposits", "deposit amt",
                "credit amount", "cr", "received", "money in", "inflow"
            ))),
            None,
        )
        amount_col = next(
            (c for c, l in col_map.items() if c not in {date_col, desc_col, debit_col, credit_col} and "date" not in l and cls._col_has_token(l, (
                "txn amount", "transaction amount", "amount", "amt", "total amount", "total"
            ))),
            None,
        )
        type_col = next(
            (c for c, l in col_map.items() if c not in {date_col, desc_col, debit_col, credit_col, amount_col} and "date" not in l and cls._col_has_token(l, (
                "txn type", "transaction type", "dr/cr", "cr/dr", "dr / cr", "type", "direction"
            ))),
            None,
        )
        status_col = next(
            (c for c, l in col_map.items() if cls._col_has_token(l, ("status", "state"))),
            None,
        )
        ref_col = next(
            (c for c, l in col_map.items() if cls._col_has_token(l, (
                "ref", "ref no", "chq", "utr", "rrn", "txn id", "transaction id", "reference"
            ))),
            None,
        )

        # Positional column auto-inference for headerless CSVs
        if date_col is None and not has_valid_header and len(df.columns) >= 3:
            sample_row = df.iloc[0]
            for c in df.columns:
                if cls.parse_date(sample_row[c]):
                    date_col = c
                    break
            non_date = [c for c in df.columns if c != date_col]
            if len(non_date) >= 2:
                desc_col = desc_col or non_date[0]
                if len(non_date) >= 3:
                    debit_col = debit_col or non_date[1]
                    credit_col = credit_col or non_date[2]
                else:
                    amount_col = amount_col or non_date[1]

        items: List[NormalizedImportTransaction] = []
        duplicates_count = 0

        for _, row in df.iterrows():
            # Skip non-completed statuses if an explicit Status column marks failure/cancellation
            if status_col and not pd.isna(row[status_col]):
                st_val = str(row[status_col]).strip().upper()
                if any(bad in st_val for bad in ("FAIL", "CANCEL", "DECLIN", "REJECT", "REVERS", "PENDING")):
                    continue

            # Date
            raw_date = str(row[date_col]).strip() if date_col and not pd.isna(row[date_col]) else ""
            parsed_date = cls.parse_date(row[date_col]) if date_col and not pd.isna(row[date_col]) else None
            if not parsed_date:
                continue

            # Narration
            raw_desc = str(row[desc_col]).strip() if desc_col and not pd.isna(row[desc_col]) else ""
            if not raw_desc or raw_desc.lower() == "nan":
                raw_desc = "Bank Transaction"

            # Reference ID
            ref_id = None
            if ref_col and not pd.isna(row[ref_col]):
                ref_str = str(row[ref_col]).strip()
                if ref_str and ref_str.lower() not in {"nan", "none", "-", "nil"}:
                    ref_id = ref_str
            if not ref_id:
                ref_match = re.search(r"\b\d{12}\b", raw_desc)
                if ref_match:
                    ref_id = ref_match.group(0)

            # Amount and Direction
            debit_amt, _ = cls._extract_amount_and_sign(row[debit_col]) if debit_col else (0.0, None)
            credit_amt, _ = cls._extract_amount_and_sign(row[credit_col]) if credit_col else (0.0, None)

            if debit_amt > 0 and credit_amt == 0:
                amount = debit_amt
                direction = TransactionDirection.OUTGOING
            elif credit_amt > 0 and debit_amt == 0:
                amount = credit_amt
                direction = TransactionDirection.INCOMING
            elif debit_amt > 0:
                amount = debit_amt
                direction = TransactionDirection.OUTGOING
            elif amount_col:
                raw_amt, sign_dir = cls._extract_amount_and_sign(row[amount_col])
                type_val = str(row[type_col]).strip().upper() if type_col and not pd.isna(row[type_col]) else ""
                if any(tok in type_val for tok in ("CR", "CREDIT", "RECEIV", "DEPOSIT", "INCOMING", "REFUND")):
                    direction = TransactionDirection.INCOMING
                elif any(tok in type_val for tok in ("DR", "DEBIT", "PAID", "SENT", "WITHDRAW", "OUTGOING", "SPENT")):
                    direction = TransactionDirection.OUTGOING
                elif sign_dir is not None:
                    direction = sign_dir
                elif re.search(r"\b(?:received\s+from|credited|refund)\b", raw_desc, re.IGNORECASE):
                    direction = TransactionDirection.INCOMING
                else:
                    direction = TransactionDirection.OUTGOING
                amount = raw_amt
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
                if ref_id and ex.reference_id and str(ref_id) == str(ex.reference_id):
                    is_dup = True
                    dup_reason = f"Matches existing transaction reference {ref_id}"
                    break
                if ex.amount == amount and ex.direction == direction:
                    ex_date = cls._to_utc_dt(ex.transaction_date).date() if isinstance(ex.transaction_date, datetime) else None
                    if ex_date and abs((ex_date - parsed_date.date()).days) <= 1:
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
