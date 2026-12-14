import re
from typing import List, Tuple, Optional
from difflib import SequenceMatcher
from app.models.schemas import ContactResponse


class ContactMatcher:
    """
    Intelligent Contact Matching Engine.

    Parses transaction narrations, UPI descriptions, and bank statement remarks:
    - Extracts counterparty person/merchant names from structured bank narrations
      such as 'UPI/CR/412345678901/RAHUL SHARMA/SBIN/...', 'UPI-PRIYA-...', 'Paid to <Name>'
    - Extracts UPI VPAs when present
    - Matches against existing contact names, phone numbers, aliases, and UPI IDs
    """

    UPI_CLEANUP_PATTERNS = [
        r'(?i)^upi[-/]',
        r'(?i)^imps[-/]',
        r'(?i)^neft[-/]',
        r'(?i)^rtgs[-/]',
        r'(?i)^pos[-/]',
        r'(?i)^to\s+',
        r'(?i)^paid\s+to\s+',
        r'(?i)^from\s+',
        r'(?i)^received\s+from\s+',
        r'(?i)^transfer\s+to\s+',
        r'(?i)^p2a[-/]',
        r'(?i)^p2m[-/]',
        r'(?i)@okhdfcbank|@okaxis|@oksbi|@okicici|@paytm|@upi|@ybl|@ibl',
    ]

    VPA_REGEX = re.compile(r'([a-zA-Z0-9._\-]{2,}@[a-zA-Z0-9]{2,})')
    IFSC_REGEX = re.compile(r'^[A-Z]{4}0[A-Z0-9]{6}$')
    BANK_STOP_TOKENS = {
        'upi', 'imps', 'neft', 'rtgs', 'pos', 'bil', 'inb', 'mmt', 'nach', 'ach',
        'cr', 'dr', 'credit', 'debit', 'p2a', 'p2m', 'p2p', 'mb', 'ib', 'txn',
        'ref', 'utr', 'rrn', 'id', 'no', 'payment', 'transfer', 'paid', 'sent',
        'received', 'from', 'to', 'by', 'via', 'for', 'the', 'and', 'with', 'at',
        'rev', 'reversal', 'refund', 'bank', 'account', 'a/c', 'ac', 'ok', 'pay',
        'sbin', 'hdfc', 'icic', 'utib', 'kkbk', 'yesb', 'cnrb', 'barb', 'punb',
        'fdrl', 'idfb', 'airp', 'pytm', 'indb', 'ioba', 'ubin', 'bkid', 'ucba',
        'ybl', 'ibl', 'axl', 'sbi', 'axis', 'icici', 'kotak', 'na', 'nil', 'inr', 'rs',
    }
    REMARK_TAIL_WORDS = {
        'lunch', 'dinner', 'breakfast', 'tea', 'coffee', 'food', 'rent', 'emi',
        'bill', 'bills', 'petrol', 'fuel', 'cab', 'taxi', 'fee', 'fees', 'salary',
        'bonus', 'trip', 'gift', 'groceries', 'shopping', 'medicine', 'recharge',
        'settlement', 'repayment', 'loan', 'split', 'share', 'expense', 'expenses',
        'sent via phonepe', 'paid via gpay', 'upi transaction',
    }

    @classmethod
    def extract_upi_id(cls, text: str) -> Optional[str]:
        if not text:
            return None
        for match in cls.VPA_REGEX.finditer(text):
            vpa = match.group(1)
            domain = vpa.split('@', 1)[1].lower()
            # Ignore regular email domains while preserving UPI handles like @oksbi, @ybl
            if '.' not in domain:
                return vpa.lower()
        return None

    @classmethod
    def _prettify_name(cls, raw: str) -> Optional[str]:
        cleaned = re.sub(r'[^a-zA-Z.\s&]', ' ', raw)
        cleaned = re.sub(r'\s+', ' ', cleaned).strip(' .&-')
        if len(cleaned) < 2:
            return None
        words = [w for w in cleaned.split(' ') if w and w.lower() not in cls.BANK_STOP_TOKENS]
        if not words:
            return None
        candidate = ' '.join(words[:4])
        if len(candidate) < 2:
            return None
        return candidate.title()

    @classmethod
    def extract_person_name(cls, text: str) -> Optional[str]:
        """Extract the clearest counterparty person/merchant name from bank/UPI narration."""
        if not text:
            return None
        raw = text.strip()

        # 1. Explicit conversational phrase ("Paid to Rahul Sharma via UPI", "Received from Priya")
        phrase_patterns = [
            re.compile(r'(?i)\b(?:paid\s+to|sent\s+to|transferred\s+to|transfer\s+to)\s+([a-zA-Z][a-zA-Z .\'\-&]{1,45}?)(?=\s+(?:via|on|for|ref|utr|rrn|upi|with|$)|[/\-,;\n])'),
            re.compile(r'(?i)\b(?:received\s+from|credited\s+by|from)\s+([a-zA-Z][a-zA-Z .\'\-&]{1,45}?)(?=\s+(?:via|on|for|ref|utr|rrn|upi|with|as|$)|[/\-,;\n])'),
            re.compile(r'(?i)^(?:to|by)\s*[:\-]?\s*([a-zA-Z][a-zA-Z .\'\-&]{1,45}?)(?=\s+(?:via|on|for|ref|utr|rrn|upi|$)|[/\-,;\n])'),
        ]
        for pat in phrase_patterns:
            m = pat.search(raw)
            if m:
                pretty = cls._prettify_name(m.group(1))
                if pretty and pretty.lower() not in cls.REMARK_TAIL_WORDS:
                    return pretty

        # 2. Structured delimited bank statements: UPI/CR/ref/NAME/BANK/vpa/remark or UPI-NAME-vpa-...
        if '/' in raw or '-' in raw or '|' in raw:
            parts = [p.strip() for p in re.split(r'[/|\-]+', raw) if p.strip()]
            scored: List[Tuple[int, str]] = []
            vpa_fallback: Optional[str] = None

            for idx, part in enumerate(parts):
                p_upper = part.upper()
                if cls.IFSC_REGEX.match(p_upper):
                    continue
                if re.fullmatch(r'[\d\s.+]+', part):
                    continue
                if '@' in part:
                    if not vpa_fallback:
                        local = part.split('@', 1)[0]
                        vpa_fallback = cls._prettify_name(local.replace('.', ' ').replace('_', ' '))
                    continue

                pretty = cls._prettify_name(part)
                if not pretty:
                    continue
                low = pretty.lower()
                if low in cls.BANK_STOP_TOKENS:
                    continue

                # Score human/merchant names higher than trailing payment remarks like "Dinner"
                score = 10
                if ' ' in pretty:
                    score += 8
                if low in cls.REMARK_TAIL_WORDS or (idx == len(parts) - 1 and len(parts) >= 4 and len(pretty.split()) == 1):
                    score -= 6
                if 3 <= len(pretty) <= 32:
                    score += 2
                scored.append((score, pretty))

            if scored:
                scored.sort(key=lambda item: item[0], reverse=True)
                return scored[0][1]
            if vpa_fallback:
                return vpa_fallback

        # 3. General narration cleanup fallback
        vpa = cls.extract_upi_id(raw)
        cleaned = cls.clean_narration(raw)
        pretty = cls._prettify_name(cleaned)
        if pretty:
            return pretty
        if vpa:
            return cls._prettify_name(vpa.split('@', 1)[0].replace('.', ' ').replace('_', ' '))
        return None

    @classmethod
    def clean_narration(cls, text: str) -> str:
        """Strip transaction code prefixes and domain suffixes to isolate the person's name or id."""
        cleaned = text.strip()
        for pat in cls.UPI_CLEANUP_PATTERNS:
            cleaned = re.sub(pat, ' ', cleaned).strip()
        cleaned = re.sub(r'[/\\_:\-]+', ' ', cleaned)
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        return cleaned

    @classmethod
    def match_contact(
        cls,
        description: str,
        contacts: List[ContactResponse]
    ) -> Tuple[Optional[str], Optional[str], float]:
        """
        Attempt to match a transaction description to an existing contact, or extract
        the counterparty name cleanly even when the contact list is empty.

        Returns:
            Tuple of (matched_contact_id, suggested_name, confidence_score)
        """
        if not description:
            return (None, None, 0.0)

        desc_lower = description.lower()
        cleaned_name = cls.clean_narration(description)
        extracted_person = cls.extract_person_name(description)

        best_contact_id: Optional[str] = None
        best_name: Optional[str] = None
        highest_score = 0.0

        for contact in (contacts or []):
            c_name = contact.name.lower()

            # 1. Exact UPI ID match (Highest confidence 0.98)
            if contact.upi_id and contact.upi_id.lower() in desc_lower:
                return (contact.id, contact.name, 0.98)

            # 2. Check Aliases (Alternate UPI IDs, nicknames, phone numbers)
            if hasattr(contact, "aliases") and contact.aliases:
                for alias in contact.aliases:
                    a_clean = alias.strip().lower()
                    if a_clean and a_clean in desc_lower:
                        return (contact.id, contact.name, 0.96)

            # 3. Phone number match (High confidence 0.95)
            if contact.phone:
                phone_digits = re.sub(r'\D', '', contact.phone)
                if len(phone_digits) >= 10 and phone_digits[-10:] in re.sub(r'\D', '', description):
                    return (contact.id, contact.name, 0.95)

            # 4. Exact full name match in text (Confidence 0.90)
            if c_name and len(c_name) >= 2 and c_name in desc_lower:
                score = 0.90
                if score > highest_score:
                    highest_score = score
                    best_contact_id = contact.id
                    best_name = contact.name

            # 5. Fuzzy sequence match against extracted counterparty name and cleaned narration
            for probe in (extracted_person, cleaned_name):
                if not probe:
                    continue
                ratio = SequenceMatcher(None, c_name, probe.lower()).ratio()
                if ratio >= 0.78 and ratio > highest_score:
                    highest_score = ratio
                    best_contact_id = contact.id
                    best_name = contact.name

        if highest_score >= 0.75:
            return (best_contact_id, best_name, round(highest_score, 2))
        if extracted_person and len(extracted_person) >= 2:
            return (None, extracted_person, 0.55)
        if cleaned_name and len(cleaned_name) >= 3:
            fallback = cls._prettify_name(cleaned_name)
            if fallback:
                return (None, fallback, 0.40)
        return (None, None, 0.0)
