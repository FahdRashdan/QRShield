"""QRShield QR decoder: turns an uploaded image into the text stored in its QR code.

Contract (used by app.py, do not change):
    decode_qr(data: bytes) -> str
        returns the stored text exactly as stored
        raises HTTPException(400) if the file is not an image
        raises HTTPException(422) if no QR code can be read

Nothing in the decoded text is ever opened, visited, downloaded or run here.
Uploaded images are handled in memory only and never written to disk.

Improvements over the first demo and the build guide:
  * transparent PNGs are put on a white background (otherwise they turn black and fail)
  * very large photos are shrunk first, and over-large files are refused
  * light-on-dark (inverted) codes, glare and uneven light are handled
  * a picture holding two or more DIFFERENT codes is refused, so we never
    check one code while the user pays with the other
  * small codes inside big photos are enlarged and given a local threshold
  * a time budget stops slow images from blocking the server
  * decode_qr_details() reports how the code was read, for the scanner test (E5)
"""
import time

import cv2
import numpy as np
from fastapi import HTTPException

# ---------------------------------------------------------------- settings
MAX_FILE_BYTES = 15 * 1024 * 1024   # refuse files above 15 MB
MAX_SIDE = 2000                      # shrink photos so the longest side is at most this
SIZES = (None, 600, 400, 800, 300, 1000)   # build-guide order: most images read in the first two tries
MARGIN = 40                          # white quiet zone added around every try
TIME_BUDGET_S = 3.0                  # give up after this long (normal images take ~30 ms)

# ---------------------------------------------------------------- messages shown to the user
# Each problem has its own short message: what went wrong, then what to do.
# LANG = "en" or "ar". The status codes (400 / 422) never change, so app.py and the page keep working.
# Every error also carries a stable key in the "X-QR-Error" header (e.g. "no_qr"), so the page or
# the phone app can show its own wording later without reading the English text.
LANG = "en"

MESSAGES = {
    "en": {
        "empty":     "The file you uploaded is empty. Please choose a photo or screenshot of a QR code.",
        "not_image": "This file isn't a picture. Please upload a photo or screenshot of the QR code (JPG or PNG).",
        "too_large": "This picture is too large (over 15 MB). Please upload a smaller photo or a screenshot.",
        "blank":     "This picture looks blank. Please take a photo where the QR code is clearly visible.",
        "no_qr":     ("We couldn't find a QR code in this picture. Move closer so the code fills most of "
                      "the photo, keep it in focus and avoid glare."),
        "many_qr":   ("This picture shows more than one QR code. Crop it so only the code you want "
                      "to check is visible."),
        "timeout":   "This picture took too long to read. Please try a clearer, closer photo of the QR code.",
    },
    "ar": {
        "empty":     "الملف الذي رفعته فارغ. اختر صورة أو لقطة شاشة لرمز QR.",
        "not_image": "هذا الملف ليس صورة. ارفع صورة أو لقطة شاشة لرمز QR بصيغة JPG أو PNG.",
        "too_large": "حجم الصورة كبير جدًا (أكثر من 15 ميجابايت). ارفع صورة أصغر أو لقطة شاشة.",
        "blank":     "تبدو هذه الصورة فارغة. التقط صورة يظهر فيها رمز QR بوضوح.",
        "no_qr":     "لم نعثر على رمز QR في هذه الصورة. اقترب حتى يملأ الرمز معظم الصورة، وتأكد من وضوحه وتجنّب انعكاس الضوء.",
        "many_qr":   "تظهر في هذه الصورة أكثر من رمز QR. قصّ الصورة بحيث يظهر فقط الرمز الذي تريد فحصه.",
        "timeout":   "استغرقت قراءة هذه الصورة وقتًا طويلًا. جرّب صورة أوضح وأقرب لرمز QR.",
    },
}


def _fail(status: int, key: str):
    """Raise the error app.py expects, with a clear message and a stable key."""
    text = MESSAGES.get(LANG, MESSAGES["en"])[key]
    raise HTTPException(status, text, headers={"X-QR-Error": key})


# ---------------------------------------------------------------- step 1-3: bytes -> grey image
def _load_gray(data: bytes) -> np.ndarray:
    """Bytes -> 8-bit grey image on a white background. Raises 400 if not an image."""
    if not data:
        _fail(400, "empty")
    if len(data) > MAX_FILE_BYTES:
        _fail(400, "too_large")
    try:
        # IMREAD_UNCHANGED keeps the alpha channel; OpenCV still applies the phone's EXIF rotation
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    except cv2.error:
        img = None
    if img is None or img.size == 0:
        _fail(400, "not_image")

    if img.dtype != np.uint8:                         # 16-bit PNG/TIFF -> 8-bit
        img = cv2.convertScaleAbs(img, alpha=255.0 / max(float(img.max()), 1.0))

    if img.ndim == 2:                                 # already grey
        gray = img
    elif img.shape[2] == 4:                           # transparent PNG: paste onto white
        bgr = img[:, :, :3].astype(np.float32)
        alpha = img[:, :, 3:4].astype(np.float32) / 255.0
        gray = cv2.cvtColor((bgr * alpha + 255.0 * (1.0 - alpha)).astype(np.uint8),
                            cv2.COLOR_BGR2GRAY)
    else:
        gray = cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2GRAY)

    h, w = gray.shape[:2]
    if max(h, w) > MAX_SIDE:                          # big phone photos: shrink once, much faster
        s = MAX_SIDE / max(h, w)
        gray = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return gray


# ---------------------------------------------------------------- step 4-6: image versions to try
def _resize(gray: np.ndarray, target):
    if target is None:
        return gray
    h, w = gray.shape[:2]
    s = target / max(h, w)
    if abs(s - 1) < 0.05:
        return None                                   # same as the original: skip
    interp = cv2.INTER_AREA if s < 1 else cv2.INTER_NEAREST   # NEAREST keeps squares sharp
    return cv2.resize(gray, None, fx=s, fy=s, interpolation=interp)


def _pad(im: np.ndarray) -> np.ndarray:
    return cv2.copyMakeBorder(im, MARGIN, MARGIN, MARGIN, MARGIN,
                              cv2.BORDER_CONSTANT, value=255)


def _otsu(im):
    return cv2.threshold(im, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]


def _versions(gray: np.ndarray):
    """Yield (name, image) from most to least likely to work."""
    # Pass 1: the build-guide loop (sizes x grey / black-and-white)
    for target in SIZES:
        im = _resize(gray, target)
        if im is None:
            continue
        tag = "orig" if target is None else str(target)
        yield f"{tag}/grey", _pad(im)
        yield f"{tag}/bw", _pad(_otsu(im))

    # Pass 2: harder cases, only reached when pass 1 failed.
    # Photos where the code is small inside a big picture read best ENLARGED (smooth
    # resampling) and then made black-and-white with a LOCAL threshold.
    for factor in (2.0, 1.0, 3.0):
        h, w = gray.shape[:2]
        if factor > 1 and max(h, w) * factor > 4000:
            factor = 4000 / max(h, w)                  # cap the work on big photos
            if factor <= 1.05:
                continue
        im = gray if factor == 1.0 else cv2.resize(gray, None, fx=factor, fy=factor,
                                                   interpolation=cv2.INTER_CUBIC)
        tag = f"x{factor:g}"
        yield f"{tag}/adaptive", _pad(cv2.adaptiveThreshold(
            im, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 41, 10))
        yield f"{tag}/grey", _pad(im)
        # light code on a dark background: invert. The margin must stay white AFTER inverting.
        yield f"{tag}/inverted", _pad(255 - im)
        # glare or uneven light: local contrast
        yield f"{tag}/contrast", _pad(cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(im))
        # grainy or slightly blurred photo: smooth, then sharpen
        smooth = cv2.medianBlur(im, 3)
        sharp = cv2.addWeighted(smooth, 1.6, cv2.GaussianBlur(smooth, (0, 0), 2), -0.6, 0)
        yield f"{tag}/sharpened", _pad(_otsu(sharp))


# ---------------------------------------------------------------- detectors
def _make_detectors():
    """Standard detector always; stronger ones when this OpenCV build has them."""
    dets = [("opencv", cv2.QRCodeDetector())]
    if hasattr(cv2, "QRCodeDetectorAruco"):           # OpenCV 4.8+: better on tilted photos
        dets.append(("aruco", cv2.QRCodeDetectorAruco()))
    return dets


def _read(det, im) -> str:
    try:                                              # step 7: one crash must not stop the others
        text, _, _ = det.detectAndDecode(im)
        return text or ""
    except cv2.error:
        return ""


def _all_codes(gray: np.ndarray) -> list:
    """Every distinct code readable in the picture (used to refuse multi-code pictures)."""
    found = []
    try:
        ok, texts, _, _ = cv2.QRCodeDetector().detectAndDecodeMulti(_pad(gray))
        if ok:
            found = [t for t in texts if t]
    except cv2.error:
        pass
    return list(dict.fromkeys(found))                 # keep order, drop duplicates


# ---------------------------------------------------------------- public functions
def decode_qr_details(data: bytes) -> dict:
    """Like decode_qr, but also says how the code was read. For tests and the E5 scanner test."""
    t0 = time.perf_counter()
    gray = _load_gray(data)

    if float(gray.std()) < 4.0:                       # blank or almost blank picture: nothing to read
        _fail(422, "blank")

    # Safety check: two different codes in one picture -> we cannot know which one the user means
    codes = _all_codes(gray)
    if len(codes) > 1:
        _fail(422, "many_qr")
    if codes:                                         # fast path: the multi-reader already got it
        return {"text": codes[0], "method": "opencv:multi", "tries": 1,
                "ms": round((time.perf_counter() - t0) * 1000, 1)}

    std, extra = _make_detectors()[0], _make_detectors()[1:]
    tries = 0
    for name, im in _versions(gray):
        # the standard detector tries every version; the stronger one only the harder versions
        dets = [std] + (extra if (name.startswith("orig/grey") or name.startswith("x")) else [])
        for det_name, det in dets:
            tries += 1
            text = _read(det, im)
            if text:
                return {"text": text, "method": f"{det_name}:{name}", "tries": tries,
                        "ms": round((time.perf_counter() - t0) * 1000, 1)}
        if time.perf_counter() - t0 > TIME_BUDGET_S:
            _fail(422, "timeout")

    _fail(422, "no_qr")                              # step 9


def decode_qr(data: bytes) -> str:
    """Return the text stored in the QR code in this image, exactly as stored."""
    return decode_qr_details(data)["text"]


# ---------------------------------------------------------------- run it directly
# py qr_decoder.py my_qr.jpeg [more images...]
# Only reads and prints the text. Nothing is opened. app.py does not use this part.
if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        sys.exit("Usage: py qr_decoder.py <image> [more images...]")
    for path in sys.argv[1:]:
        try:
            with open(path, "rb") as f:
                d = decode_qr_details(f.read())
            print(f"{path}\n  text  : {d['text']}\n  read  : {d['method']} in {d['ms']} ms")
        except FileNotFoundError:
            print(f"{path}\n  error : file not found")
        except HTTPException as e:
            print(f"{path}\n  error {e.status_code}: {e.detail}")
