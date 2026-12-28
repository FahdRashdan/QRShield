from typing import Optional
import sys, os

from fastapi import FastAPI, File, Form, UploadFile
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

# This tells Python to look in the main folder for the 'core' folder
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../../')))
# This lets Python find qr_decoder.py, which sits next to this file (backend/app/)
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from core.parser import parse
from core.memory import judge, load_history
from qr_decoder import decode_qr

app = FastAPI(title="QRShield API")


class ScanRequest(BaseModel):
    text: str
    label: Optional[str] = None


def check_text(text: str, label: Optional[str] = None) -> dict:
    """Rules + memory decide the colour. Used by both /analyze and /check-image."""
    rec = parse(text)
    history = load_history()
    verdict, reasons = judge(rec, history, label)
    return {"verdict": verdict, "reasons": reasons}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/analyze")
def analyze(req: ScanRequest):
    """The phone app sends the text it already decoded."""
    return check_text(req.text, req.label)


@app.post("/check-image")
async def check_image(file: UploadFile = File(...), label: Optional[str] = Form(None)):
    """The demo page uploads a picture; the server decodes it first.
    decode_qr raises error 400 (bad file) or 422 (no readable code), which FastAPI
    sends straight back to the user. The decoded text is never opened."""
    data = await file.read()
    text = await run_in_threadpool(decode_qr, data)   # decoding is heavy: keep the server responsive
    result = check_text(text, label)
    result["text"] = text
    return result
