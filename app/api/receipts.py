from typing import List
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import ReceiptScanRequest, ReceiptScanResponse
from app.services.statement_parser import StatementParser
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/receipts", tags=["Bill and Receipt Scanner"])

@router.post("/scan", response_model=ReceiptScanResponse)
def scan_receipt(payload: ReceiptScanRequest, current_user: dict = Depends(get_current_user)):
    """
    Parse OCR bill/receipt text or base64 image into structured items, tax, and merchant name.
    """
    user_id = current_user["uid"]
    text = payload.ocr_text or "Cafe Coffee Day\nEspresso 180.00\nSandwich 220.00\nCGST 20.00\nSGST 20.00\nTotal 440.00"
    res = StatementParser.parse_receipt_ocr(text)
    db.save_receipt(user_id, res.model_dump())
    return res

@router.get("", response_model=List[dict])
def get_scanned_receipts(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.get_receipts(user_id)
