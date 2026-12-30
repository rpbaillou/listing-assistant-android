"""eBay Listing Assistant v2.8 - personal listing draft helper with one-tap eBay listing.

Flow: pick photos -> Gemini identifies the item and drafts the listing ->
you check sold prices on eBay yourself -> review -> one tap lists it on eBay
(Sell Inventory + Sell Listing APIs, after you connect your eBay account).

v1 had no eBay connection (developer's account was suspended). v2 adds it.
Copy buttons and the photos zip remain as a manual fallback.
"""
import base64
import hashlib
import html
import io
import json
import os
import re
import shutil
import time
import uuid
import zipfile
from datetime import datetime
from urllib.parse import urlencode

import requests
from flask import Flask, request, jsonify, render_template, send_file, send_from_directory, redirect
from werkzeug.utils import secure_filename
from PIL import Image
try:
    import qrcode
    from qrcode.constants import ERROR_CORRECT_M
    QRCODE_AVAILABLE = True
except ImportError:
    # Phone installs skip qrcode (the second-phone QR is not used there).
    QRCODE_AVAILABLE = False

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()  # lets iPhone HEIC photos open like normal
except ImportError:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# apk: when LA_DATA_DIR is set (Android APK), user data (drafts, photos,
# eBay tokens) lives in the app's private files dir. Chaquopy extracts code to
# a location that may be wiped on upgrade, so data must not live next to it.
DATA_DIR = os.environ.get("LA_DATA_DIR", "").strip() or os.path.join(BASE_DIR, "data")
PHOTOS_DIR = os.path.join(DATA_DIR, "photos")
DRAFTS_DIR = os.path.join(DATA_DIR, "drafts")
EBAY_TOKEN_FILE = os.path.join(DATA_DIR, "ebay_token.json")
# v24: one saved "usual settings" preset (settings, not secrets — never in
# .env, which holds keys). Lives with the drafts in private storage.
PRESET_FILE = os.path.join(DATA_DIR, "preset.json")
# v50: the one draft to return to on launch — the last draft he had
# open. A single small file next to the preset, same never-crash
# pattern: a missing or corrupt file just means no resume.
RESUME_FILE = os.path.join(DATA_DIR, "resume_draft.json")
for _d in (PHOTOS_DIR, DRAFTS_DIR):
    os.makedirs(_d, exist_ok=True)

# Port the app listens on. Default 5000 (PC Docker maps host 5050 to it).
# Phone installs (Pydroid) set PORT=5050 to match the eBay RuName callback URL.
PORT = int(os.environ.get("PORT", "5000").strip() or "5000")
APP_VERSION = os.environ.get("APP_VERSION", "v2.9").strip() or "v2.9"

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()


def _gemini_model_list():
    """Priority list of Gemini models to try, in order.

    Google retires models without warning (e.g. gemini-2.0-flash returned a
    404 on Oct 19, 2026 with the suggestion to use gemini-3.8-flash), so we
    walk the list: on 404 (retired) or 503 (transient overload) we try the
    next model. Override with GEMINI_MODELS="model-a,model-b" in .env.
    The legacy single-model GEMINI_MODEL is still honored if set.
    """
    raw = os.environ.get("GEMINI_MODELS", "").strip()
    if raw:
        return [m.strip() for m in raw.split(",") if m.strip()]
    legacy = os.environ.get("GEMINI_MODEL", "").strip()
    if legacy and legacy != "gemini-2.0-flash":
        return [legacy]
    return ["gemini-3.8-flash", "gemini-3-flash-preview"]


GEMINI_MODELS = _gemini_model_list()
# Legacy name kept for anything referencing a single model.
GEMINI_MODEL = GEMINI_MODELS[0]

# --- eBay config (v2) ---
EBAY_CLIENT_ID = os.environ.get("EBAY_CLIENT_ID", "").strip()
EBAY_CLIENT_SECRET = os.environ.get("EBAY_CLIENT_SECRET", "").strip()
EBAY_REDIRECT_URI = os.environ.get(
    "EBAY_REDIRECT_URI", "http://localhost:5050/api/ebay/callback").strip()
EBAY_RUNAME = os.environ.get("EBAY_RUNAME", "").strip()
# v2.5: eBay's OAuth authorize endpoint requires the RuName (eBay Redirect URL
# name, e.g. Reynard_Baillou-ReynardB-Mr-PRD-...) as the redirect_uri
# value -- NOT the raw URL. The RuName itself must have the callback URL
# attached to it in the developer portal (User Tokens page). v19: eBay's
# portal forces https on that URL, so it is registered as https; the app's
# WebView rewrites the https callback to http so Flask receives it.
EBAY_FULFILLMENT_POLICY_ID = os.environ.get("EBAY_FULFILLMENT_POLICY_ID", "").strip()
EBAY_PAYMENT_POLICY_ID = os.environ.get("EBAY_PAYMENT_POLICY_ID", "").strip()
EBAY_RETURN_POLICY_ID = os.environ.get("EBAY_RETURN_POLICY_ID", "").strip()
# v30 (audit F2): optional pin for the merchant location key eBay requires
# on the offer at publish time. When unset, the app uses the first
# location on the account (GET /sell/inventory/v1/location) instead.
# Only set this if the seller has several locations and wants a specific one.
EBAY_MERCHANT_LOCATION_KEY = os.environ.get("EBAY_MERCHANT_LOCATION_KEY", "").strip()

EBAY_AUTH_URL = "https://auth.ebay.com/oauth2/authorize"
EBAY_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_API = "https://api.ebay.com"
# v29: eBay's Trading API call UploadSiteHostedPictures was DECOMMISSIONED
# Sept 30, 2026 (deprecated Nov 6, 2025) — it now answers a plain gateway
# 404 for every format, so no Trading upload path remains. Photos go
# through eBay's Media API instead, authorized with the same OAuth user
# token; the Media methods require the sell.inventory scope, which the
# token below already holds (base api_scope alone is NOT enough).
# v32: sell.account lets the app READ the seller's fulfillment (shipping)
# policies itself (Account API getFulfillmentPolicy/list) so a bad or
# calculated shipping policy is caught before publish instead of failing
# with 25007. eBay's method pages list sell.account as a standard
# authorization-code scope (no Developer Central approval step found);
# a fresh consent is still required, because a refresh token can never
# gain a scope it was not granted with.
EBAY_SCOPES = ("https://api.ebay.com/oauth/api_scope "
               "https://api.ebay.com/oauth/api_scope/sell.inventory "
               "https://api.ebay.com/oauth/api_scope/sell.listing "
               "https://api.ebay.com/oauth/api_scope/sell.account")

# v32: plain words when the stored token was granted before sell.account
# was added (a refresh can never add a scope, and the policy read then
# answers 403). Shown instead of a bare "expired" or scope error, and
# never wipes anything but the unusable tokens (the reconnect replaces
# them). The button in the app is labeled "Connect eBay".
SCOPE_RECONNECT_MSG = (
    "The app needs one new permission to read your shipping policies. "
    "Tap Connect eBay and approve it.")

# eBay Media API (production only; not supported in Sandbox).
EBAY_MEDIA_API = "https://apim.ebay.com/commerce/media/v1_beta"

MAX_PHOTOS = 24
# v30 (audit F11): eBay's documented Media example caps photos at 12 MB.
MAX_FILE_MB = 12

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_PHOTOS * MAX_FILE_MB * 1024 * 1024


@app.after_request
def _no_cache_app_shell(response):
    # v59: the page and its script/style must revalidate on every
    # load. Flask's static route answers with a 12h max-age, and the
    # WebView does not clear its HTTP cache when the app updates —
    # so after the v58 update the badge said 1.57 (version.json is
    # fetched with a cache buster) while the editor still ran the
    # cached v56 app.js, which has the closeEditor leak, and the tilt
    # "came back" on the next photo. Same class of bug as the /photos/
    # no-cache fix in v54. Revalidation costs nothing on a local
    # server: an unchanged file still answers 304.
    if request.path == "/" or request.path.startswith("/static/"):
        response.cache_control.no_cache = True
        response.cache_control.max_age = 0
    return response

_oauth_states = {}      # state -> created epoch (single use, 10 min)
_app_token_cache = {}   # {"token":..., "expires_at":...} for taxonomy calls

CONDITIONS = [
    # v62: ONE list everywhere. The pre-publish check, the static
    # dropdown, and the category-conditions fallback all read this
    # list, so a condition the category allows and the dropdown
    # offers can never be rejected by the check itself. Nov 18:
    # NEW_OTHER was offered by the category fetch but missing here,
    # so the check told the seller "Pick a condition from the list."
    # for a pick the app itself had offered. Values are the full
    # ConditionEnum set in official-table order
    # (CONDITION_ID_TO_ENUM); labels come from CONDITION_DISPLAY.
    # There is still NO plain USED enum: USED_EXCELLENT (3000) IS
    # plain "Used".
    ("NEW", "New"),
    ("NEW_OTHER", "New other (see details)"),
    ("NEW_WITH_DEFECTS", "New with defects"),
    ("CERTIFIED_REFURBISHED", "Certified Refurbished"),
    ("EXCELLENT_REFURBISHED", "Excellent - Refurbished"),
    ("VERY_GOOD_REFURBISHED", "Very Good - Refurbished"),
    ("GOOD_REFURBISHED", "Good - Refurbished"),
    ("SELLER_REFURBISHED", "Seller refurbished"),
    ("LIKE_NEW", "Like New"),
    ("PRE_OWNED_EXCELLENT", "Pre-owned - Excellent"),
    ("USED_EXCELLENT", "Used"),
    ("PRE_OWNED_FAIR", "Pre-owned - Fair"),
    ("USED_VERY_GOOD", "Very Good"),
    ("USED_GOOD", "Good"),
    ("USED_ACCEPTABLE", "Acceptable"),
    ("FOR_PARTS_OR_NOT_WORKING", "For parts or not working"),
]

# v35: numeric condition ID -> Inventory API ConditionEnum, from eBay's
# official ID table (docs/ebay-listing-requirements.md). There is NO
# plain USED enum: a category that takes "Used" takes USED_EXCELLENT
# (3000). The old "Used - excellent" label for that value was
# misleading, so the static list above now labels it "Used".
CONDITION_ID_TO_ENUM = {
    1000: "NEW", 1500: "NEW_OTHER", 1750: "NEW_WITH_DEFECTS",
    2000: "CERTIFIED_REFURBISHED", 2010: "EXCELLENT_REFURBISHED",
    2020: "VERY_GOOD_REFURBISHED", 2030: "GOOD_REFURBISHED",
    2500: "SELLER_REFURBISHED", 2750: "LIKE_NEW",
    2990: "PRE_OWNED_EXCELLENT", 3000: "USED_EXCELLENT",
    3010: "PRE_OWNED_FAIR", 4000: "USED_VERY_GOOD",
    5000: "USED_GOOD", 6000: "USED_ACCEPTABLE",
    7000: "FOR_PARTS_OR_NOT_WORKING",
}

# Plain display names for every enum (official table's display names),
# used for the category-aware Condition dropdown and for naming the
# allowed choices in compliance messages.
CONDITION_DISPLAY = {
    "NEW": "New", "NEW_OTHER": "New other (see details)",
    "NEW_WITH_DEFECTS": "New with defects",
    "CERTIFIED_REFURBISHED": "Certified Refurbished",
    "EXCELLENT_REFURBISHED": "Excellent - Refurbished",
    "VERY_GOOD_REFURBISHED": "Very Good - Refurbished",
    "GOOD_REFURBISHED": "Good - Refurbished",
    "SELLER_REFURBISHED": "Seller refurbished",
    "LIKE_NEW": "Like New",
    "PRE_OWNED_EXCELLENT": "Pre-owned - Excellent",
    "USED_EXCELLENT": "Used", "PRE_OWNED_FAIR": "Pre-owned - Fair",
    "USED_VERY_GOOD": "Very Good", "USED_GOOD": "Good",
    "USED_ACCEPTABLE": "Acceptable",
    "FOR_PARTS_OR_NOT_WORKING": "For parts or not working",
}

IDENTIFY_PROMPT = """You are an expert eBay reseller assistant. The attached photos show ONE item a reseller wants to list on eBay. Identify it as specifically as you can (brand or maker, model or pattern name, era, materials, colors). Then write an eBay listing draft.

Rules:
- Title: 80 characters max. Buyer search keywords first. No ALL CAPS, no hype words like RARE!!! or L@@K.
- Description: 2 to 4 short factual sentences: what it is (maker, model or pattern name, era, materials, colors, visible markings, shape). Measurements only if visible. Never invent measurements, marks, or brands you cannot see. If you are unsure about the maker, say so.
- CONDITION RULE (strict, never break it): Do NOT describe, assess, or speculate about the item's condition in any way. Never write claims like "no chips", "no cracks", "good condition", "great shape", "mint", "appears to be in excellent condition", or anything similar. You cannot hold the item or see every angle, so any condition claim would be a guess, and a wrong guess misleads the buyer. The seller states the condition separately. Leave condition out of the description entirely.
- Category: the most specific eBay category path you can, for example "Collectibles > Decorative Collectibles > Plates". It must be a final category, one with no smaller categories under it — eBay refuses a listing in a parent category. If you are not sure the category is final, leave the category blank.
- Attributes: key/value item specifics buyers filter by (Brand, Model, Era, Material, Color...). Use "Unknown" instead of guessing — except for Brand: if the item has no brand, write "Unbranded", which is eBay's word for an item with no brand. Each value must be 65 characters or less — eBay refuses any longer value, so keep lists short.

Return ONLY valid JSON, no markdown fences, exactly this shape:
{"title": "...", "description": "...", "category": "...", "attributes": {"Brand": "...", "Era": "..."}, "identification_notes": "..."}
"""


def _draft_path(draft_id):
    safe = secure_filename(draft_id)
    return os.path.join(DRAFTS_DIR, safe + ".json")


def _load_draft(draft_id):
    path = _draft_path(draft_id)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_draft(draft):
    draft["updated"] = datetime.now().isoformat(timespec="seconds")
    with open(_draft_path(draft["id"]), "w", encoding="utf-8") as f:
        json.dump(draft, f, indent=2)
    return draft


# ---------------------------------------------------------------- v24: preset

PRESET_KEYS = ("condition", "category_id", "fulfillment_policy_id",
               "payment_policy_id", "return_policy_id", "best_offer",
               "best_offer_auto_decline", "best_offer_auto_accept")


def _load_preset():
    """One saved 'usual settings' preset, or None. Never crashes on a
    missing or corrupt file — no preset just means no prefill."""
    if not os.path.isfile(PRESET_FILE):
        return None
    try:
        with open(PRESET_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {k: data.get(k) for k in PRESET_KEYS}


def _clean_preset(body):
    """Keep only known preset keys, with light validation. Invalid values
    are dropped, never saved, so a bad write can never corrupt it."""
    out = {}
    cond = str(body.get("condition", "") or "").strip()
    if cond in {v for v, _ in CONDITIONS}:
        out["condition"] = cond
    cat = str(body.get("category_id", "") or "").strip()
    if cat:
        out["category_id"] = cat[:20]
    for key in ("fulfillment_policy_id", "payment_policy_id", "return_policy_id"):
        v = str(body.get(key, "") or "").strip()
        if v:
            out[key] = v[:30]
    out["best_offer"] = bool(body.get("best_offer", False))
    for key in ("best_offer_auto_decline", "best_offer_auto_accept"):
        v = str(body.get(key, "") or "").strip()
        if v:
            out[key] = v[:20]
    return out


def _save_preset(data):
    with open(PRESET_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return data


def _load_resume_draft_id():
    """v50: the draft id to return to on launch, or None. Never
    crashes on a missing or corrupt file — no resume just means step
    1 opens fresh, as before."""
    if not os.path.isfile(RESUME_FILE):
        return None
    try:
        with open(RESUME_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    draft_id = str(data.get("draft_id", "") or "").strip()
    return draft_id or None


def _save_resume_draft_id(draft_id):
    """v50: remember (or clear, with None) the draft to return to on
    launch. Writes through a temp file so a crash mid-write never
    leaves a half-written resume behind."""
    if draft_id:
        tmp = RESUME_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"draft_id": str(draft_id)}, f, indent=2)
        os.replace(tmp, RESUME_FILE)
    elif os.path.isfile(RESUME_FILE):
        os.remove(RESUME_FILE)


def _clear_resume_if(draft_id):
    """v50: forget the resume target when that draft is gone (deleted
    or listed) so launch never offers a draft that no longer needs
    returning to."""
    if draft_id and _load_resume_draft_id() == str(draft_id):
        _save_resume_draft_id(None)


def _gemini_identify(photo_relpaths):
    """Send saved photos to Gemini, return the parsed draft dict."""
    if not GEMINI_KEY or GEMINI_KEY == "PASTE_YOUR_KEY_HERE":
        raise RuntimeError(
            "No Gemini API key. Copy .env.example to .env and paste your free "
            "key from https://aistudio.google.com/apikey (setup guide: add your Gemini key)."
        )
    parts = [{"text": IDENTIFY_PROMPT}]
    for rel in photo_relpaths:
        full = os.path.join(PHOTOS_DIR, rel)
        with open(full, "rb") as f:
            raw = f.read()
        parts.append({"inlineData": {"mimeType": "image/jpeg",
                                     "data": base64.b64encode(raw).decode()}})
    url_tpl = ("https://generativelanguage.googleapis.com/v1beta/models/"
               "{model}:generateContent")
    payload = {"contents": [{"parts": parts}],
               "generationConfig": {"responseMimeType": "application/json",
                                    "temperature": 0.4,
                                    "maxOutputTokens": 2048}}
    tried = []
    resp = None
    for model in GEMINI_MODELS:
        tried.append(model)
        try:
            resp = requests.post(url_tpl.format(model=model),
                                 params={"key": GEMINI_KEY},
                                 json=payload, timeout=180)
        except requests.RequestException as exc:
            raise RuntimeError(f"Could not reach Gemini: {exc}")
        if resp.status_code == 200:
            break
        if resp.status_code in (404, 503):
            # Model retired (404) or overloaded (503): try the next one.
            continue
        detail = resp.text[:300]
        if resp.status_code in (400, 401, 403):
            raise RuntimeError(
                "Gemini rejected the request (bad or missing API key). "
                f"Check your key in .env. Details: {detail}")
        raise RuntimeError(f"Gemini error {resp.status_code}: {detail}")
    else:
        raise RuntimeError(
            "Gemini could not identify the item. The models tried "
            f"({', '.join(tried)}) are not answering right now. Try again "
            "in a few minutes, or set GEMINI_MODELS in .env to a newer model.")
    try:
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, ValueError):
        raise RuntimeError("Gemini returned an unexpected response. Try again.")
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except ValueError:
        raise RuntimeError("Gemini did not return a usable draft. Try again.")
    return {
        "title": str(data.get("title", ""))[:80],
        "description": str(data.get("description", "")),
        "category": str(data.get("category", "")),
        "attributes": _normalize_brand(
            {str(k): str(v) for k, v in (data.get("attributes") or {}).items()}),
        "identification_notes": str(data.get("identification_notes", "")),
    }


def _save_image_file(fs, out_path):
    """Normalize one uploaded photo to JPEG at out_path. Returns True when
    the file was saved, False when it was skipped (bad extension or
    unreadable image). Shared by new-draft uploads, draft appends, and
    draft photo replacement, so all three store photos identically."""
    name = secure_filename(fs.filename or "photo.jpg")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else "jpg"
    if ext not in {"png", "jpg", "jpeg", "webp", "gif", "heic", "heif"}:
        return False
    try:
        img = Image.open(fs.stream)
        # v54: bytes already within the 2048px cap need no second
        # decode/re-encode — camera photos are shrunk natively and
        # gallery picks by the JS downscale, both at 2048/q85, so
        # re-shrinking them here was the slowest step in the save
        # line. Keep them as-is. Anything bigger, non-JPEG, non-RGB
        # (a CMYK JPEG still needs its color convert), or unreadable
        # falls through to the full normalize path below. The upload
        # stream is seekable (Werkzeug spools uploads to a temp
        # file), so the copy re-reads from the start.
        if img.format == "JPEG" and img.mode == "RGB" \
                and img.size[0] <= 2048 and img.size[1] <= 2048:
            fs.stream.seek(0)
            with open(out_path, "wb") as out:
                shutil.copyfileobj(fs.stream, out)
            return True
        img = img.convert("RGB")
        img.thumbnail((2048, 2048))
        img.save(out_path, "JPEG", quality=85)
        return True
    except Exception:
        return False


def _store_uploads(files):
    """Normalize uploaded photos to JPEG, return list of relative paths."""
    rels = []
    draft_id = uuid.uuid4().hex[:12]
    folder = os.path.join(PHOTOS_DIR, draft_id)
    os.makedirs(folder, exist_ok=True)
    for i, fs in enumerate(files[:MAX_PHOTOS]):
        out = os.path.join(folder, f"{i + 1}.jpg")
        if _save_image_file(fs, out):
            rels.append(f"{draft_id}/{i + 1}.jpg")
    if not rels:
        raise RuntimeError("No usable photos found. Try JPG or PNG files.")
    return draft_id, rels


def _append_uploads(draft, files):
    """v36: append normalized photos to an EXISTING draft's own folder,
    up to the 24 cap. Returns (added, dropped): dropped counts only
    files that did not fit (unreadable files are skipped, as in
    _store_uploads). An append never replaces existing photos; reorder
    via the v40 move endpoint. New files take the next numbers in the
    same folder (delete renumbers survivors first, so no gaps)."""
    existing = draft.get("photos")
    if not isinstance(existing, list):
        # v50: a blank draft (the auto draft starts with no photos)
        # must get its list bound back into the draft — "draft.get(
        # 'photos') or []" hands back a throwaway list when the stored
        # one is empty or missing, so the append succeeded on disk
        # while the draft stayed empty. Binding here keeps the list
        # object the loop appends to the same one _save_draft writes.
        existing = []
        draft["photos"] = existing
    folder = existing[0].split("/")[0] if existing else draft["id"]
    folder_path = os.path.join(PHOTOS_DIR, folder)
    os.makedirs(folder_path, exist_ok=True)
    room = MAX_PHOTOS - len(existing)
    added = 0
    dropped = 0
    for fs in files:
        if added >= room:
            dropped += 1
            continue
        # existing grows on each success, so len(existing) + 1 is always
        # the next free number (no double-count, no gaps on skips).
        n = len(existing) + 1
        if _save_image_file(fs, os.path.join(folder_path, f"{n}.jpg")):
            existing.append(f"{folder}/{n}.jpg")
            added += 1
    return added, dropped


# ---------------------------------------------------------------- eBay v2

def _ebay_configured():
    return bool(EBAY_CLIENT_ID) and EBAY_CLIENT_ID != "PASTE_YOUR_APP_ID_HERE" \
        and bool(EBAY_CLIENT_SECRET) and EBAY_CLIENT_SECRET != "PASTE_YOUR_CERT_ID_HERE" \
        and bool(EBAY_RUNAME) and EBAY_RUNAME != "PASTE_YOUR_RUNAME_HERE"


def _load_ebay_tokens():
    if not os.path.isfile(EBAY_TOKEN_FILE):
        return None
    try:
        with open(EBAY_TOKEN_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_ebay_tokens(data):
    with open(EBAY_TOKEN_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _clear_ebay_tokens():
    if os.path.isfile(EBAY_TOKEN_FILE):
        os.remove(EBAY_TOKEN_FILE)


def _basic_auth_header():
    raw = f"{EBAY_CLIENT_ID}:{EBAY_CLIENT_SECRET}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def _ebay_access_token():
    """Return a fresh user access token, refreshing automatically. Raises RuntimeError."""
    if not _ebay_configured():
        raise RuntimeError(
            "eBay is not set up yet. Add your eBay App ID and Cert ID to .env "
            "(setup guide: Connect eBay).")
    toks = _load_ebay_tokens()
    if not toks or not toks.get("refresh_token"):
        raise RuntimeError(
            "eBay is not connected. Tap Connect eBay to sign in again.")
    if toks.get("expires_at", 0) > time.time() + 120:
        return toks["access_token"]
    # refresh (eBay rotates the refresh token; always save the new one)
    try:
        resp = requests.post(
            EBAY_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Authorization": _basic_auth_header()},
            data={"grant_type": "refresh_token",
                  "refresh_token": toks["refresh_token"],
                  "scope": EBAY_SCOPES},
            timeout=30)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not reach eBay: {exc}")
    if resp.status_code != 200:
        _clear_ebay_tokens()
        # v32: eBay's own Authorization doc says a refresh scope must be
        # equal to or a subset of the consent scopes — so a refresh that
        # now asks for sell.account (added after the old consent) fails
        # with a scope error, not an expiry. Name that plainly instead of
        # calling the sign-in "expired": the fix is one fresh consent.
        try:
            err_body = resp.json()
        except ValueError:
            err_body = {}
        err_text = ""
        if isinstance(err_body, dict):
            err_text = str(err_body.get("error_description", "")
                           or err_body.get("error", ""))
        if "scope" in err_text.lower():
            # v33: the scope failure must carry the typed signal, not a
            # bare RuntimeError — otherwise the endpoints return the
            # message without the flag and the app hides the Connect
            # button (the live v1.31 gap). The class is defined below
            # (line ~1109); Python resolves it at call time.
            raise _NeedsScopeReconnect(SCOPE_RECONNECT_MSG)
        raise RuntimeError(
            "Your eBay sign-in expired and could not be renewed. "
            "Tap Connect eBay to sign in again.")
    body = resp.json()
    new_toks = {
        "access_token": body["access_token"],
        "refresh_token": body.get("refresh_token", toks["refresh_token"]),
        "expires_at": time.time() + int(body.get("expires_in", 7200)) - 60,
    }
    _save_ebay_tokens(new_toks)
    return new_toks["access_token"]


def _plain_ebay_error(resp):
    """Turn an eBay API error response into plain words. v30 (audit F6):
    eBay's errorId is included in EVERY surfaced message, so the next
    failure names its code instead of arriving as a bare sentence. Keyword
    rewrites apply only on a tight match: aspect/specifics errors often
    mention "category", "condition", or "image" in passing, so those words
    alone must not trigger a rewrite — otherwise eBay's message + errorId
    is shown verbatim."""
    errs = []
    try:
        body = resp.json()
        errs = body.get("errors") or []
        msg = errs[0].get("message", "") if errs else ""
        err_id = str(errs[0].get("errorId", "")) if errs else ""
    except ValueError:
        msg, err_id = resp.text[:300], ""
    # v47: eBay's error format carries an optional `parameters` array
    # of name/value pairs (the field eBay rejected and the value it
    # saw). The live 20403 on Nov 8 rendered as "Invalid ." because
    # the field name never reached the screen: this helper only read
    # message + errorId. Surface the parameters in plain words so
    # the next 20403 names its field. Parameters carry field names
    # and values only, never headers or tokens. They are output only,
    # never fed into the keyword matching below.
    params = []
    first_err = errs[0] if errs else {}
    raw_params = first_err.get("parameters") if isinstance(first_err, dict) else None
    if isinstance(raw_params, list):
        for p in raw_params:
            if isinstance(p, dict):
                nm = str(p.get("name", "") or "").strip()
                val = str(p.get("value", "") or "").strip()
                if nm or val:
                    params.append(f"{nm}: {val}" if nm and val else (nm or val))
    params_text = ""
    if params:
        params_text = " Details: " + "; ".join(params)[:160]
    code = f" (error {err_id})" if err_id else ""
    low = (msg + " " + err_id).lower()
    if err_id == "190013":
        return ("Your eBay sign-in is missing a permission eBay needs for "
                "this action" + code + ". Details: " + msg[:160] + params_text)
    if "business polic" in low or err_id == "25710":
        return ("eBay needs your shop's payment, shipping, and return policies on this "
                "listing. Check the three policy numbers in your .env (setup guide: Connect eBay), "
                "or pick different ones." + params_text + code)
    if "opt" in low and "program" in low:
        return ("Your eBay seller account needs business policies turned on before the "
                "app can list. In Seller Hub go to Account, then Business policies, and "
                "opt in. Then try again." + params_text + code)
    aspecty = ("aspect" in low or "specific" in low)
    # v35: condition is checked BEFORE category. Error 25021 ("provided
    # condition id is invalid for this category") contains BOTH words,
    # so the old category-first order mislabeled a condition problem as
    # "eBay did not accept that category. Tap Suggest" — wrong advice
    # that sent the seller to re-pick a fine category (live v1.33).
    if err_id == "25021":
        return ("That condition choice isn't allowed for this category. "
                "Pick a different condition." + code +
                ". Details: " + msg[:160] + params_text)
    if "condition" in low and not aspecty:
        return ("eBay needs more condition detail for this category. Try a different "
                "condition choice. Details: " + msg[:160] + code + params_text)
    if "categor" in low and not aspecty:
        return ("eBay did not accept that category. Tap Suggest next to the category "
                "field and pick one from the list. Details: " + msg[:160] + code + params_text)
    if "image" in low and not aspecty:
        return ("eBay rejected a photo. Make sure every photo is a normal JPG under "
                "12 MB. Details: " + msg[:160] + code + params_text)
    if "title" in low and not aspecty:
        return ("eBay did not accept the title. Keep it under 80 characters with no "
                "strange symbols. Details: " + msg[:160] + code + params_text)
    if resp.status_code in (401, 403):
        return ("eBay refused the sign-in for this action. Tap Connect eBay again in "
                "this browser, then retry." + params_text + code)
    return ("eBay said" + (f" (error {err_id})" if err_id else "") + ": " +
            (msg[:220] if msg else f"error {resp.status_code}") + params_text)


class _EbayApiError(RuntimeError):
    """An eBay HTTP error with its status + errorId attached (v32).
    Still a RuntimeError, so every existing handler keeps catching it;
    new code (the v32 policy check) can tell a 403 (token lacks the
    sell.account scope) from a 404 (policy ID not found) without
    sniffing message text. Network failures stay plain RuntimeError
    (no status), so callers must use getattr(exc, "status", None)."""

    def __init__(self, message, status=None, error_id=""):
        super().__init__(message)
        self.status = status
        self.error_id = error_id


def _ebay_error_id(resp):
    """Best-effort errorId from an eBay error reply, "" when unparseable.
    Used only to attach to _EbayApiError; the surfaced message text
    still comes from _plain_ebay_error, unchanged."""
    try:
        errs = resp.json().get("errors") or []
        return str(errs[0].get("errorId", "")) if errs else ""
    except (ValueError, AttributeError):
        return ""


def _ebay_call(method, path, token, payload=None):
    try:
        resp = requests.request(method, EBAY_API + path,
                                headers={"Authorization": "Bearer " + token,
                                         "Content-Type": "application/json",
                                         # v30 (audit F1): eBay requires
                                         # Content-Language on Inventory calls.
                                         "Content-Language": "en-US"},
                                json=payload, timeout=60)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not reach eBay: {exc}")
    if resp.status_code == 401:
        _clear_ebay_tokens()
        raise _EbayApiError(
            "Your eBay sign-in stopped working. Tap Connect eBay to sign in again.",
            status=401, error_id=_ebay_error_id(resp))
    if resp.status_code == 403:
        # v30 (audit F7): do NOT clear on 403 — a scope error is not fixed
        # by reconnecting with the same scopes. Surface eBay's message +
        # errorId (including the 190013 permission naming in
        # _plain_ebay_error) instead.
        raise _EbayApiError(_plain_ebay_error(resp),
                            status=403, error_id=_ebay_error_id(resp))
    if resp.status_code >= 400:
        raise _EbayApiError(_plain_ebay_error(resp),
                            status=resp.status_code,
                            error_id=_ebay_error_id(resp))
    if resp.status_code == 204 or not resp.text.strip():
        return {}
    try:
        return resp.json()
    except ValueError:
        return {}


def _resp_bytes(resp):
    """Raw reply body as bytes. ElementTree parses bytes correctly even
    with a BOM or an encoding declaration; parsing str can fail on
    exactly those quirks, which is what hid eBay's real reply here."""
    raw = resp.content
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, str):
        return raw.encode("utf-8", "replace")
    return b""


def _media_api_error(resp, token):
    """Error text for the Media API. v30 (audit F8): extract eBay's message
    + errorId when parseable, so the failure names its code; fall back to
    the raw snippet only when unparseable. The reply never contains our
    token or photo data (those went in the request, not the reply), but
    the token is redacted from the fallback snippet anyway so it can never
    leak into a surfaced message."""
    try:
        body = resp.json()
        errs = body.get("errors") or []
        msg = errs[0].get("message", "") if errs else ""
        err_id = str(errs[0].get("errorId", "")) if errs else ""
    except ValueError:
        msg, err_id = "", ""
    if msg or err_id:
        code = f" (error {err_id})" if err_id else ""
        if msg:
            return f"eBay photo service said{code}: {msg[:220]}"
        return (f"eBay photo service answered with error {resp.status_code}"
                f"{code}.")
    text = _resp_bytes(resp).decode("utf-8", "replace").strip()
    if token:
        text = text.replace(token, "[removed]")
    snippet = (": " + text[:300]) if text else ""
    return (f"eBay photo service answered with error {resp.status_code}"
            f"{snippet}.")


def _picture_content_type(raw, photo_path):
    """Detect an image Content-Type from magic bytes, falling back to
    the file extension, then image/jpeg."""
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:2] == b"BM":
        return "image/bmp"
    if raw[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    ext = os.path.splitext(photo_path)[1].lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
            ".tif": "image/tiff", ".tiff": "image/tiff"}.get(ext, "image/jpeg")


def _ebay_upload_picture(photo_path, token):
    """Upload one photo to eBay's Media API (create_image_from_file) and
    return the EPS imageUrl for the listing's imageUrls.

    This replaces the decommissioned Trading API call
    UploadSiteHostedPictures (dead Sept 30, 2026): that call answers a
    plain gateway 404 for every request format now, so no Trading upload
    path remains. Request: POST apim.ebay.com/commerce/media/v1_beta/
    image/create_image_from_file, Bearer user token (sell.inventory
    scope), multipart/form-data with form key "image" = the photo's raw
    bytes, no JSON payload. Response: 201 Created; the create body holds
    imageUrl + expirationDate, and imageUrl is the address that goes in
    the listing — NEVER the Location header URI or the bare image_id
    (those are not listing image URLs). If the create body has no
    imageUrl, fall back to GET image/{id} from the Location header and
    use that response's imageUrl. If both fail, raise naming what was
    missing — never proceed with a bad URL.

    Error handling (v25 pattern, adapted): one automatic retry on
    5xx/empty-body only, never on 4xx or a parsed error; 401/403 clears
    the tokens and tells him to reconnect (a 403 naming error 190013
    means the token lacks the sell.inventory photo permission, said
    plainly). Photo bytes and the token never appear in a message."""
    with open(photo_path, "rb") as f:
        raw = f.read()
    filename = os.path.basename(photo_path) or "photo.jpg"
    content_type = _picture_content_type(raw, photo_path)
    for attempt in range(2):
        try:
            resp = requests.post(
                EBAY_MEDIA_API + "/image/create_image_from_file",
                headers={"Authorization": "Bearer " + token},
                files={"image": (filename, raw, content_type)},
                timeout=120)
        except requests.RequestException as exc:
            raise RuntimeError(f"Could not reach eBay photo service: {exc}")
        if resp.status_code >= 500:
            if attempt == 0:
                continue
            raise RuntimeError(_media_api_error(resp, token))
        if resp.status_code in (401, 403):
            _clear_ebay_tokens()
            detail = _resp_bytes(resp).decode("utf-8", "replace")
            if resp.status_code == 403 and ("190013" in detail
                                            or "nauthorized" in detail.lower()):
                raise RuntimeError(
                    "Your eBay sign-in is missing the photo permission "
                    "(sell.inventory). Tap Connect eBay to grant it.")
            raise RuntimeError(
                "Your eBay sign-in stopped working. "
                "Tap Connect eBay to sign in again.")
        if resp.status_code == 201:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            url = (body.get("imageUrl") or "").strip() if isinstance(body, dict) else ""
            if url:
                return url
            # Fallback: resolve the image id from the Location header.
            loc = (resp.headers or {}).get("Location", "") or ""
            image_id = loc.rstrip("/").rsplit("/", 1)[-1] if loc else ""
            if image_id:
                try:
                    got = requests.get(
                        EBAY_MEDIA_API + "/image/" + image_id,
                        headers={"Authorization": "Bearer " + token},
                        timeout=60)
                except requests.RequestException:
                    got = None
                if got is not None and got.status_code == 200:
                    try:
                        got_body = got.json()
                    except ValueError:
                        got_body = {}
                    url = (got_body.get("imageUrl") or "").strip() \
                        if isinstance(got_body, dict) else ""
                    if url:
                        return url
            raise RuntimeError(
                "eBay accepted the photo but did not return its address. "
                "Try again.")
        # Any other status: a 4xx is a real rejection (never retried); an
        # empty body is treated as transient and retried once.
        if not _resp_bytes(resp).strip():
            if attempt == 0:
                continue
        raise RuntimeError(_media_api_error(resp, token))
    raise RuntimeError("eBay photo service did not answer. Try again.")


def _app_token():
    """Client-credentials token for the taxonomy (category) API. Cached in memory."""
    if _app_token_cache.get("expires_at", 0) > time.time() + 60:
        return _app_token_cache["token"]
    if not _ebay_configured():
        raise RuntimeError("eBay is not set up yet (setup guide: Connect eBay).")
    try:
        resp = requests.post(
            EBAY_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Authorization": _basic_auth_header()},
            data={"grant_type": "client_credentials",
                  "scope": "https://api.ebay.com/oauth/api_scope"},
            timeout=30)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not reach eBay: {exc}")
    if resp.status_code != 200:
        raise RuntimeError("eBay rejected the app keys. Check EBAY_CLIENT_ID and "
                           "EBAY_CLIENT_SECRET in .env.")
    body = resp.json()
    _app_token_cache["token"] = body["access_token"]
    _app_token_cache["expires_at"] = time.time() + int(body.get("expires_in", 7200)) - 60
    return _app_token_cache["token"]


def _find_category_ids(node, out):
    """Walk a taxonomy response looking for category id/name pairs."""
    if isinstance(node, dict):
        cid = node.get("categoryId")
        cname = node.get("categoryName")
        if cid and cname:
            out.append((str(cid), str(cname)))
        for v in node.values():
            _find_category_ids(v, out)
    elif isinstance(node, list):
        for v in node:
            _find_category_ids(v, out)


# v8: cache of category_id -> (expires_at, (required, recommended)). Aspects
# change rarely; a day-long cache keeps publish fast and avoids hammering eBay.
_aspects_cache = {}


def _category_aspects(category_id):
    """Required/recommended item specifics for a category via the Taxonomy API.

    Returns (required, recommended) where each is a list of
    {"name": str, "values": [str]}. Returns (None, None) when eBay can't be
    reached or the response is unusable — callers must fall back to sending
    what they have instead of blocking the user.
    """
    cid = str(category_id).strip()
    if not cid:
        return None, None
    hit = _aspects_cache.get(cid)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        token = _app_token()
        resp = requests.get(
            EBAY_API + "/commerce/taxonomy/v1/category_tree/0/"
            "get_item_aspects_for_category",
            headers={"Authorization": "Bearer " + token},
            params={"category_id": cid},
            timeout=30)
    except (requests.RequestException, RuntimeError):
        return None, None
    if resp.status_code != 200:
        return None, None
    required, recommended = [], []
    try:
        for a in resp.json().get("aspects", []):
            if not isinstance(a, dict):
                continue
            name = str(a.get("localizedAspectName", "")).strip()
            if not name:
                continue
            con = a.get("aspectConstraint") or {}
            values = []
            for x in (a.get("aspectValues") or []):
                if isinstance(x, dict):
                    v = str(x.get("localizedValue", "")).strip()
                    if v:
                        values.append(v)
            item = {"name": name, "values": values[:50]}
            if con.get("aspectRequired"):
                required.append(item)
            else:
                recommended.append(item)
    except (AttributeError, TypeError, ValueError):
        return None, None
    _aspects_cache[cid] = (time.time() + 86400, (required, recommended))
    return required, recommended


_conditions_cache = {}


def _category_conditions(category_id):
    """v35: conditions a category allows, via the Metadata API's
    getItemConditionPolicies (official: supported condition values vary
    by category; the call returns numeric IDs that map to ConditionEnum
    values via CONDITION_ID_TO_ENUM).

    Returns (allowed_enums, condition_required) where allowed_enums is
    a list of ConditionEnum strings in official-table order. Returns
    (None, None) when eBay can't be reached, the token is rejected, or
    the response is unusable — callers must fall back to the static
    list + a plain hint instead of blocking the user. The app (client
    credentials) token is used, like the Taxonomy aspects fetch; the
    method's OpenAPI security block is the base scope, which that token
    carries. Cached 24 hours per category, like aspects.
    """
    cid = str(category_id).strip()
    if not cid:
        return None, None
    hit = _conditions_cache.get(cid)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        token = _app_token()
        resp = requests.get(
            EBAY_API + "/sell/metadata/v1/marketplace/EBAY_US/"
            "get_item_condition_policies",
            headers={"Authorization": "Bearer " + token},
            params={"filter": "categoryIds:" + cid},
            timeout=30)
    except (requests.RequestException, RuntimeError):
        return None, None
    if resp.status_code != 200:
        return None, None
    try:
        body = resp.json()
        policies = body.get("itemConditionPolicies") or []
        entry = None
        for p in policies:
            if isinstance(p, dict) and str(p.get("categoryId", "")).strip() == cid:
                entry = p
                break
        if entry is None:
            return None, None
        enums = []
        for c in (entry.get("itemConditions") or []):
            if not isinstance(c, dict):
                continue
            try:
                num = int(c.get("conditionId"))
            except (TypeError, ValueError):
                continue
            enum = CONDITION_ID_TO_ENUM.get(num)
            if enum and enum not in enums:
                enums.append(enum)
        if not enums:
            return None, None
        result = (enums, bool(entry.get("itemConditionRequired")))
    except (AttributeError, TypeError, ValueError):
        return None, None
    _conditions_cache[cid] = (time.time() + 86400, result)
    return result


# v69: cache of category_id -> (expires_at, is_leaf or None). A category
# is a leaf (final) when the Taxonomy API's subtree for it has no child
# nodes. eBay only accepts leaf categories for a listing, and a parent
# saved into a draft is refused at publish with error 25005 — the live
# v1.66 failure on his Quest 3S draft (184645, "Standalone VR Headsets",
# a parent). Cached 24 hours per category, like aspects and conditions.
_leaf_cache = {}


def _category_is_leaf(category_id):
    """True when the category is a final (leaf) category, False when it
    is a parent or eBay does not know it at all, None when eBay could
    not be reached or the response was unusable — callers must fall
    back to letting eBay decide at publish instead of blocking the user
    on a failed check. Uses get_category_subtree: a leaf's subtree
    holds only that node (no childCategoryTreeNodes); a parent's holds
    its children. A 400/404 means the id is not a usable category at
    all, so that is False, not None. None is never cached, so a
    transient failure retries on the next check.
    """
    cid = str(category_id).strip()
    if not cid:
        return None
    hit = _leaf_cache.get(cid)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        token = _app_token()
        resp = requests.get(
            EBAY_API + "/commerce/taxonomy/v1/category_tree/0/"
            "get_category_subtree",
            headers={"Authorization": "Bearer " + token},
            params={"category_id": cid},
            timeout=30)
    except (requests.RequestException, RuntimeError):
        return None
    if resp.status_code in (400, 404):
        _leaf_cache[cid] = (time.time() + 86400, False)
        return False
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
        node = body.get("categoryTreeNode") \
            if isinstance(body, dict) else None
        if not isinstance(node, dict):
            node = body
        if not isinstance(node, dict):
            return None
        children = node.get("childCategoryTreeNodes")
        result = not children
    except (AttributeError, TypeError, ValueError):
        return None
    _leaf_cache[cid] = (time.time() + 86400, result)
    return result


def _suggestion_leaf_categories(payload):
    """Leaf categories from a get_category_suggestions response, as a
    list of (id, name) in eBay's order, deduped. eBay's own docs say the
    call returns leaf nodes, and each suggestion carries its ancestor
    nodes (categoryTreeNodeAncestors) with their own ids — so the
    suggestions themselves are read from categorySuggestions[].category
    and the ancestors are never collected. The old recursive walk over
    the whole response collected every ancestor id as a pick, which is
    how three Suggest picks in a row were all parents (live v1.66).
    Returns [] when the shape is unexpected; the caller falls back to
    the walk plus a leaf check instead of offering nothing.
    """
    out, seen = [], set()
    if not isinstance(payload, dict):
        return out
    for s in (payload.get("categorySuggestions") or []):
        if not isinstance(s, dict):
            continue
        cat = s.get("category") or {}
        if not isinstance(cat, dict):
            continue
        cid = str(cat.get("categoryId", "")).strip()
        cname = str(cat.get("categoryName", "")).strip()
        if cid and cname and cid not in seen:
            seen.add(cid)
            out.append((cid, cname))
    return out


def _normalize_brand(attributes):
    """Map a Brand of "Unknown" to eBay's "Unbranded". Pure function.

    v68: the AI writes "Unknown" when it cannot tell the brand, and
    eBay's word for a brand-less item is "Unbranded" — "Unknown" was
    dropped before publish and flagged missing by the check, which
    blocked the listing. Only Brand maps: an empty Brand stays empty
    (unidentified is not the same as brand-less), and "Unknown" is
    still dropped for every other aspect. Returns a new dict.
    """
    out = {}
    for k, v in (attributes or {}).items():
        if str(k).strip().lower() == "brand" and str(v).strip().lower() == "unknown":
            out[k] = "Unbranded"
        else:
            out[k] = v
    return out


def _clean_aspects(attributes):
    """Drop empty and 'Unknown' aspect values before sending to eBay.

    The AI is told to write "Unknown" instead of guessing; eBay gets no value
    at all in that case rather than the literal word "Unknown". One
    exception, v68: a Brand of "Unknown" is sent as "Unbranded",
    eBay's word for a brand-less item, instead of being dropped —
    dropping it made eBay refuse the listing for a missing Brand.
    The 500 cap here is only a safety net, not eBay's limit: eBay caps
    each value at 65 characters, and that is enforced (with a
    plain-words message, never a silent truncation) in
    _listing_readiness — see v51.
    """
    out = {}
    for k, v in (attributes or {}).items():
        k = str(k).strip()
        v = str(v).strip()
        if not k or not v:
            continue
        if v.lower() == "unknown":
            if k.lower() == "brand":
                out[k[:40]] = ["Unbranded"]
            continue
        out[k[:40]] = [v[:500]]
    return out


def _missing_required_aspects(attributes, required):
    """Names of required aspects with no real value. Pure function, tested."""
    missing = []
    for a in required or []:
        name = a.get("name", "") if isinstance(a, dict) else str(a)
        v = str((attributes or {}).get(name, "")).strip()
        if not v:
            missing.append(name)
        elif v.lower() == "unknown" and name.strip().lower() != "brand":
            # v68: a Brand of "Unknown" is eBay's "Unbranded" (a
            # brand-less item), so it satisfies a required Brand.
            # "Unknown" still counts as missing for every other aspect.
            missing.append(name)
    return missing


def _parse_money(raw):
    """Parse a price string to a rounded float, or None if blank/invalid.

    Pure function, tested. Accepts "$25", "25.00", "1,299.99".
    """
    s = str(raw or "").strip().replace("$", "").replace(",", "")
    if not s:
        return None
    try:
        v = round(float(s), 2)
    except ValueError:
        return None
    return v if v > 0 else None


def _parse_quantity(raw):
    """Parse a quantity string to a whole number >= 1, or (None, error).

    Pure function, tested. A quantity is how many of the item he has
    to sell, so it is always a whole number of 1 or more: blank, zero,
    negative, fractional ("2.5", "3.0"), and non-numeric values are
    all invalid. The caller decides the default when no quantity was
    ever set — an old draft carries no quantity key and publishes as
    1 — this helper only judges a value that is actually there.
    """
    s = str(raw or "").strip()
    if not s:
        return None, "Enter a whole number of 1 or more for the quantity."
    try:
        v = int(s, 10)
    except ValueError:
        return None, "Enter a whole number of 1 or more for the quantity."
    if v < 1:
        return None, "Enter a whole number of 1 or more for the quantity."
    return v, None


def _best_offer_terms(enabled, decline_raw, accept_raw, price_val):
    """Build listingPolicies.bestOfferTerms, or (None, error) on bad input.

    Pure function, tested. Field placement verified against eBay's Sell
    Inventory docs (via the Microsoft eBay connector reference, since
    developer.ebay.com is unreachable from here): bestOfferTerms lives
    INSIDE listingPolicies, with bestOfferEnabled / autoDeclinePrice /
    autoAcceptPrice. eBay requires auto-accept to be strictly greater than
    auto-decline, and both below the listing price. Toggle off (or all blank)
    returns (None, None): today's behavior, unchanged.
    """
    if not enabled:
        return None, None
    has_decline = bool(str(decline_raw or "").strip())
    has_accept = bool(str(accept_raw or "").strip())
    decline = _parse_money(decline_raw)
    accept = _parse_money(accept_raw)
    if has_decline and decline is None:
        return None, ("The auto-decline price isn't a valid amount. "
                      "Clear it or type a number like 25.00.")
    if has_accept and accept is None:
        return None, ("The auto-accept price isn't a valid amount. "
                      "Clear it or type a number like 40.00.")
    if decline is not None and decline >= price_val:
        return None, ("The auto-decline price has to be below your listing "
                      "price, or eBay will reject the listing.")
    if accept is not None and accept >= price_val:
        return None, ("The auto-accept price has to be below your listing "
                      "price, or eBay will reject the listing.")
    if decline is not None and accept is not None and accept <= decline:
        return None, ("The auto-accept price has to be higher than the "
                      "auto-decline price.")
    terms = {"bestOfferEnabled": True}
    if decline is not None:
        terms["autoDeclinePrice"] = {"currency": "USD",
                                     "value": f"{decline:.2f}"}
    if accept is not None:
        terms["autoAcceptPrice"] = {"currency": "USD",
                                    "value": f"{accept:.2f}"}
    return terms, None


def _canonical_money_value(raw):
    """v70: canonical money string for offer snapshot comparisons.

    The createOffer payload formats the price with "%.2f"; recording
    and comparing that same form means 10, "10.0", and "10.00" are
    one value, while a real price change is always caught. Returns
    None for a blank or invalid value.
    """
    value = _parse_money(raw)
    return f"{value:.2f}" if value is not None else None


def _offer_description_hash(text):
    """v70: hash of the listingDescription actually sent in an offer.

    The description can be long, so the draft records its sha256
    (the v57 photo-hash precedent) instead of another copy of the
    words. Any edit to the description, including the condition
    note built into it, changes the hash.
    """
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _canonical_best_offer_terms(terms):
    """v70: canonical Best Offer terms for snapshot comparisons.

    None is the off state and is a real recorded value, distinct
    from an old draft that recorded nothing. A present terms dict
    is reduced to the enabled flag plus canonical auto prices, so
    key order and money formatting cannot cause a false discard.
    False marks a malformed value; it never equals a valid current
    value, so a corrupt record discards instead of reusing blindly.
    """
    if terms is None:
        return None
    if not isinstance(terms, dict):
        return False
    if terms.get("bestOfferEnabled") is False:
        return None
    out = {"bestOfferEnabled": True}
    for key in ("autoDeclinePrice", "autoAcceptPrice"):
        raw = terms.get(key)
        if raw is None:
            continue
        if not isinstance(raw, dict):
            return False
        value = _canonical_money_value(raw.get("value"))
        if value is None:
            return False
        out[key] = {
            "currency": str(raw.get("currency") or "USD").strip().upper(),
            "value": value,
        }
    return out


@app.route("/api/ebay/status")
def api_ebay_status():
    toks = _load_ebay_tokens()
    return jsonify({
        "ebay_configured": _ebay_configured(),
        "connected": bool(toks and toks.get("refresh_token")),
        # v22: the sign-in name (RuName) currently in use, shown on the
        # connect area so it is never hidden again. A RuName is a public
        # identifier (it appears in every authorize URL), not a secret;
        # the Client Secret is never exposed here.
        "runame": EBAY_RUNAME,
        "policies_configured": bool(EBAY_FULFILLMENT_POLICY_ID and EBAY_PAYMENT_POLICY_ID
                                    and EBAY_RETURN_POLICY_ID),
        "policy_defaults": {
            "fulfillment": EBAY_FULFILLMENT_POLICY_ID,
            "payment": EBAY_PAYMENT_POLICY_ID,
            "return": EBAY_RETURN_POLICY_ID,
        },
        "conditions": [{"value": v, "label": l} for v, l in CONDITIONS],
    })


@app.route("/api/ebay/connect")
def api_ebay_connect():
    # The eBay sign-in must finish in the browser on the device running the app
    # (the RuName's auth accepted URL is the https localhost callback; the
    # app's WebView rewrites it to http so Flask receives it). Refuse
    # other hosts in plain words.
    host = (request.host or "").split(":")[0].strip().lower()
    if host not in ("localhost", "127.0.0.1", "::1"):
        return ("To connect eBay, open http://localhost:5050 in the browser on "
                "the device running the app. It will not work from another "
                "device."), 400
    if not _ebay_configured():
        return ("eBay is not set up yet. Add EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, "
                "and EBAY_RUNAME to .env first (setup guide: Connect eBay)."), 400
    state = uuid.uuid4().hex
    _oauth_states[state] = time.time()
    params = urlencode({
        "client_id": EBAY_CLIENT_ID,
        "redirect_uri": EBAY_RUNAME,
        "response_type": "code",
        "scope": EBAY_SCOPES,
        "state": state,
    })
    return redirect(EBAY_AUTH_URL + "?" + params)


@app.route("/api/ebay/callback")
def api_ebay_callback():
    code = request.args.get("code", "")
    state = request.args.get("state", "")
    created = _oauth_states.pop(state, 0)
    if not code or not created or time.time() - created > 600:
        return redirect("/?ebay=error")
    try:
        resp = requests.post(
            EBAY_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Authorization": _basic_auth_header()},
            data={"grant_type": "authorization_code",
                  "code": code,
                  "redirect_uri": EBAY_RUNAME},
            timeout=30)
    except requests.RequestException:
        return redirect("/?ebay=error")
    if resp.status_code != 200:
        return redirect("/?ebay=error")
    body = resp.json()
    _save_ebay_tokens({
        "access_token": body["access_token"],
        "refresh_token": body.get("refresh_token", ""),
        "expires_at": time.time() + int(body.get("expires_in", 7200)) - 60,
    })
    return redirect("/?ebay=connected")


@app.route("/api/ebay/disconnect", methods=["POST"])
def api_ebay_disconnect():
    _clear_ebay_tokens()
    return jsonify({"ok": True})


@app.route("/api/ebay/category-suggest", methods=["POST"])
def api_ebay_category_suggest():
    body = request.get_json(force=True) or {}
    q = str(body.get("q", "")).strip()
    if not q:
        return jsonify({"error": "Type a few words of the title first."}), 400
    try:
        token = _app_token()
        resp = requests.get(
            EBAY_API + "/commerce/taxonomy/v1/category_tree/0/get_category_suggestions",
            headers={"Authorization": "Bearer " + token},
            params={"q": q[:100]},
            timeout=30)
    except requests.RequestException as exc:
        return jsonify({"error": f"Could not reach eBay: {exc}"}), 502
    if resp.status_code != 200:
        return jsonify({"error": _plain_ebay_error(resp)}), 502
    # v69: only leaf categories are offered. The suggestions themselves
    # are the leaves (eBay's docs guarantee it); the ancestors riding
    # along in the response must never become picks — the old walk
    # collected them, and three Suggest picks in a row were all parents
    # (live v1.66, error 25005 at publish). If the shape is ever
    # unexpected and no suggestions parse out, fall back to the walk
    # with each id verified as a leaf, so a strange response still
    # offers leaves instead of nothing or parents.
    payload = resp.json()
    found = _suggestion_leaf_categories(payload)
    if not found:
        walked, seen = [], set()
        _find_category_ids(payload, walked)
        for cid, cname in walked:
            if cid not in seen:
                seen.add(cid)
                if _category_is_leaf(cid) is True:
                    found.append((cid, cname))
    suggestions = [{"id": cid, "name": cname} for cid, cname in found[:12]]
    return jsonify({"suggestions": suggestions})


@app.route("/api/ebay/category-leaf", methods=["GET"])
def api_ebay_category_leaf():
    """Is this category a final (leaf) one? Used by the listing page
    to flag a saved or typed category the moment it is set, instead of
    waiting for eBay to refuse it at publish (error 25005).

    Returns {"category_id": ..., "is_leaf": true|false|null}; null means
    eBay could not be reached or the answer was unusable, and the page
    stays quiet — the pre-publish check is the backstop, and it notes
    the failed check rather than blocking.
    """
    category_id = str(request.args.get("category_id", "") or "").strip()
    if not category_id:
        return jsonify({"error": "Pick an eBay category first."}), 400
    return jsonify({"category_id": category_id,
                    "is_leaf": _category_is_leaf(category_id)})


@app.route("/api/ebay/category-aspects", methods=["POST"])
def api_ebay_category_aspects():
    """Item specifics eBay wants for a category (required + recommended).

    Used by the listing page to render mandatory fields. Never errors hard:
    when eBay can't be reached the UI falls back to today's behavior.
    """
    body = request.get_json(force=True) or {}
    category_id = str(body.get("category_id", "")).strip()
    if not category_id:
        return jsonify({"error": "Pick an eBay category first."}), 400
    required, recommended = _category_aspects(category_id)
    if required is None:
        return jsonify({"required": [], "recommended": [],
                        "unavailable": True}), 200
    return jsonify({"required": required, "recommended": recommended,
                    "unavailable": False})


class _PublishValidationError(RuntimeError):
    """A publish failure the user can fix (missing field, bad value).
    The single-publish wrapper maps these to 400; anything else is 502."""


class _NeedsShipFromAddress(RuntimeError):
    """The account has no inventory location and the caller supplied no
    ship-from address to create one with. The publish wrappers map this
    to a needs_ship_from signal so the app can show the address form
    instead of a dead-end error — never a 400/502 failure."""


# v31: the merchant location key used when the app creates the shop
# location from the address the seller types once in the app. eBay caps
# the key at 36 characters (per its own Inventory docs) and the key can
# never be changed once set, so a short, stable, generic key is used.
# The key is not personal data; the address itself is never stored here.
SHIP_FROM_LOCATION_KEY = "home"


class _EbayAuthError(RuntimeError):
    """The eBay sign-in itself failed (not connected, expired). The
    wrapper maps these to 400, exactly like the old publish code did
    for its token-fetch step."""


def _validate_ship_from(raw):
    """Clean a ship-from address the seller typed in the app into eBay's
    Address shape. Country is always US (the app only lists on EBAY_US),
    whatever the caller passed. Raises _PublishValidationError on any
    missing or malformed field, in plain words. The address is never
    logged, saved to a file, or put in a draft, preset, or .env — eBay
    holds the location after creation, and later publishes find it via
    GET, so the app needs the address for this one call only."""
    if not isinstance(raw, dict):
        raise _PublishValidationError(
            "Fill in the ship-from address first.")
    street = str(raw.get("street", "") or "").strip()
    city = str(raw.get("city", "") or "").strip()
    state = str(raw.get("state", "") or "").strip().upper()
    zip_code = re.sub(r"\s+", "", str(raw.get("zip", "") or ""))
    if not street or not city or not state or not zip_code:
        raise _PublishValidationError(
            "Fill in all four: street, city, state, ZIP code.")
    if not re.fullmatch(r"[A-Z]{2}", state):
        raise _PublishValidationError(
            "Use the 2-letter state code, e.g. TX.")
    if not re.fullmatch(r"\d{5}(-\d{4})?", zip_code):
        raise _PublishValidationError(
            "Enter a 5-digit ZIP code.")
    return {"addressLine1": street, "city": city,
            "stateOrProvince": state, "postalCode": zip_code,
            "country": "US"}


def _create_merchant_location(token, address):
    """Create the shop location (v31, eBay createInventoryLocation:
    POST /sell/inventory/v1/location/{merchantLocationKey}). Per eBay's
    own Inventory docs, only the seller-defined key and a physical
    location are required at first creation, and a WAREHOUSE location
    (traditional shipping, which is this seller's case) needs postalCode
    + country, or city + stateOrProvince + country — the form supplies
    all of them. Locations are enabled by default, so no status field is
    sent. Success is 204 No Content, which _ebay_call already maps to {}.
    If the create fails but a location now exists (the create landed
    while its reply was lost, or the key already exists), use that
    location instead of failing; otherwise re-raise eBay's own
    message + errorId."""
    body = {"name": "Home",
            "locationTypes": ["WAREHOUSE"],
            "location": {"address": address}}
    try:
        _ebay_call("POST",
                   f"/sell/inventory/v1/location/{SHIP_FROM_LOCATION_KEY}",
                   token, body)
    except RuntimeError as exc:
        try:
            existing = _ebay_call("GET", "/sell/inventory/v1/location",
                                  token)
        except RuntimeError:
            raise exc
        locations = existing.get("locations") \
            if isinstance(existing, dict) else None
        if locations:
            key = (locations[0].get("merchantLocationKey") or "").strip()
            if key:
                return key
        raise exc
    return SHIP_FROM_LOCATION_KEY


def _resolve_merchant_location_key(token, ship_from=None):
    """Merchant location key for the offer (v30, audit F2; v31 creation).
    eBay requires an inventory location to publish an offer. Pin:
    EBAY_MERCHANT_LOCATION_KEY in .env wins (for sellers with several
    locations); otherwise use the first location on the account. When
    the list is empty and the caller supplied a ship-from address typed
    once in the app, create the location and return its key; without an
    address, raise _NeedsShipFromAddress so the app shows the form.
    Never invent an address, never proceed to publish without one."""
    if EBAY_MERCHANT_LOCATION_KEY:
        return EBAY_MERCHANT_LOCATION_KEY
    body = _ebay_call("GET", "/sell/inventory/v1/location", token)
    locations = body.get("locations") if isinstance(body, dict) else None
    if locations:
        key = (locations[0].get("merchantLocationKey") or "").strip()
        if key:
            return key
    if ship_from is not None:
        address = _validate_ship_from(ship_from)
        return _create_merchant_location(token, address)
    raise _NeedsShipFromAddress(
        "No shop location found on your eBay account yet. Enter the "
        "address you ship from below and the app will create one, "
        "then list.")


class _NeedsScopeReconnect(RuntimeError):
    """The stored token was granted before sell.account was added, so
    the Account API policy read answers 403. The fix is one fresh
    consent (a refresh can never add a scope). The wrappers map this to
    a needs_scope_reconnect signal + the plain message — never a blind
    token wipe (v30 audit F7: a 403 surfaces, it does not clear)."""


class _NeedsFulfillmentPolicyChoice(RuntimeError):
    """The shipping policy ID the publish would send is unusable (not
    found, or for another marketplace, or offering no shippable domestic
    service). Carries the account's current EBAY_US fulfillment policies
    (plain dicts: id, name, cost_type, marketplace) so the app can offer
    a one-tap pick instead of a dead-end error. Policy IDs are seller
    config, not secrets — the status endpoint already exposes them.

    v35: also carries `problems` — compliance problems found alongside
    the unusable policy (e.g. a bad condition), so the pick screen can
    show them too instead of surfacing one wall at a time.
    """

    def __init__(self, message, policies, problems=None):
        super().__init__(message)
        self.policies = policies
        self.problems = list(problems or [])


def _policy_domestic_option(policy):
    """v50: the DOMESTIC shipping option of a FulfillmentPolicy dict,
    or None when the policy has no domestic option at all (local
    pickup only). Only the domestic option decides whether a US
    listing ships."""
    if not isinstance(policy, dict):
        return None
    for opt in policy.get("shippingOptions") or []:
        if isinstance(opt, dict) \
                and str(opt.get("optionType", "")).upper() == "DOMESTIC":
            return opt
    return None


def _policy_cost_type(policy):
    """'CALCULATED', 'FLAT_RATE', 'NOT_SPECIFIED', or None, from a
    FulfillmentPolicy dict (official Account API type: each
    ShippingOption's costType says whether flat-rate or calculated
    shipping is used). Only the DOMESTIC option decides: the app only
    lists in the US, so an international option never stands in for a
    missing domestic service. None means the policy has no domestic
    option at all."""
    if not isinstance(policy, dict):
        return None
    opts = policy.get("shippingOptions") or []
    for opt in opts:
        if isinstance(opt, dict) \
                and str(opt.get("optionType", "")).upper() == "DOMESTIC":
            ct = str(opt.get("costType", "") or "").strip().upper()
            if ct:
                return ct
    return None


def _policy_pick_entry(policy):
    """One pick-list row for a FulfillmentPolicy dict."""
    service_code = _policy_first_domestic_service(policy)
    return {"id": str(policy.get("fulfillmentPolicyId", "") or "").strip(),
            "name": str(policy.get("name", "") or "").strip(),
            "cost_type": _policy_cost_type(policy),
            "marketplace": str(policy.get("marketplaceId", "") or "").strip(),
            # v41: localPickup flag so the chooser can label a
            # pickup-only policy (which has no cost type) honestly
            # instead of "Unknown type." The gate still reads the raw
            # policy dict, so this display flag changes no gate logic.
            "local_pickup": bool(policy.get("localPickup")),
            # v42: first domestic service + its carrier, so the
            # listing page can show which carrier/service a saved
            # policy uses and keep the carrier picker in sync with
            # the policy dropdown. Display only; the gate still reads
            # the raw policy dict.
            "service_code": service_code,
            "carrier": _carrier_for_service_code(service_code) or ""}


def _read_fulfillment_policy(token, policy_id):
    """Return (matched_policy_or_None, current_EBAY_US_policies).

    Single read first (GET /sell/account/v1/fulfillment_policy/{id});
    on any miss (404 or an empty body) fall back to the EBAY_US list
    (GET .../fulfillment_policy?marketplace_id=EBAY_US) and match by ID
    there. A 403 on either call means the token lacks sell.account and
    raises _NeedsScopeReconnect. Network failures propagate untouched
    (never misread as "policy not found")."""
    try:
        body = _ebay_call(
            "GET", f"/sell/account/v1/fulfillment_policy/{policy_id}", token)
        if isinstance(body, dict) and body.get("fulfillmentPolicyId"):
            return body, None
    except _EbayApiError as exc:
        if exc.status == 403:
            raise _NeedsScopeReconnect(SCOPE_RECONNECT_MSG)
        # Any other single-read failure (404 included) falls through
        # to the list, which is the authoritative "does it exist" check.
    listing = None
    try:
        listing = _ebay_call(
            "GET",
            "/sell/account/v1/fulfillment_policy?marketplace_id=EBAY_US",
            token)
    except _EbayApiError as exc:
        if exc.status == 403:
            raise _NeedsScopeReconnect(SCOPE_RECONNECT_MSG)
        raise
    policies = []
    if isinstance(listing, dict):
        for p in (listing.get("fulfillmentPolicies") or []):
            if isinstance(p, dict):
                policies.append(p)
    for p in policies:
        if str(p.get("fulfillmentPolicyId", "")).strip() == policy_id:
            return p, policies
    return None, policies


def _validate_package(raw):
    """Clean a package weight + size block into eBay's
    packageWeightAndSize shape (official Inventory API model:
    dimensions {height, length, width, unit INCH} + weight {value,
    unit POUND/OUNCE}). Every field is required when any is given — a
    half-filled block is worse than none for calculated shipping — and
    nothing is ever defaulted or invented: the weight must be real.
    Generous sanity caps (150 lbs, 108 in) catch unit typos (grams typed
    as pounds) without blocking any real print parcel."""
    if not isinstance(raw, dict):
        raise _PublishValidationError(
            "Enter the package weight and dimensions.")
    weight_raw = str(raw.get("weight_value", "") or "").strip()
    unit = str(raw.get("weight_unit", "") or "").strip().upper()
    dims = {}
    for key in ("length", "width", "height"):
        dims[key] = str(raw.get(key, "") or "").strip()
    if not weight_raw or unit not in ("POUND", "OUNCE") \
            or not all(dims.values()):
        raise _PublishValidationError(
            "Enter the package weight (with pounds or ounces) and all "
            "three dimensions in inches.")
    try:
        weight = float(weight_raw)
        length = float(dims["length"])
        width = float(dims["width"])
        height = float(dims["height"])
    except ValueError:
        raise _PublishValidationError(
            "Package weight and dimensions must be numbers.")
    if not (weight > 0 and length > 0 and width > 0 and height > 0):
        raise _PublishValidationError(
            "Package weight and dimensions must be above zero.")
    pounds = weight if unit == "POUND" else weight / 16.0
    if pounds > 150 or length > 108 or width > 108 or height > 108:
        raise _PublishValidationError(
            "That weight or size looks too large — check the numbers.")
    return {"dimensions": {"height": height, "length": length,
                           "width": width, "unit": "INCH"},
            "weight": {"value": weight, "unit": unit}}


def _fmt_num(value):
    """A float as a short string ("2" not "2.0", "2.5" stays "2.5")."""
    return "%g" % value


def _parse_package_number(raw):
    """A package field as a float, None when empty. Raises
    _PublishValidationError when present but not a number, so a typo
    surfaces as a plain message instead of a silent zero."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        raise _PublishValidationError(
            "Package weight and dimensions must be numbers.")


def _package_from_lb_oz(raw):
    """v42: the listing-page weight boxes (pounds + ounces, the way a
    scale reads it) plus dimensions, into the canonical
    weight_value/unit shape the validator takes. `raw` carries
    package_weight_lb, package_weight_oz, package_length,
    package_width, package_height (strings, any may be empty).
    Returns None when nothing was entered at all; otherwise the
    canonical dict — a half-filled block is returned as-is, so the
    strict validator rejects it for calculated shipping while the
    lenient one tolerates it for flat. Pounds alone -> POUND; any
    ounces -> the exact total in OUNCE (2 lb 8 oz is 40 oz, never a
    rounded decimal)."""
    lb = _parse_package_number(raw.get("package_weight_lb", ""))
    oz = _parse_package_number(raw.get("package_weight_oz", ""))
    length = str(raw.get("package_length", "") or "").strip()
    width = str(raw.get("package_width", "") or "").strip()
    height = str(raw.get("package_height", "") or "").strip()
    if lb is None and oz is None and not length and not width and not height:
        return None
    if lb is None and oz is None:
        weight_value, weight_unit = "", ""
    elif oz is None:
        weight_value, weight_unit = _fmt_num(lb), "POUND"
    else:
        weight_value = _fmt_num((lb or 0.0) * 16.0 + oz)
        weight_unit = "OUNCE"
    return {"weight_value": weight_value, "weight_unit": weight_unit,
            "length": length, "width": width, "height": height}


def _validate_package_lenient(raw):
    """v42: flat/free check for a package block. Weight and dimensions
    are optional there — whatever the seller entered is saved for
    their records and labels, never sent to eBay — so a half-filled
    block is fine. Only garbage is flagged: a field that is not a
    number, a zero or negative number, or a value over the sanity
    caps (150 lbs, 108 in). Returns None; the block is never sent."""
    if not isinstance(raw, dict):
        return None
    weight_raw = str(raw.get("weight_value", "") or "").strip()
    unit = str(raw.get("weight_unit", "") or "").strip().upper()
    if weight_raw:
        try:
            weight = float(weight_raw)
        except ValueError:
            raise _PublishValidationError(
                "Package weight and dimensions must be numbers.")
        if not weight > 0:
            raise _PublishValidationError(
                "Package weight and dimensions must be above zero.")
        pounds = weight if unit == "POUND" else weight / 16.0
        if pounds > 150:
            raise _PublishValidationError(
                "That weight or size looks too large — check the numbers.")
    for key in ("length", "width", "height"):
        dim_raw = str(raw.get(key, "") or "").strip()
        if not dim_raw:
            continue
        try:
            dim = float(dim_raw)
        except ValueError:
            raise _PublishValidationError(
                "Package weight and dimensions must be numbers.")
        if not dim > 0:
            raise _PublishValidationError(
                "Package weight and dimensions must be above zero.")
        if dim > 108:
            raise _PublishValidationError(
                "That weight or size looks too large — check the numbers.")
    return None


def _check_fulfillment_policy(token, fulfillment_id, package):
    """Policy gate for a publish (v32, runs before offer creation).

    Returns (cost_type, package_block_or_None) where package_block is
    sent on the inventory item only for CALCULATED policies. Raises:
    _NeedsScopeReconnect (token lacks sell.account),
    _NeedsFulfillmentPolicyChoice (ID stale, wrong marketplace, or no
    shippable domestic service — with the current policies to pick
    from), or _PublishValidationError (CALCULATED policy with no package
    block, or a half-filled block). FLAT_RATE proceeds with no block
    (a flat price never uses weight, so an entered block is validated
    for typos but not sent)."""
    policy, policies = _read_fulfillment_policy(token, fulfillment_id)
    if policy is None:
        raise _NeedsFulfillmentPolicyChoice(
            "That shipping policy number is no longer on your eBay "
            "account. Pick one below.",
            [_policy_pick_entry(p) for p in (policies or [])])
    marketplace = str(policy.get("marketplaceId", "") or "").strip()
    if marketplace and marketplace != "EBAY_US":
        raise _NeedsFulfillmentPolicyChoice(
            f"That shipping policy is for {marketplace}, not EBAY_US. "
            "Pick one of your US shipping policies below.",
            [_policy_pick_entry(p) for p in (policies or [])])
    cost_type = _policy_cost_type(policy)
    # v50: a policy whose domestic option carries no shipping services
    # cannot ship anything — eBay fails it later with 25007. Flag it
    # here, before any photo work or offer creation, with the pick
    # signal. A policy with NO domestic option at all (local pickup
    # only) has no option to check, so it falls through to the
    # pickup-only message below.
    dom_opt = _policy_domestic_option(policy)
    if dom_opt is not None and not (dom_opt.get("shippingServices") or []):
        raise _NeedsFulfillmentPolicyChoice(
            "That shipping policy has no shipping services set. "
            "Pick a shipping policy below.",
            [_policy_pick_entry(p) for p in (policies or [])])
    # v35: a lone weight-unit default is not a package (see
    # _package_has_content) — treat it as no package, so the seller
    # hears "charges by weight" instead of a half-filled-fields error
    # for a section they never touched.
    if package is not None and not _package_has_content(package):
        package = None
    if cost_type == "CALCULATED":
        if package is None:
            raise _PublishValidationError(
                "Your shipping policy charges by weight, so eBay needs "
                "the package weight and dimensions. Enter them under "
                "Shipping, then list again.")
        return cost_type, _validate_package(package)
    if cost_type == "FLAT_RATE":
        if package is not None:
            # v42: flat rate never uses the weight, so a half-filled
            # block is fine — it is saved for the seller's records
            # and labels, not sent. Only garbage is flagged.
            _validate_package_lenient(package)
        return cost_type, None
    raise _NeedsFulfillmentPolicyChoice(
        "That shipping policy offers no shippable service (local pickup "
        "only, or no domestic option). Pick a shipping policy below.",
        [_policy_pick_entry(p) for p in (policies or [])])


def _package_has_content(raw):
    """v35: whether a package block carries anything the seller entered.
    The weight-unit dropdown always holds a value (OUNCE by default),
    so a lone unit must NOT count: a draft that only ever autosaved
    the unit is an empty package, not a half-filled one. Content means
    a weight value or any dimension is filled. Fixes the live v34
    trap where a flat-rate publish with nothing entered failed
    validation on the defaulted unit alone.
    """
    if not isinstance(raw, dict):
        return False
    for key in ("weight_value", "package_weight_value",
                "package_weight_lb", "package_weight_oz",
                "length", "package_length",
                "width", "package_width",
                "height", "package_height"):
        if str(raw.get(key, "") or "").strip():
            return True
    return False


def _draft_package(d):
    """A draft's saved package block (v32 listing-page fields), or None
    when nothing was entered. v42: the pounds + ounces boxes win when
    either holds a value; otherwise the legacy single value + unit
    (old drafts) is used. Mirrors the single-publish assembly: any
    field filled means the block is passed along for validation; a
    half-filled block is rejected for calculated shipping, never
    silently completed."""
    raw = {k: str(d.get(k, "") or "").strip() for k in (
        "package_weight_lb", "package_weight_oz",
        "package_length", "package_width", "package_height")}
    # Only the lb/oz boxes gate the v42 branch: dims alone must not
    # route here, or a legacy weight entered without lb/oz would come
    # back empty (the dims count as content, the weight does not).
    if str(d.get("package_weight_lb") or "").strip() or \
            str(d.get("package_weight_oz") or "").strip():
        return _package_from_lb_oz(raw)
    legacy = {k: str(d.get(k, "") or "").strip() for k in (
        "package_weight_value", "package_weight_unit",
        "package_length", "package_width", "package_height")}
    if not _package_has_content(legacy):
        return None
    return {"weight_value": legacy["package_weight_value"],
            "weight_unit": legacy["package_weight_unit"],
            "length": legacy["package_length"],
            "width": legacy["package_width"],
            "height": legacy["package_height"]}


def _discard_offer(d, token):
    """v34: delete the draft's saved offer from eBay (best-effort) and
    forget its local ID, so the next publish creates a fresh offer
    instead of re-publishing a stale one. A saved offer is a snapshot
    of the data it was created with — eBay publishes the saved offer
    state, not the app's current data — so an offer created before a
    policy pick (or before a package block existed) can never be fixed
    by retrying it. Never touches a live listing: if the draft already
    has a listing ID, this is a no-op. Delete failures are ignored —
    the local ID is still cleared, and a later create either succeeds
    fresh or hits 25002 and reuses via the existing F3 path. DELETE
    /sell/inventory/v1/offer/{offerId} permanently deletes an
    unpublished offer (for a published offer it would end the live
    listing, which is why the listing guard above is absolute)."""
    offer_id = (d.get("ebay_offer_id") or "").strip()
    if not offer_id or d.get("ebay_listing_id"):
        return
    try:
        _ebay_call("DELETE", f"/sell/inventory/v1/offer/{offer_id}", token)
    except Exception:
        pass  # best-effort: never block the retry on the delete itself
    d.pop("ebay_offer_id", None)
    d.pop("ebay_offer_fulfillment_id", None)
    d.pop("ebay_offer_condition", None)
    # v63: same for the recorded quantity, so a later quantity change
    # is judged against the new offer, not a discarded one.
    d.pop("ebay_offer_quantity", None)
    # v69: same for the recorded category, so a later category change
    # is judged against the new offer, not a discarded one.
    d.pop("ebay_offer_category", None)
    # v70: same for price, description, payment policy, return
    # policy, and Best Offer terms. The Best Offer key is popped
    # even when its recorded value is None (off), so a discarded
    # offer cannot leave an off record behind for the next offer.
    d.pop("ebay_offer_price", None)
    d.pop("ebay_offer_description_hash", None)
    d.pop("ebay_offer_payment_id", None)
    d.pop("ebay_offer_return_id", None)
    d.pop("ebay_offer_best_offer_terms", None)
    _save_draft(d)


def _format_problems(problems, notes):
    """v35: render a compliance report as one error string. A single
    problem stands alone (so its wording matches the old single-error
    messages exactly); several problems list under one header, each
    naming what is wrong + how to fix it. Notes (checks that could not
    run) trail as a non-blocking line on a multi-problem report only.
    The frontend error box uses pre-wrap, so the line breaks render
    as a list.
    """
    if len(problems) == 1:
        body = problems[0]
    else:
        body = ("Fix these before listing:\n" +
                "\n".join("- " + p for p in problems))
    # v35: notes trail only on a multi-problem report. A single problem
    # keeps its exact legacy wording (existing tests assert it), so a
    # "could not check" note never rides along and changes the message.
    if notes and len(problems) > 1:
        body += "\nNote: " + " ".join(notes)
    return body


def _listing_readiness(d, f, token):
    """v35: pre-publish compliance check (docs/ebay-listing-requirements.md).
    Returns (problems, notes). problems are plain-word strings, each
    naming what is wrong + how to fix it; notes are checks that could
    not run (a fetch failed) and never block. Hard-blocks ONLY on
    verified rules. Runs after token acquisition and before location
    resolution, so a blocked publish never uploads photos or touches
    eBay state. A stale-policy pick signal or a scope-reconnect signal
    from the policy gate is re-raised, not converted: the pick UI (with
    any problems found so far attached) and the reconnect UI own those
    paths, and the next publish reports everything.
    """
    problems, notes = [], []
    title = (f.get("title") or "").strip()
    category_id = (f.get("category_id") or "").strip()
    condition = (f.get("condition") or "").strip()
    fulfillment_id = ((f.get("fulfillment_id") or "").strip()
                      or EBAY_FULFILLMENT_POLICY_ID)
    payment_id = ((f.get("payment_id") or "").strip()
                  or EBAY_PAYMENT_POLICY_ID)
    return_id = ((f.get("return_id") or "").strip()
                 or EBAY_RETURN_POLICY_ID)
    if not title:
        problems.append("The title is empty. Go back and write a title first.")
    elif len(title) > 80:
        problems.append("The title is over 80 characters. Shorten it to 80 or fewer.")
    price_error = f.get("price_error")
    if price_error:
        problems.append(str(price_error))
    else:
        price_val = f.get("price_val")
        if price_val is None or price_val <= 0:
            problems.append("Set a price above $0 before listing.")
    # v63: quantity. Same shape as the price check: a parse error rides
    # in as quantity_error, and a bad value is its own problem. A
    # missing value is NOT a problem — a draft that never had a
    # quantity (pre-v63, and every older test's field dict) publishes
    # as 1, defaulted in _do_publish — so this only fires on a value
    # that is actually there and wrong.
    quantity_error = f.get("quantity_error")
    if quantity_error:
        problems.append(str(quantity_error))
    else:
        quantity = f.get("quantity")
        if quantity is not None and quantity < 1:
            problems.append("Set a quantity of 1 or more before listing.")
    if not category_id:
        problems.append("Pick an eBay category first (tap Suggest).")
    # v69: a parent category saved into the draft must be caught here,
    # before any inventory item or offer is created — eBay refuses it
    # at publish with error 25005 (live v1.66: 184645 "Standalone VR
    # Headsets" on the Quest 3S draft). A failed check never blocks:
    # it is a note, and eBay decides at publish.
    if category_id:
        leaf = _category_is_leaf(category_id)
        if leaf is False:
            problems.append(
                "That category is not a final one. Tap Suggest next to "
                "the category field and pick one from the list.")
        elif leaf is None:
            notes.append(
                "Could not check whether that category is a final one, "
                "so eBay will decide at publish.")
    if not (fulfillment_id and payment_id and return_id):
        problems.append("The three policy numbers are missing. Add them in .env "
                        "or type them in the boxes (setup guide: Connect eBay).")
    if not condition:
        problems.append("Pick a condition first.")
    elif condition not in {v for v, _ in CONDITIONS}:
        # v62: a value no enum table knows. Name what this category
        # takes when it is known, so the seller is never left
        # scrolling to guess (the old bare message was the Nov 18
        # complaint). A valid pick never reaches this branch.
        msg = "Pick a condition from the list."
        if category_id:
            allowed, _req = _category_conditions(category_id)
            if allowed:
                labels = ", ".join(CONDITION_DISPLAY.get(e, e)
                                   for e in allowed)
                msg += f" This category takes: {labels}."
        problems.append(msg)
    bo_error = f.get("bo_error")
    if bo_error:
        problems.append(str(bo_error))
    if not (d.get("photos") or []):
        problems.append("This draft has no photos.")
    # Condition vs category (Metadata API; never blocks on a failed fetch).
    if category_id and condition and condition in {v for v, _ in CONDITIONS}:
        allowed, _required = _category_conditions(category_id)
        if allowed is None:
            notes.append("Could not check which conditions this category "
                         "takes, so eBay will decide at publish.")
        elif condition not in allowed:
            labels = ", ".join(CONDITION_DISPLAY.get(e, e) for e in allowed)
            problems.append(
                "That condition choice isn't allowed for this category. "
                f"This category takes: {labels}. "
                "Pick one from the Condition list.")
    # Shipping policy gate (user token): a validation failure becomes
    # one more problem; a pick/scope signal propagates with the
    # problems found so far attached to the pick signal.
    if fulfillment_id:
        try:
            _check_fulfillment_policy(token, fulfillment_id, f.get("package"))
        except _NeedsFulfillmentPolicyChoice as exc:
            exc.problems = list(problems)
            raise
        except _NeedsScopeReconnect:
            raise
        except _PublishValidationError as exc:
            problems.append(str(exc))
    # Required specifics (Taxonomy API; never blocks on a failed fetch).
    if category_id:
        required, recommended = _category_aspects(category_id)
        if required is None:
            notes.append("Could not check this category's required details, "
                         "so eBay will decide at publish.")
        else:
            attributes = dict(f.get("attributes") or {})
            exact = {a["name"].lower(): a["name"]
                     for a in (required + recommended)}
            normalized = {}
            for k, v in attributes.items():
                ks = str(k).strip()
                normalized[exact.get(ks.lower(), ks)] = v
            missing = _missing_required_aspects(normalized, required)
            if missing:
                problems.append(
                    "eBay requires these details for this category: " +
                    ", ".join(missing) + ". Fill them in under "
                    "'Details eBay requires', then try again.")
    # v51: eBay caps every item-specific (aspect) value at 65
    # characters. The AI once wrote an 82-character "Set Includes"
    # value that sailed through (_clean_aspects only caps at 500),
    # and eBay refused the whole listing with error 25002. Report
    # ALL over-long values at once, each naming the field, its
    # length, and the limit — never silently truncate his words.
    overlong = []
    for k, v in (f.get("attributes") or {}).items():
        value = str(v).strip()
        if value and len(value) > 65:
            overlong.append((str(k).strip() or "Detail", len(value)))
    if overlong:
        problems.append(
            "These details are too long for eBay (each value can be "
            "65 characters at most): " +
            "; ".join("%s is %d characters" % (name, n)
                      for name, n in overlong) +
            ". Shorten them under 'Item specifics', then try again.")
    return problems, notes


# v65: the Condition details ride in the Description so the same words
# reach Poshmark and Mercari when he copies the description there. The
# live field behavior (app.js syncConditionNote) keeps the note in the
# Description field itself; this is the backstop for a draft published
# without ever opening the listing page (a batch publish of a pre-v65
# draft, whose stored description has no note yet). It appends
# "Condition: <details>" once, and never duplicates a note that is
# already there. The AI rule (leave condition out of the description)
# still stands — the note is the seller's own words, never an AI guess.
# The inventory item's conditionDescription still carries the details
# separately, exactly as before.
def _with_condition_note(description, condition_details):
    desc = str(description or "")
    details = str(condition_details or "").strip()
    if not details:
        return desc
    note = "Condition: " + details
    if note in desc:
        return desc
    if desc.strip():
        return desc.rstrip() + "\n\n" + note
    return note


def _do_publish(d, f, ship_from=None):
    """Create the live eBay listing for draft d. Shared by single publish
    and batch publish so both paths behave identically.

    f holds already-assembled fields: title (pre-truncated to 80),
    description, price_val (float), condition, condition_details,
    category_id, fulfillment_id, payment_id, return_id (any of the three
    may be empty — they fall back to .env here), attributes (dict),
    best_offer_terms (dict or None), package (dict or None: the
    listing-page weight + size block, validated by the v32 policy gate
    and sent on the inventory item only for calculated policies).
    best_offer_terms (dict or None). v35: the pre-publish compliance
    check (_listing_readiness) reports ALL problems at once (missing
    title, category, policy ids, condition value, photos, price, bad
    condition for the category, calculated policy without a package,
    missing required specifics) before any eBay call; the old
    one-at-a-time raises are gone. ship_from, when given, is the
    address the seller typed once in the app: if the account has no
    inventory location, one is created from it (v31) and the publish
    proceeds; without it, an empty location list raises
    _NeedsShipFromAddress instead of a dead-end error. Returns
    (listing_id, listing_url) and saves the draft's eBay fields. Raises
    RuntimeError for eBay-side failures.
    """
    fulfillment_id = (f.get("fulfillment_id") or "").strip() or EBAY_FULFILLMENT_POLICY_ID
    payment_id = (f.get("payment_id") or "").strip() or EBAY_PAYMENT_POLICY_ID
    return_id = (f.get("return_id") or "").strip() or EBAY_RETURN_POLICY_ID
    title = (f.get("title") or "").strip()
    category_id = (f.get("category_id") or "").strip()
    condition = (f.get("condition") or "").strip()
    condition_details = (f.get("condition_details") or "").strip()
    # v63: quantity. The endpoints default an untouched draft to 1
    # before this runs, so a missing value here only means an old
    # caller — it still publishes as 1, never as 0. An invalid value
    # never reaches this line: the readiness check above raises first.
    quantity = f.get("quantity")
    if quantity is None:
        quantity = 1
    photos = d.get("photos") or []
    try:
        token = _ebay_access_token()
    except _NeedsScopeReconnect:
        # v33: the scope signal subclasses RuntimeError, so it needs
        # its own clause before the broad catch below — converting it
        # to _EbayAuthError would strip the flag and hide the Connect
        # button again (the live v1.31 gap).
        raise
    except RuntimeError as exc:
        raise _EbayAuthError(str(exc))

    # v35: pre-publish compliance check — ALL problems at once, before
    # location resolution, photo uploads, or any eBay state change.
    # This replaces the old one-at-a-time validations (empty title,
    # then category, then condition, then eBay's own verdict): a draft
    # with three things wrong now hears all three in one message, each
    # naming the fix. A stale-policy pick signal or a scope signal
    # propagates (the pick/reconnect UI owns those paths). Condition
    # is still required, never silently defaulted to NEW (v30 audit F4
    # + the v6 honesty rule).
    problems, _notes = _listing_readiness(d, f, token)
    if problems:
        raise _PublishValidationError(_format_problems(problems, _notes))

    # v30 (audit F2) + v31: eBay requires an inventory location to
    # publish. Resolve before any photo work so an empty location list
    # fails fast instead of wasting uploads on a listing that cannot
    # publish — with a ship-from address supplied, the location is
    # created here and the publish proceeds; without one, the caller
    # gets _NeedsShipFromAddress and shows the address form.
    merchant_location_key = _resolve_merchant_location_key(token, ship_from)

    # v32: shipping-policy gate, before any photo work for the same
    # fail-fast reason. Reads the policy the offer would send: flat
    # proceeds, calculated requires a real package block (no defaults),
    # a stale/wrong-marketplace/unshippable policy raises a pick signal,
    # and a token without sell.account raises the reconnect signal.
    # The returned block goes on the inventory item below, and only for
    # calculated policies (a flat price never uses weight).
    policy_cost_type, package_block = _check_fulfillment_policy(
        token, fulfillment_id, f.get("package"))

    sku = "la" + d["id"]
    # 1. photos -> eBay-hosted URLs (Media API photo service).
    image_urls = []
    for i, rel in enumerate(photos, 1):
        full = os.path.join(PHOTOS_DIR, rel)
        if os.path.isfile(full):
            image_urls.append(_ebay_upload_picture(full, token))
    if not image_urls:
        raise RuntimeError("No photos could be uploaded. Try again.")

    # 2. inventory item
    # v65: the published description carries the seller's Condition
    # details as a trailing "Condition: ..." note (see
    # _with_condition_note) — the same note the listing page keeps in
    # the Description field, so Poshmark and Mercari get it too.
    desc_html = html.escape(
        _with_condition_note(f.get("description") or "",
                             condition_details)).replace("\n", "<br>")
    # v8: normalize aspect names to eBay's exact spelling (case-insensitive
    # match) and enforce the category's required aspects. When eBay's
    # aspects lookup fails we skip validation and send what we have —
    # never block the user on our own API trouble.
    required, recommended = _category_aspects(category_id)
    attributes = dict(f.get("attributes") or {})
    if required is not None:
        exact = {a["name"].lower(): a["name"]
                 for a in (required + recommended)}
        normalized = {}
        for k, v in attributes.items():
            ks = str(k).strip()
            normalized[exact.get(ks.lower(), ks)] = v
        attributes = normalized
        missing = _missing_required_aspects(attributes, required)
        if missing:
            raise _PublishValidationError(
                "eBay requires " + ", ".join(missing) +
                " for this category. Fill them in under "
                "'Details eBay requires' above, then try again.")
    aspects = _clean_aspects(attributes)
    inventory_item = {
        "product": {
            "title": title,
            "description": desc_html or title,
            "imageUrls": image_urls,
            **({"aspects": aspects} if aspects else {}),
        },
        # v63: the quantity he entered, on both levels eBay counts.
        # Before v63 this was hardcoded to 1, so every listing went
        # up as a single item with no way to say otherwise.
        "availability": {"shipToLocationAvailability": {"quantity": quantity}},
    }
    if condition:
        inventory_item["condition"] = condition
    if condition_details:
        inventory_item["conditionDescription"] = condition_details
    # v32: calculated shipping prices from the package, so the block
    # goes on the inventory item (official Inventory API model); flat
    # policies never receive one.
    if package_block:
        inventory_item["packageWeightAndSize"] = package_block
    _ebay_call("PUT", f"/sell/inventory/v1/inventory_item/{sku}", token,
               inventory_item)

    # 3. offer (reuse if one was already made for this draft)
    offer_id = d.get("ebay_offer_id")
    # v34: a policy-pick re-post carries a freshly picked policy, so
    # the saved offer (if any) predates it — discard it here so the
    # re-post creates a fresh offer carrying the picked policy.
    # No-op when no offer is saved.
    if f.get("fresh_offer") and offer_id:
        _discard_offer(d, token)
        offer_id = None
    # v34: a saved offer is a snapshot of the data it was created
    # with. If the fulfillment policy has changed since that offer was
    # made (a pick, or a hand-edited policy number), reusing it would
    # publish the OLD policy, not the current one — so discard it and
    # create fresh below. Drafts saved before v34 carry no recorded
    # policy, so the comparison is skipped and reuse is preserved.
    recorded_policy = (d.get("ebay_offer_fulfillment_id") or "").strip()
    if offer_id and recorded_policy and recorded_policy != fulfillment_id:
        _discard_offer(d, token)
        offer_id = None
    # v35: same snapshot rule for condition. A saved offer predates a
    # condition change, and publish validates the offer's snapshot
    # (error 25021 names "the inventory item, or the unpublished
    # offer"), so reusing it would publish the OLD condition, not the
    # current one — discard it and create fresh below. Drafts saved
    # before v35 carry no recorded condition, so the comparison is
    # skipped and reuse is preserved.
    recorded_condition = (d.get("ebay_offer_condition") or "").strip()
    if offer_id and recorded_condition and recorded_condition != condition:
        _discard_offer(d, token)
        offer_id = None
    # v63: same snapshot rule for quantity. A saved offer predates a
    # quantity change, and publish sends the saved offer's quantity,
    # not the current one — so discard it and create fresh below.
    # Drafts saved before v63 carry no recorded quantity, so the
    # comparison is skipped and reuse is preserved.
    recorded_quantity = d.get("ebay_offer_quantity")
    if offer_id and recorded_quantity is not None:
        try:
            recorded_quantity = int(recorded_quantity)
        except (TypeError, ValueError):
            recorded_quantity = None
        if recorded_quantity is not None and recorded_quantity != quantity:
            _discard_offer(d, token)
            offer_id = None
    # v69: same snapshot rule for category. A saved offer predates a
    # category change, and publish validates the offer's snapshot
    # (error 25005 names "the inventory item, or the unpublished
    # offer"), so reusing it would publish the OLD category, not the
    # current one — discard it and create fresh below. Drafts saved
    # before v69 carry no recorded category, so the comparison is
    # skipped and reuse is preserved; a 25005 failure still discards
    # via the publish-failure set below, so a stale offer can never
    # survive a failed publish and block the retry forever.
    recorded_category = (d.get("ebay_offer_category") or "").strip()
    if offer_id and recorded_category and recorded_category != category_id:
        _discard_offer(d, token)
        offer_id = None
    # v70: the same snapshot rule for the five offer fields that
    # still lacked one. A saved offer predates a change to any of
    # them, and eBay publishes the saved state, so reusing it would
    # publish the old price, description, payment policy, return
    # policy, or Best Offer terms instead of the current ones.
    # Drafts saved before v70 carry none of these records, so each
    # comparison is skipped and reuse is preserved, exactly as the
    # v34/v35/v63/v69 rules treat their own missing records.
    current_price = _canonical_money_value(f.get("price_val"))
    recorded_price = _canonical_money_value(d.get("ebay_offer_price"))
    if (offer_id and "ebay_offer_price" in d
            and recorded_price != current_price):
        _discard_offer(d, token)
        offer_id = None
    current_description_hash = _offer_description_hash(desc_html or title)
    recorded_description_hash = (
        d.get("ebay_offer_description_hash") or "").strip()
    if (offer_id and "ebay_offer_description_hash" in d
            and recorded_description_hash != current_description_hash):
        _discard_offer(d, token)
        offer_id = None
    recorded_payment = (d.get("ebay_offer_payment_id") or "").strip()
    if (offer_id and "ebay_offer_payment_id" in d
            and recorded_payment != payment_id):
        _discard_offer(d, token)
        offer_id = None
    recorded_return = (d.get("ebay_offer_return_id") or "").strip()
    if (offer_id and "ebay_offer_return_id" in d
            and recorded_return != return_id):
        _discard_offer(d, token)
        offer_id = None
    # Best Offer off is recorded as None, so presence of the key is
    # the signal: an old draft with no key keeps reuse, while a
    # recorded off state discards when Best Offer is turned on (and
    # a recorded on state discards when it is turned off).
    if offer_id and "ebay_offer_best_offer_terms" in d:
        recorded_terms = _canonical_best_offer_terms(
            d.get("ebay_offer_best_offer_terms"))
        current_terms = _canonical_best_offer_terms(
            f.get("best_offer_terms"))
        if recorded_terms != current_terms:
            _discard_offer(d, token)
            offer_id = None
    # v63: a reused offer (25002 below) publishes its own saved
    # quantity, not the requested one — the finalize records that
    # instead, so the draft never claims a quantity eBay does not
    # have. None unless the reuse branch sets it.
    offer_reused_quantity = None
    if not offer_id:
        try:
            offer = _ebay_call("POST", "/sell/inventory/v1/offer", token, {
                "sku": sku,
                "marketplaceId": "EBAY_US",
                "format": "FIXED_PRICE",
                "availableQuantity": quantity,
                "categoryId": category_id,
                "listingDescription": desc_html or title,
                "listingPolicies": {
                    "fulfillmentPolicyId": fulfillment_id,
                    "paymentPolicyId": payment_id,
                    "returnPolicyId": return_id,
                    # v9: bestOfferTerms lives INSIDE listingPolicies per
                    # eBay's Sell Inventory docs. Omitted entirely when off.
                    **({"bestOfferTerms": f.get("best_offer_terms")}
                       if f.get("best_offer_terms") else {}),
                },
                "pricingSummary": {"price": {"currency": "USD",
                                             "value": f"{f['price_val']:.2f}"}},
                # v30 (audit F9): listingDuration is a TOP-LEVEL offer
                # field, not nested under a "listing" object.
                "listingDuration": "GTC",
                # v30 (audit F2): eBay requires an inventory location to
                # publish; offer creation succeeds without it, publish fails.
                "merchantLocationKey": merchant_location_key,
            })
            offer_id = offer.get("offerId")
            if not offer_id:
                raise RuntimeError("eBay made the offer but did not return an offer ID. "
                                   "Check Seller Hub; the listing may need finishing there.")
            # v34: record which policy this offer was created with, so
            # a later policy change discards it instead of reusing it.
            d["ebay_offer_fulfillment_id"] = fulfillment_id
            # v35: same for the condition, so a later condition change
            # discards it instead of publishing the old condition.
            d["ebay_offer_condition"] = condition
            # v63: same for the quantity, so a later quantity change
            # discards it instead of publishing the old quantity.
            d["ebay_offer_quantity"] = quantity
            # v69: same for the category, so a later category change
            # discards it instead of publishing the old category.
            d["ebay_offer_category"] = category_id
            # v70: same for the remaining offer fields, recording
            # exactly what was sent above (price in its canonical
            # form, the description as a hash, the policy ids after
            # the .env fallback, and Best Offer terms including the
            # off state), so a later change to any of them discards
            # this offer instead of publishing its old snapshot.
            d["ebay_offer_price"] = current_price
            d["ebay_offer_description_hash"] = current_description_hash
            d["ebay_offer_payment_id"] = payment_id
            d["ebay_offer_return_id"] = return_id
            d["ebay_offer_best_offer_terms"] = (
                _canonical_best_offer_terms(f.get("best_offer_terms")))
        except RuntimeError as exc:
            # v30 (audit F3): if eBay says an offer already exists for this
            # SKU (25002-style), reuse it instead of failing the retry.
            low_exc = str(exc).lower()
            if "25002" not in low_exc and not ("already" in low_exc
                                               and "offer" in low_exc):
                # v32: a 25007 here means the fulfillment policy the
                # offer sent was rejected after the gate passed (policy
                # changed mid-flight, or a subtler policy issue). Name
                # the exact policy ID + type as read, so diagnosis is
                # instant instead of another guessing round.
                if "25007" in low_exc:
                    raise RuntimeError(
                        f"{exc} [Shipping policy sent: {fulfillment_id} "
                        f"({policy_cost_type or 'unknown type'})]")
                raise
            existing = _ebay_call("GET", f"/sell/inventory/v1/offer?sku={sku}", token)
            offers = existing.get("offers") if isinstance(existing, dict) else None
            offer_id = (offers[0].get("offerId") or "").strip() if offers else ""
            if not offer_id:
                raise
            # v34: record the reused offer's policy when eBay reports
            # it, so a later policy change still discards correctly.
            # When eBay does not report it, leave any recorded value
            # untouched rather than guessing.
            if offers and isinstance(offers[0], dict):
                _lp = offers[0].get("listingPolicies")
                if isinstance(_lp, dict):
                    _rp = str(_lp.get("fulfillmentPolicyId") or "").strip()
                    if _rp:
                        d["ebay_offer_fulfillment_id"] = _rp
                    # v70: same for the payment and return policies
                    # eBay reports on the reused offer.
                    _pay = str(_lp.get("paymentPolicyId") or "").strip()
                    if _pay:
                        d["ebay_offer_payment_id"] = _pay
                    _ret = str(_lp.get("returnPolicyId") or "").strip()
                    if _ret:
                        d["ebay_offer_return_id"] = _ret
                    # v70: Best Offer terms as eBay reports them.
                    # No bestOfferTerms inside listingPolicies is
                    # the off state, recorded as None; a malformed
                    # value leaves any recorded value untouched.
                    _terms = _canonical_best_offer_terms(
                        _lp.get("bestOfferTerms"))
                    if _terms is not False:
                        d["ebay_offer_best_offer_terms"] = _terms
                # v63: same for the reused offer's quantity.
                _aq = offers[0].get("availableQuantity")
                if isinstance(_aq, int) and _aq >= 1:
                    d["ebay_offer_quantity"] = _aq
                    offer_reused_quantity = _aq
                # v69: same for the reused offer's category, when eBay
                # reports it — the GET offer response carries categoryId
                # on the offer record. When eBay does not report it,
                # leave any recorded value untouched rather than guessing.
                _cat = str(offers[0].get("categoryId") or "").strip()
                if _cat:
                    d["ebay_offer_category"] = _cat
                # v70: same for the reused offer's price and
                # description, when eBay reports them. When eBay
                # does not report a field, leave any recorded value
                # untouched rather than guessing.
                _pricing = offers[0].get("pricingSummary")
                if isinstance(_pricing, dict):
                    _price = _pricing.get("price")
                    if isinstance(_price, dict):
                        _price_value = _canonical_money_value(
                            _price.get("value"))
                        if _price_value:
                            d["ebay_offer_price"] = _price_value
                if isinstance(offers[0].get("listingDescription"), str):
                    d["ebay_offer_description_hash"] = (
                        _offer_description_hash(
                            offers[0]["listingDescription"]))
        # v30 (audit F3): persist the offer ID IMMEDIATELY, before publish,
        # so a publish failure cannot orphan the offer and block the retry.
        d["ebay_offer_id"] = offer_id
        _save_draft(d)

    # 4. publish
    try:
        published = _ebay_call(
            "POST", f"/sell/inventory/v1/offer/{offer_id}/publish", token)
    except RuntimeError as exc:
        # v34: a 25007/25604 publish failure means the offer itself is
        # suspect (a stale snapshot — the publish used saved offer
        # state, not the current data). v35 adds 25021 (bad condition
        # for the category) to the same set: a reused offer can carry
        # the old condition snapshot. v69 adds 25005 (bad category for
        # the offer): a reused offer can carry the old category
        # snapshot, and without this the same stale offer is
        # re-published forever. Discard it so the NEXT attempt creates
        # a fresh offer instead of re-publishing the same stale one
        # forever. Other failures keep the F3 reuse protection intact,
        # and a live listing is never touched (_discard_offer guards it;
        # listing_id is unset on this path in any case).
        low_publish = str(exc).lower()
        # v35: match the structured errorId too, not just message text
        # (a _plain_ebay_error message carries "(error 25021)", but a
        # direct _EbayApiError may not — the discard must fire either
        # way; plain RuntimeErrors have no error_id and fall back to
        # the message sniff below).
        exc_id = str(getattr(exc, "error_id", "") or "")
        if (exc_id in ("25007", "25604", "25021", "25005")
                or "25007" in low_publish or "25604" in low_publish
                or "25021" in low_publish or "25005" in low_publish):
            _discard_offer(d, token)
        # v32: same 25007 naming as the offer step above.
        if "25007" in str(exc).lower():
            raise RuntimeError(
                f"{exc} [Shipping policy sent: {fulfillment_id} "
                f"({policy_cost_type or 'unknown type'})]")
        raise
    listing_id = str(published.get("listingId", ""))
    if not listing_id:
        raise RuntimeError("eBay accepted the listing but did not return a listing "
                           "number. Check Seller Hub.")
    listing_url = f"https://www.ebay.com/itm/{listing_id}"

    # 5. best-effort check that the listing is live (Sell Listing API)
    try:
        _ebay_call("GET", f"/sell/listing/v1/item/{listing_id}", token)
    except RuntimeError:
        pass  # publish already succeeded; the link below proves it

    d["ebay_offer_id"] = offer_id
    d["ebay_listing_id"] = listing_id
    d["ebay_listing_url"] = listing_url
    d["ebay_sku"] = sku
    # v63: the quantity this listing went live with, so the draft and
    # the live listing agree — and so a later quantity change is
    # judged against this offer, not a stale one. Normally the
    # requested quantity; a reused offer (25002) publishes its own
    # saved quantity, so the draft records that instead.
    if offer_reused_quantity is not None:
        d["ebay_offer_quantity"] = offer_reused_quantity
        d["quantity"] = str(offer_reused_quantity)
    else:
        d["ebay_offer_quantity"] = quantity
        d["quantity"] = str(quantity)
    # v57: record the live photo list + a hash of each local file, so a
    # later photos-only update can reuse the unchanged URLs and upload
    # only what actually changed.
    d["ebay_image_urls"] = list(image_urls)
    d["ebay_photo_hashes"] = _draft_photo_hashes(photos)
    _save_draft(d)
    # v50: a listed draft is finished — it is never the resume target.
    _clear_resume_if(d["id"])
    return listing_id, listing_url


@app.route("/api/ebay/fulfillment-policies", methods=["GET"])
def api_ebay_fulfillment_policies():
    """v34: the Shipping chooser's policy list. Returns the account's
    current EBAY_US fulfillment policies as pick entries (id, name,
    cost_type, marketplace) — the same shape the publish gate returns
    for a reactive pick, so the chooser renders both identically. A 403
    means the token lacks sell.account and maps to the reconnect flag
    (the publish path's message + Connect button), never to a bare
    error."""
    try:
        token = _ebay_access_token()
        listing = _ebay_call(
            "GET",
            "/sell/account/v1/fulfillment_policy?marketplace_id=EBAY_US",
            token)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except _EbayApiError as exc:
        if exc.status == 403:
            return jsonify({"needs_scope_reconnect": True,
                            "error": SCOPE_RECONNECT_MSG}), 200
        # _ebay_call already built this message with the errorId (v30
        # F6), so str(exc) is the surfaced text — no re-parse here.
        return jsonify({"error": str(exc)}), 502
    except _EbayAuthError as exc:
        if str(exc) == SCOPE_RECONNECT_MSG:
            return jsonify({"needs_scope_reconnect": True,
                            "error": str(exc)}), 200
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        if str(exc) == SCOPE_RECONNECT_MSG:
            return jsonify({"needs_scope_reconnect": True,
                            "error": str(exc)}), 200
        return jsonify({"error": str(exc)}), 502
    policies = []
    if isinstance(listing, dict):
        for p in (listing.get("fulfillmentPolicies") or []):
            if isinstance(p, dict):
                policies.append(_policy_pick_entry(p))
    return jsonify({"policies": policies})


# v41: create a shipping policy inside the app (choose-or-create).
# Official Account API sources (see docs/ebay-listing-requirements.md):
# - POST /sell/account/v1/fulfillment_policy (createFulfillmentPolicy).
# - FulfillmentPolicyRequest: name, marketplaceId, handlingTime
#   (conditionally required when shipping options are offered; NOT
#   applicable for local-pickup-only or freight), localPickup,
#   description (max 250, seller-only), shippingOptions[].
# - ShippingOption: optionType DOMESTIC/INTERNATIONAL, costType
#   FLAT_RATE/CALCULATED, shippingServices[].
# - ShippingService: shippingServiceCode (required, predefined enum),
#   shippingCost (required for flat-rate, omitted for calculated;
#   auto 0.00 on the first domestic service when freeShipping true),
#   freeShipping (only the first domestic service may be true;
#   international must be false), shipToLocations.regionIncluded
#   (worldwide: [{"regionName": "Worldwide",
#   "regionType": "WORLDWIDE"}] on the service).
# - globalShipping is EBAY_GB only and is NEVER sent for EBAY_US.
# - eBay International Shipping is an ACCOUNT-level setting, not a
#   policy field: if the account is opted in, eBay adds it
#   automatically. This form's international option is self-ship
#   international (services the seller ships himself), and the form
#   says so in plain words. Nothing here fakes eIS enrollment.
# - A name already used answers 409 / error 20418.
# - Create needs the full sell.account scope (added v32); a 403 maps
#   to the reconnect signal, never to a blind token wipe.
# - _ebay_call returns the body, not headers, so the Location header
#   is unavailable: the created ID comes from the response payload,
#   falling back to a get-by-name read (names are unique).

SERVICE_LABELS = {
    # v49: USPSParcel IS the Ground Advantage service on this account
    # (see _canonical_service_code): eBay's own reports use USPSParcel
    # for Ground Advantage, and his old policy is literally named
    # "Calculated: USPSParcel". The label is the service's name.
    "USPSParcel": "USPS Ground Advantage",
    "USPSPriority": "USPS Priority Mail",
    # USPSGroundAdvantage is kept for READING only: an old policy or
    # a saved draft may still carry it, and it must display as the
    # same service, never as a raw code. It is never sent (the
    # canonicalizer maps it to USPSParcel before anything leaves).
    "USPSGroundAdvantage": "USPS Ground Advantage",
    "UPSGround": "UPS Ground",
    # v43: harvested-only labels (see the note on carrierServiceLabels
    # in static/app.js for the attestation). Not picker codes.
    "UPSGroundSaver": "UPS Ground Saver",
    "UPS3rdDay": "UPS 3 Day Select",
    "UPS2DayAirAM": "UPS 2nd Day Air",
    "UPSNextDay": "UPS Next Day Air Saver",
    "FedExGround": "FedEx Ground",
    "FedExHomeDelivery": "FedEx Home Delivery",
    "FedEx2Day": "FedEx 2 Day",
    "FedExExpressSaver": "FedEx Express Saver",
    "FedExSmartPost": "FedEx Ground Economy",
}

# v42: service codes for the listing-page carrier picker, in the order
# they are shown (most-used first per carrier). EVERY code here is
# attested, never invented:
# - USPSPriority, FedEx2Day, UPS3rdDay: eBay's own ShippingService
#   type page examples (developer.ebay.com/api-docs/sell/account/
#   types/api:ShippingService).
# - UPSGround, UPS2DayAirAM, UPSNextDay, FedExGround, FedExExpressSaver:
#   Bonanza's mirror of eBay's ShippingServiceType enum AND the
#   ebayapi Ruby gem's mirror of eBay's ShippingServiceCode enum.
# - USPSParcel: both mirrors above — AND eBay's own reports use it
#   for Ground Advantage (see _canonical_service_code).
# - FedExHomeDelivery: the ebayapi enum mirror.
# v49: USPSGroundAdvantage is NOT in this catalog anymore. It was
# listed here on the strength of live eBay integrations using it, but
# the Nov 8 live policy create proved eBay's LSAS checker rejects it
# on THIS account (20403 UNKNOWN_SHIPPING_SERVICE on a form sending
# USPSGroundAdvantage + FedExSmartPost). Ground Advantage is offered
# as USPSParcel only, labeled "USPS Ground Advantage"; the separate
# "USPS Parcel Post" entry is gone because it was the same code for
# the same service. Deliberately NOT here: USPS Priority Express (the
# mirrors disagree on the code, USPSExpress vs USPSExpressMail) and
# USPS First Class (retired in favor of Ground Advantage). Both stay
# reachable through the "Other (type the code)" option, and eBay
# validates a typed code on create. The runtime harvest (below) is
# still the main source: codes on the account's own policies are
# proven valid there.
CARRIER_SERVICES = {
    "USPS": ["USPSParcel", "USPSPriority"],
    "UPS": ["UPSGround", "UPS3rdDay", "UPS2DayAirAM", "UPSNextDay"],
    "FedEx": ["FedExGround", "FedExHomeDelivery", "FedEx2Day",
              "FedExExpressSaver"],
}
CARRIERS = ("USPS", "UPS", "FedEx")


def _canonical_carrier(value):
    """v42: a carrier pick in any case -> the canonical USPS/UPS/FedEx,
    else None. FedEx is mixed case, so a plain .upper() check against
    CARRIERS would reject "FEDEX" — this is the one place the mapping
    lives, and every caller (draft save, policy-for-service) uses it."""
    c = str(value or "").strip().upper()
    if c == "USPS":
        return "USPS"
    if c == "UPS":
        return "UPS"
    if c == "FEDEX":
        return "FedEx"
    return None


def _normalize_service_spelling(text):
    """v50: one spelling for a service code or label — lowercased,
    runs of spaces collapsed — so "uspsparcel", "USPSParcel", and
    "USPS Ground Advantage" all look the same key up."""
    return " ".join(str(text or "").split()).lower()


def _known_service_code_lookup():
    """v50: every service code the app knows, keyed by a normalized
    spelling, so a typed code matches even with different casing or
    spaces. Codes first, then display labels — both map to the code
    eBay must receive. The rejected code maps to the code eBay
    accepts, so a typed USPSGroundAdvantage never survives. Labels
    that share a code (USPSParcel and USPSGroundAdvantage both read
    "USPS Ground Advantage") keep the first mapping: USPSParcel,
    which is first in SERVICE_LABELS, is the code that must win."""
    out = {}
    for code in list(SERVICE_LABELS) + list(DOCUMENTED_DOMESTIC_SERVICES):
        canon = "USPSParcel" if code == "USPSGroundAdvantage" else code
        out.setdefault(_normalize_service_spelling(code), canon)
    for code, label in SERVICE_LABELS.items():
        canon = "USPSParcel" if code == "USPSGroundAdvantage" else code
        out.setdefault(_normalize_service_spelling(label), canon)
    return out


def _canonical_service_code(code):
    """v49: one eBay service code -> the code this account must send.

    USPSGroundAdvantage is rejected by eBay's LSAS checker on this
    account: the Nov 8 live policy create failed with 20403
    UNKNOWN_SHIPPING_SERVICE on a form sending USPSGroundAdvantage
    (second service FedExSmartPost). eBay's own code for the same
    Ground Advantage service is USPSParcel — eBay's reports use
    USPSParcel for Ground Advantage, and his old policy is literally
    named "Calculated: USPSParcel". Every code that enters a policy
    body, a match, or a picker passes through here, so
    USPSGroundAdvantage is never sent to eBay again. Anything else
    passes through unchanged — in particular FedExSmartPost (FedEx
    Ground Economy) is left as-is: whether create accepts it is
    UNPROVEN, and the retry test settles it (see the v49 docs
    section); do not guess it away by mapping or dropping it.

    v50: the match is now case-insensitive and accepts the display
    label too ("uspsparcel", "USPS Ground Advantage"), so a typed
    code is never sent verbatim. Anything unknown still passes
    through unchanged — callers that must not send an unknown code
    check _resolve_typed_service_code first.
    """
    code = str(code or "").strip()
    if not code:
        return code
    known = _known_service_code_lookup().get(_normalize_service_spelling(code))
    return known if known else code


def _resolve_typed_service_code(text):
    """v50: a code typed into an Other box, resolved against the
    known list. Returns (code, known): known is False when nothing
    matches, so the caller can warn instead of sending a code eBay
    will fail with 20403."""
    typed = str(text or "").strip()
    if not typed:
        return "", False
    known = _known_service_code_lookup().get(_normalize_service_spelling(typed))
    if known:
        return known, True
    return typed, False


# v50: service codes held back from the create form. UPSGroundSaver is
# NOT in eBay's Trading API ShippingServiceCodeType enum and is
# unproven on create (harvested from his "Calculated 2lb - Framed
# Prints" policy). It stays offered for matching existing policies
# and for display, but a new policy must never be created with it —
# eBay would fail it with 20403. FedExSmartPost is deliberately NOT
# here: whether create accepts it is unproven, and the live retry on
# 1.48 settles it.
CREATE_EXCLUDED_SERVICE_CODES = frozenset({"UPSGroundSaver"})


def _validate_create_service_code(form, prefix, n):
    """v50: a service on the create form must be a code eBay knows,
    and must not be one held back from create. An unknown typed code
    or a held-back code fails here, in plain words, instead of
    reaching eBay and failing with 20403. A dropdown pick can never
    be unknown (the form only offers known codes), so the typed
    Other path is where this bites."""
    raw = str(form.get(f"{prefix}_service_{n}", "") or "")
    if raw == "__OTHER__":
        typed = str(form.get(f"{prefix}_service_{n}_other", "") or "").strip()
        if not typed:
            return
        code, known = _resolve_typed_service_code(typed)
        if not known:
            raise _PublishValidationError(
                "eBay may not know the shipping code \"" + typed + "\". "
                "Pick a service from the list, or check the code.")
        if code in CREATE_EXCLUDED_SERVICE_CODES:
            raise _PublishValidationError(
                SERVICE_LABELS.get(code, code) + " cannot be used for a new "
                "policy yet. eBay has not confirmed that code, so pick a "
                "different service or use a policy you already have.")
    elif raw:
        canon = _canonical_service_code(raw)
        if canon in CREATE_EXCLUDED_SERVICE_CODES:
            raise _PublishValidationError(
                SERVICE_LABELS.get(canon, canon) + " cannot be used for a new "
                "policy yet. eBay has not confirmed that code, so pick a "
                "different service or use a policy you already have.")


DOCUMENTED_DOMESTIC_SERVICES = [
    code for carrier in CARRIERS for code in CARRIER_SERVICES[carrier]
]


def _carrier_for_service_code(code):
    """Carrier for an eBay service code, from its prefix, or None.

    USPS*/UPS*/FedEx* cover every code in the documented catalog and
    every code the account harvest has ever returned. An unknown code
    stays unclassified (it still shows, under "other", never dropped).
    """
    code = str(code or "").strip()
    for carrier in CARRIERS:
        if code.startswith(carrier):
            return carrier
    return None


def _policy_first_domestic_service(policy):
    """First domestic service code on a policy dict, or "".

    Used by the pick entry (so the listing page can show which carrier
    + service a saved policy uses) and by the v42 find-by-service
    match. Only the DOMESTIC option is read: the app only lists in
    the US.
    """
    if not isinstance(policy, dict):
        return ""
    for opt in (policy.get("shippingOptions") or []):
        if not isinstance(opt, dict):
            continue
        if str(opt.get("optionType", "") or "").strip().upper() != "DOMESTIC":
            continue
        for svc in (opt.get("shippingServices") or []):
            if isinstance(svc, dict):
                code = str(svc.get("shippingServiceCode", "") or "").strip()
                if code:
                    # v49: canonicalized, so the pick entry carries
                    # the code the picker actually offers (USPSParcel
                    # for Ground Advantage), never the rejected one.
                    return _canonical_service_code(code)
    return ""


def _harvest_shipping_services(policies):
    """Service codes actually on the account, split by option type.

    Returns {"domestic": [{"code", "label"}], "international": [...],
    "carriers": {"USPS": [...], "UPS": [...], "FedEx": [...]},
    "other": [...]}. Codes come from the account's own policies
    (proven valid there); the documented set is added to domestic.
    Labels are plain names for known codes; an unknown code shows as
    itself (still meaningful). "carriers" groups the domestic codes
    per carrier for the v42 listing-page picker (documented order
    first, harvested extras after, alphabetically); codes no carrier
    prefix matches land in "other" so they are never dropped.
    """
    domestic = {}
    international = {}
    for p in (policies or []):
        if not isinstance(p, dict):
            continue
        for opt in (p.get("shippingOptions") or []):
            if not isinstance(opt, dict):
                continue
            opt_type = str(opt.get("optionType", "") or "").strip().upper()
            if opt_type == "DOMESTIC":
                bucket = domestic
            elif opt_type == "INTERNATIONAL":
                bucket = international
            else:
                continue
            for svc in (opt.get("shippingServices") or []):
                if isinstance(svc, dict):
                    code = str(svc.get("shippingServiceCode", "") or "").strip()
                    if code:
                        # v49: a harvested USPSGroundAdvantage merges
                        # into USPSParcel, so the picker never offers
                        # the rejected code (and never shows two
                        # "Ground Advantage" entries for one service).
                        code = _canonical_service_code(code)
                        bucket[code] = SERVICE_LABELS.get(code, code)
    for code in DOCUMENTED_DOMESTIC_SERVICES:
        domestic.setdefault(code, SERVICE_LABELS.get(code, code))

    def rows(bucket):
        return [{"code": c, "label": bucket[c]} for c in sorted(bucket)]

    carriers = {}
    for carrier in CARRIERS:
        ordered = [c for c in CARRIER_SERVICES[carrier] if c in domestic]
        ordered += sorted(c for c in domestic
                          if _carrier_for_service_code(c) == carrier
                          and c not in ordered)
        carriers[carrier] = [{"code": c, "label": domestic[c]}
                             for c in ordered]
    other = [{"code": c, "label": domestic[c]} for c in sorted(domestic)
             if _carrier_for_service_code(c) is None]

    return {"domestic": rows(domestic), "international": rows(international),
            "carriers": carriers, "other": other}


def _money_value(raw):
    """A flat shipping cost as a two-decimal USD string, or raise."""
    try:
        value = float(str(raw or "").strip())
    except (TypeError, ValueError):
        raise _PublishValidationError(
            "Enter the shipping cost as a number, like 12.50.")
    if not value > 0:
        raise _PublishValidationError(
            "Enter the shipping cost, or check Free shipping.")
    if value > 10000:
        raise _PublishValidationError(
            "That shipping cost looks too large — check the number.")
    return f"{value:.2f}"


def _create_service_code(form, prefix, n):
    """Resolve service n's code: dropdown value, or Other + typed code.

    Returns the code string, or None when nothing was picked/typed.
    v49: the returned code is canonicalized — a form carrying
    USPSGroundAdvantage (an old saved pick, or typed in Other)
    sends USPSParcel instead, so the create body never carries the
    code eBay rejects on this account.
    """
    value = str(form.get(f"{prefix}_service_{n}", "") or "").strip()
    if not value:
        return None
    if value == "__OTHER__":
        typed = str(form.get(f"{prefix}_service_{n}_other", "") or "").strip()
        return _canonical_service_code(typed) if typed else None
    return _canonical_service_code(value)


def _build_shipping_option(form, prefix):
    """One ShippingOption dict for `prefix` ('dom'/'intl').

    Form keys per prefix: <prefix>_cost_type, <prefix>_service_1/2,
    <prefix>_service_1/2_other, <prefix>_cost_1/2,
    <prefix>_free_shipping (domestic service 1, flat rate only).
    Raises _PublishValidationError with plain words on any bad field.
    """
    domestic = (prefix == "dom")
    where = "US shipping." if domestic else "international shipping."
    cost_type = str(form.get(prefix + "_cost_type", "") or "").strip().upper()
    if cost_type not in ("FLAT_RATE", "CALCULATED"):
        raise _PublishValidationError(
            "Pick flat rate or calculated for " + where)
    services = []
    for n in (1, 2):
        # v50: a typed or held-back code fails here, in plain words,
        # before anything is sent to eBay.
        _validate_create_service_code(form, prefix, n)
        code = _create_service_code(form, prefix, n)
        if code is None:
            if n == 1:
                raise _PublishValidationError(
                    "Pick a shipping service for " + where)
            continue
        entry = {"shippingServiceCode": code}
        if cost_type == "FLAT_RATE":
            if (domestic and n == 1
                    and form.get(prefix + "_free_shipping")):
                # Official rule: freeShipping only on the first
                # domestic service; eBay zeroes its cost automatically.
                entry["shippingCost"] = {"currency": "USD", "value": "0.00"}
                entry["freeShipping"] = True
            else:
                entry["shippingCost"] = {
                    "currency": "USD",
                    "value": _money_value(form.get(f"{prefix}_cost_{n}"))}
                # Official rule: international freeShipping is false,
                # and only the first domestic service may ever be free.
                entry["freeShipping"] = False
        if not domestic:
            # Worldwide self-ship international (eBay KB shape, on the
            # service). eBay International Shipping is NOT set here:
            # it is account-level, never a policy field for EBAY_US.
            entry["shipToLocations"] = {
                "regionIncluded": [{"regionName": "Worldwide",
                                    "regionType": "WORLDWIDE"}]}
        services.append(entry)
    return {"optionType": "DOMESTIC" if domestic else "INTERNATIONAL",
            "costType": cost_type,
            "shippingServices": services}


def _build_fulfillment_policy_body(form):
    """Validate the create-policy form into a FulfillmentPolicyRequest.

    `form` is the JSON dict from the listing page (all values from
    proper controls, nothing defaulted from a name). Raises
    _PublishValidationError with plain words on any bad field.
    Pure: no network, no token — unit-tested directly.
    """
    if not isinstance(form, dict):
        raise _PublishValidationError("Fill in the new policy form first.")
    name = str(form.get("name", "") or "").strip()
    if not name:
        raise _PublishValidationError("Give the new policy a name.")
    # v47: eBay's official FulfillmentPolicyRequest caps the name at 64
    # characters; the app used to allow 100, so a long name reached
    # eBay and came back as error 20403 "Invalid ." (live Nov 8).
    if len(name) > 64:
        raise _PublishValidationError(
            "Keep the policy name under 64 characters. "
            "That is eBay's limit.")
    description = str(form.get("description", "") or "").strip()
    if len(description) > 250:
        raise _PublishValidationError(
            "Keep the policy description under 250 characters.")
    pickup_only = bool(form.get("pickup_only"))
    body = {"name": name, "marketplaceId": "EBAY_US"}
    if description:
        body["description"] = description
    if pickup_only:
        # No shipping options at all: the List-time gate flags this
        # policy as unusable for a shipped listing (preserved v32/v35
        # behavior); the review screen warns about it in plain words.
        # handlingTime is not applicable for pickup-only (official
        # type page), so it is omitted, not guessed.
        body["localPickup"] = True
        return body
    if form.get("local_pickup"):
        body["localPickup"] = True
    options = [_build_shipping_option(form, "dom")]
    if form.get("ship_international"):
        options.append(_build_shipping_option(form, "intl"))
    handling_raw = str(form.get("handling_days", "") or "").strip()
    try:
        days = int(handling_raw)
    except (TypeError, ValueError):
        raise _PublishValidationError(
            "Enter the handling time in business days (0 to 30).")
    if days < 0 or days > 30:
        raise _PublishValidationError(
            "Handling time must be 0 to 30 business days.")
    # Official TimeDuration shape: business days from cleared payment
    # to the carrier scan.
    body["handlingTime"] = {"unit": "DAY", "value": days}
    body["shippingOptions"] = options
    return body


def _fulfillment_policy_by_name(token, name):
    """Return the policy dict with this exact name, or None.

    GET .../fulfillment_policy/get_by_policy_name with marketplace_id
    + name. A 404 means no such policy; any other failure propagates
    (never misread as "not found").
    """
    qs = urlencode({"marketplace_id": "EBAY_US", "name": name})
    try:
        body = _ebay_call(
            "GET",
            "/sell/account/v1/fulfillment_policy/get_by_policy_name?" + qs,
            token)
    except _EbayApiError as exc:
        if exc.status == 404:
            return None
        raise
    if isinstance(body, dict) and body.get("fulfillmentPolicyId"):
        return body
    return None


def _account_token_or_response():
    """(token, None) for Account API calls, or (None, response) on error.

    Mirrors the GET policies handler's mapping: scope signal for a
    stale token, 400 for an auth failure, 502 for anything else —
    never a bare error, never a blind token wipe.
    """
    try:
        return _ebay_access_token(), None
    except _NeedsScopeReconnect as exc:
        return None, (jsonify({"needs_scope_reconnect": True,
                               "error": str(exc)}), 200)
    except _EbayAuthError as exc:
        if str(exc) == SCOPE_RECONNECT_MSG:
            return None, (jsonify({"needs_scope_reconnect": True,
                                   "error": str(exc)}), 200)
        return None, (jsonify({"error": str(exc)}), 400)
    except RuntimeError as exc:
        if str(exc) == SCOPE_RECONNECT_MSG:
            return None, (jsonify({"needs_scope_reconnect": True,
                                   "error": str(exc)}), 200)
        return None, (jsonify({"error": str(exc)}), 502)


def _create_success_response(token, policy):
    """Fresh policy list + the created policy's ID, for the dropdown.

    The list is re-read so the dropdown reflects reality (including
    the new policy's cost type for the chooser). If the re-read misses
    the new policy, its own entry is appended so the select still works.
    """
    policy_id = str(policy.get("fulfillmentPolicyId", "") or "").strip()
    try:
        listing = _ebay_call(
            "GET",
            "/sell/account/v1/fulfillment_policy?marketplace_id=EBAY_US",
            token)
    except RuntimeError:
        # Best-effort refresh only: _EbayApiError and network failures
        # alike must not turn a successful create into a 500 — the
        # fallback below still returns the created policy's entry.
        listing = None
    policies = []
    if isinstance(listing, dict):
        for p in (listing.get("fulfillmentPolicies") or []):
            if isinstance(p, dict):
                policies.append(_policy_pick_entry(p))
    if policy_id and not any(p["id"] == policy_id for p in policies):
        policies.append(_policy_pick_entry(policy))
    return jsonify({"policy_id": policy_id, "policies": policies})


@app.route("/api/ebay/shipping-services", methods=["GET"])
def api_ebay_shipping_services():
    """v41: service codes for the create-policy form, split by type.

    Harvested from the account's own policies (proven valid there)
    plus the documented domestic set. A 403 maps to the reconnect
    signal, exactly like the policy list.
    """
    token, err = _account_token_or_response()
    if err is not None:
        return err
    try:
        listing = _ebay_call(
            "GET",
            "/sell/account/v1/fulfillment_policy?marketplace_id=EBAY_US",
            token)
    except _EbayApiError as exc:
        if exc.status == 403:
            return jsonify({"needs_scope_reconnect": True,
                            "error": SCOPE_RECONNECT_MSG}), 200
        return jsonify({"error": str(exc)}), 502
    policies = []
    if isinstance(listing, dict):
        for p in (listing.get("fulfillmentPolicies") or []):
            if isinstance(p, dict):
                policies.append(p)
    harvested = _harvest_shipping_services(policies)
    # v50: the create form offers everything the picker offers EXCEPT
    # codes held back from create (UPSGroundSaver: not in eBay's enum,
    # unproven on create). The matcher and display keep the full
    # lists — only the create form is narrowed.
    harvested["create_domestic"] = [
        s for s in harvested.get("domestic", [])
        if s.get("code") not in CREATE_EXCLUDED_SERVICE_CODES]
    harvested["create_international"] = [
        s for s in harvested.get("international", [])
        if s.get("code") not in CREATE_EXCLUDED_SERVICE_CODES]
    return jsonify(harvested)


@app.route("/api/ebay/policy-for-service", methods=["POST"])
def api_ebay_policy_for_service():
    """v42: find the policy for a carrier + service pick.

    The listing page's carrier picker asks for a policy that ships
    with this service. Returns {"policy_id", "name"} for the first
    match, or {"policy_id": null} when no policy fits. v43: a flat
    policy carrying the service is reported honestly instead ("Your
    flat policy X already offers this service") as
    {"policy_id": null, "flat_policy_id": ..., "flat_name": ...},
    and the page offers to select it; only when no policy at all
    carries the service does the page open the v41 create form
    prefilled with it. A policy only
    matches when: its domestic option charges by weight (CALCULATED —
    the carrier picker is the weight-driven path; flat/free policies
    stay on the saved-policy dropdown), one of its domestic services
    is the requested code, and it has NO international option (the
    eBay International Shipping ONLY decision: a policy with
    self-ship international must never be picked silently). v43: an
    INTERNATIONAL option with no services at all (an empty shell eBay
    may serialize on a domestic-only policy) does not disqualify.
    A 403
    maps to the reconnect signal, exactly like the policy list. When
    there is no match, the page opens the v41 create form prefilled
    with this service, and the review-before-create screen still
    stands — nothing is created by this endpoint.
    """
    form = request.get_json(force=True) or {}
    carrier = _canonical_carrier(form.get("carrier", ""))
    # v49: the requested code is canonicalized, so a pick of Ground
    # Advantage (or an old saved USPSGroundAdvantage) matches a policy
    # carrying USPSParcel — and a policy carrying USPSGroundAdvantage
    # matches too, because its codes are canonicalized below.
    service_code = _canonical_service_code(form.get("service_code", ""))
    if carrier is None:
        return jsonify({"error": "Pick a carrier first (USPS, UPS, or FedEx)."}), 400
    if not service_code:
        return jsonify({"error": "Pick a service first."}), 400
    token, err = _account_token_or_response()
    if err is not None:
        return err
    try:
        listing = _ebay_call(
            "GET",
            "/sell/account/v1/fulfillment_policy?marketplace_id=EBAY_US",
            token)
    except _EbayApiError as exc:
        if exc.status == 403:
            return jsonify({"needs_scope_reconnect": True,
                            "error": SCOPE_RECONNECT_MSG}), 200
        return jsonify({"error": str(exc)}), 502
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    policies = []
    if isinstance(listing, dict):
        for p in (listing.get("fulfillmentPolicies") or []):
            if isinstance(p, dict):
                policies.append(p)
    flat_match = None
    not_specified_match = None
    for p in policies:
        options = p.get("shippingOptions") or []
        domestic = None
        has_international = False
        for opt in options:
            if not isinstance(opt, dict):
                continue
            opt_type = str(opt.get("optionType", "") or "").strip().upper()
            if opt_type == "DOMESTIC":
                domestic = opt
            elif opt_type == "INTERNATIONAL":
                # v43: only a real self-ship international service
                # disqualifies. eBay may serialize an empty
                # INTERNATIONAL option shell (no shippingServices key,
                # or an empty list) on a domestic-only policy; that
                # shell is not self-ship international, and treating
                # it as one would leave no policy ever matching.
                services = opt.get("shippingServices") or []
                if any(isinstance(s, dict) and
                       str(s.get("shippingServiceCode", "") or "").strip()
                       for s in services):
                    has_international = True
        if domestic is None or has_international:
            continue
        codes = [_canonical_service_code(s.get("shippingServiceCode", ""))
                 for s in (domestic.get("shippingServices") or [])
                 if isinstance(s, dict)]
        codes = [c for c in codes if c]
        if service_code not in codes:
            continue
        cost_type = str(domestic.get("costType", "") or "").strip().upper()
        if cost_type == "CALCULATED":
            return jsonify({
                "policy_id": str(p.get("fulfillmentPolicyId", "") or "").strip(),
                "name": str(p.get("name", "") or "").strip(),
                "flat_policy_id": None, "flat_name": None,
                "not_specified_policy_id": None,
                "not_specified_name": None})
        # v43: the matcher is calculated-only by design, but a flat
        # policy carrying the service is still worth reporting
        # honestly (the page offers it instead of claiming no policy
        # exists). First flat match wins; a calculated match above
        # always wins over it.
        if cost_type == "FLAT_RATE" and flat_match is None:
            flat_match = p
        # v50: same honest treatment for a policy whose price type is
        # NOT_SPECIFIED — it still offers the service, so report it
        # by name instead of saying no policy exists and opening the
        # create form toward a duplicate. The publish gate still
        # decides whether it can list (it raises the pick signal if
        # eBay cannot use it), so reporting it never silently lists
        # on a policy that cannot ship.
        if cost_type == "NOT_SPECIFIED" and not_specified_match is None:
            not_specified_match = p
    if flat_match is not None:
        return jsonify({
            "policy_id": None,
            "flat_policy_id": str(flat_match.get("fulfillmentPolicyId", "") or "").strip(),
            "flat_name": str(flat_match.get("name", "") or "").strip(),
            "not_specified_policy_id": None,
            "not_specified_name": None})
    if not_specified_match is not None:
        return jsonify({
            "policy_id": None,
            "flat_policy_id": None, "flat_name": None,
            "not_specified_policy_id": str(
                not_specified_match.get("fulfillmentPolicyId", "") or "").strip(),
            "not_specified_name": str(
                not_specified_match.get("name", "") or "").strip()})
    return jsonify({"policy_id": None, "flat_policy_id": None, "flat_name": None,
                    "not_specified_policy_id": None, "not_specified_name": None})


@app.route("/api/ebay/fulfillment-policies/create", methods=["POST"])
def api_ebay_fulfillment_policy_create():
    """v41: create a shipping policy on the account, then return it.

    Review-before-create lives on the listing page: this endpoint only
    runs after the seller confirmed the exact policy. Body is the form
    JSON (see _build_fulfillment_policy_body) plus an optional retry
    flag. A retry first re-reads by name, so a previous attempt whose
    reply was lost is reused instead of duplicated. A name already
    used answers 409 with a plain message (the form keeps its values
    client-side). A network failure with unknown outcome re-reads by
    name too; if nothing is found it reports unconfirmed (check Seller
    Hub before retrying) instead of assuming anything.
    """
    form = request.get_json(force=True) or {}
    try:
        body = _build_fulfillment_policy_body(form)
    except _PublishValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    token, err = _account_token_or_response()
    if err is not None:
        return err
    name = body["name"]
    if form.get("retry"):
        try:
            existing = _fulfillment_policy_by_name(token, name)
        except _EbayApiError as exc:
            if exc.status == 403:
                return jsonify({"needs_scope_reconnect": True,
                                "error": SCOPE_RECONNECT_MSG}), 200
            return jsonify({"error": str(exc)}), 502
        except RuntimeError as exc:
            # Network failure during the reuse read: report it plainly
            # instead of a 500; nothing was posted in this branch.
            return jsonify({"error": str(exc)}), 502
        if existing is not None:
            return _create_success_response(token, existing)
    try:
        created = _ebay_call(
            "POST", "/sell/account/v1/fulfillment_policy", token, body)
    except _EbayApiError as exc:
        if exc.status == 403:
            return jsonify({"needs_scope_reconnect": True,
                            "error": SCOPE_RECONNECT_MSG}), 200
        if exc.status == 409 or exc.error_id == "20418":
            return jsonify({
                "error": "That name is already used on your eBay account. "
                         "Pick a different name.",
                "name_taken": True}), 409
        return jsonify({"error": str(exc)}), 502
    except RuntimeError:
        # Network failure with unknown outcome: never blind-retry.
        # A lost success is recovered by name; anything else is
        # reported as unconfirmed, not assumed either way.
        try:
            existing = _fulfillment_policy_by_name(token, name)
        except Exception:
            existing = None
        if existing is not None:
            return _create_success_response(token, existing)
        return jsonify({
            "error": "Could not confirm whether the policy was created. "
                     "Check Seller Hub before trying again, so you do "
                     "not create a duplicate.",
            "unconfirmed": True}), 502
    policy_id = ""
    if isinstance(created, dict):
        policy_id = str(created.get("fulfillmentPolicyId", "") or "").strip()
    if not policy_id:
        try:
            existing = _fulfillment_policy_by_name(token, name)
        except RuntimeError:
            existing = None
        if existing is not None:
            return _create_success_response(token, existing)
        return jsonify({
            "error": "eBay created the policy but did not return its number. "
                     "Refresh the shipping list and pick it by name."}), 502
    return _create_success_response(
        token, {"fulfillmentPolicyId": policy_id})


@app.route("/api/ebay/category-conditions", methods=["GET"])
def api_ebay_category_conditions():
    """v35: the Condition dropdown's per-category list. Returns the
    category's allowed conditions (value + plain label) from the
    Metadata API, plus whether the category requires a condition at
    all. When the fetch fails, `available` is False and the static
    list is returned instead, so the page keeps the full dropdown plus
    a plain hint that eBay will decide — never a block, never an
    empty dropdown.
    """
    category_id = str(request.args.get("category_id", "") or "").strip()
    allowed, required = _category_conditions(category_id)
    if allowed is None:
        return jsonify({
            "conditions": [{"value": v, "label": l} for v, l in CONDITIONS],
            "condition_required": True,
            "available": False,
        })
    return jsonify({
        "conditions": [{"value": e, "label": CONDITION_DISPLAY.get(e, e)}
                       for e in allowed],
        "condition_required": bool(required),
        "available": True,
    })


@app.route("/api/ebay/publish", methods=["POST"])
def api_ebay_publish():
    body = request.get_json(force=True) or {}
    draft_id = str(body.get("draft_id", ""))
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    if d.get("ebay_listing_id"):
        return jsonify({
            "error": "This draft is already listed on eBay.",
            "listing_url": d.get("ebay_listing_url", ""),
            "listing_id": d.get("ebay_listing_id", ""),
        }), 409

    title = str(body.get("title", d.get("title", ""))).strip()[:80]
    description = str(body.get("description", d.get("description", ""))).strip()
    price_raw = str(body.get("price", d.get("price", ""))).strip()
    # v6: condition comes from the listing page, falling back to the draft's
    # condition field. Empty means unset: we do NOT default to NEW,
    # because silently calling a used item "new" misleads the buyer.
    # v35: the compliance check inside _do_publish reports a missing
    # condition together with every other problem, instead of eBay's
    # own error arriving later.
    condition = str(body.get("condition", "") or d.get("condition", "")).strip()
    condition_details = str(body.get("condition_details", "")
                            or d.get("condition_details", "")).strip()[:1000]
    category_id = str(body.get("category_id", "") or d.get("category_id", "")).strip()
    fulfillment_id = str(body.get("fulfillment_policy_id")
                         or d.get("fulfillment_policy_id")
                         or EBAY_FULFILLMENT_POLICY_ID).strip()
    payment_id = str(body.get("payment_policy_id")
                     or d.get("payment_policy_id")
                     or EBAY_PAYMENT_POLICY_ID).strip()
    return_id = str(body.get("return_policy_id")
                    or d.get("return_policy_id")
                    or EBAY_RETURN_POLICY_ID).strip()
    # v8: listing-page aspect fields (required/recommended item specifics) arrive in
    # the body and overlay the draft's attributes.
    attributes = dict(d.get("attributes") or {})
    body_attrs = body.get("attributes")
    if isinstance(body_attrs, dict):
        for k, v in body_attrs.items():
            attributes[str(k)] = v

    # v35: no early single-error returns here anymore. The endpoint
    # assembles f and lets _do_publish's compliance check report ALL
    # problems at once — a draft with three things wrong used to hear
    # only the first. Price and Best Offer parse results ride along as
    # error strings so compliance can include them in the same report.
    try:
        price_val = round(float(price_raw), 2)
        if price_val <= 0:
            raise ValueError()
        price_error = None
    except (ValueError, TypeError):
        price_val = None
        price_error = "Set a price above $0 before listing."
    # v63: quantity. The listing page sends it with every publish;
    # an old draft carries no quantity key at all and publishes as 1
    # (the field's default). A value that is actually there must be a
    # whole number of 1 or more — anything else rides into f as a
    # quantity_error so the compliance check reports it with every
    # other problem instead of eBay's own error arriving later.
    quantity_raw = body.get("quantity")
    if quantity_raw is None:
        quantity_raw = d.get("quantity")
    if quantity_raw is None:
        quantity, quantity_error = 1, None
    else:
        quantity, quantity_error = _parse_quantity(quantity_raw)
    # v9: best offer. The toggle and optional auto prices come from the
    # listing page, falling back to the draft's saved values. Toggle off =
    # today's behavior, unchanged (no bestOfferTerms sent).
    best_offer = bool(body.get("best_offer", d.get("best_offer", False)))
    decline_raw = str(body.get("best_offer_auto_decline",
                               d.get("best_offer_auto_decline", "")) or "")
    accept_raw = str(body.get("best_offer_auto_accept",
                              d.get("best_offer_auto_accept", "")) or "")
    best_offer_terms, bo_error = _best_offer_terms(best_offer, decline_raw,
                                                   accept_raw, price_val)
    # v35: bo_error rides into f for the compliance report (see above);
    # it is not returned early anymore.

    # v35: a lone weight-unit default (OUNCE) is not a package — only
    # a weight value or a dimension counts (see _package_has_content).
    # The assembled dict still carries the unit for validation when a
    # real block is present. v42: the page sends pounds + ounces
    # boxes; they win when either holds a value, and the legacy
    # single value + unit is the fallback (old drafts, other callers).
    package = None
    _pkg_raw = {k: str(body.get(k, "") or "").strip() for k in (
        "package_weight_lb", "package_weight_oz",
        "package_length", "package_width", "package_height")}
    # v42: the lb/oz conversion raises on a non-numeric weight, so it
    # sits inside this try — the seller hears a plain 400, never a 500.
    try:
        if str(_pkg_raw.get("package_weight_lb") or "").strip() or \
                str(_pkg_raw.get("package_weight_oz") or "").strip():
            package = _package_from_lb_oz(_pkg_raw)
        else:
            _pkg_legacy = {k: str(body.get(k, "") or "").strip() for k in (
                "package_weight_value", "package_weight_unit",
                "package_length", "package_width", "package_height")}
            if _package_has_content(_pkg_legacy):
                package = {"weight_value": _pkg_legacy["package_weight_value"],
                           "weight_unit": _pkg_legacy["package_weight_unit"],
                           "length": _pkg_legacy["package_length"],
                           "width": _pkg_legacy["package_width"],
                           "height": _pkg_legacy["package_height"]}
    except _PublishValidationError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        listing_id, listing_url = _do_publish(d, {
            "title": title,
            "description": description,
            "price_val": price_val,
            "price_error": price_error,
            "quantity": quantity,
            "quantity_error": quantity_error,
            "bo_error": bo_error,
            "condition": condition,
            "condition_details": condition_details,
            "category_id": category_id,
            "fulfillment_id": fulfillment_id,
            "payment_id": payment_id,
            "return_id": return_id,
            "attributes": attributes,
            "best_offer_terms": best_offer_terms,
            "package": package,
            # v34: a policy-pick re-post must discard the pre-pick
            # offer (see _do_publish); normal List taps never set it.
            "fresh_offer": bool(body.get("policy_pick")),
        }, ship_from=body.get("ship_from")
          if isinstance(body.get("ship_from"), dict) else None)
    except _PublishValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    except _EbayAuthError as exc:
        # v33: defense in depth — a scope message converted to an auth
        # error anywhere upstream must still carry the flag, or the
        # Connect button stays hidden (the live v1.31 gap).
        if str(exc) == SCOPE_RECONNECT_MSG:
            return jsonify({"needs_scope_reconnect": True,
                            "error": str(exc)}), 200
        return jsonify({"error": str(exc)}), 400
    except _NeedsShipFromAddress:
        # v31: not a failure — the app shows the one-time ship-from
        # address form and re-posts with it; the publish then proceeds.
        return jsonify({"needs_ship_from": True}), 200
    except _NeedsScopeReconnect as exc:
        # v32: not a failure — the app shows the plain message + the
        # Connect eBay button; one fresh consent grants sell.account
        # and the publish can be retried.
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except _NeedsFulfillmentPolicyChoice as exc:
        # v32: not a failure — the app offers the current policies as
        # a one-tap pick and re-posts with the picked ID.
        # v35: compliance problems found alongside the unusable policy
        # ride along, so the pick screen shows them too.
        return jsonify({"needs_policy_pick": True,
                        "policies": exc.policies,
                        "problems": getattr(exc, "problems", []),
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        # v33: same defense — a bare scope raise must never surface
        # without the flag.
        if str(exc) == SCOPE_RECONNECT_MSG:
            return jsonify({"needs_scope_reconnect": True,
                            "error": str(exc)}), 200
        return jsonify({"error": str(exc)}), 502
    return jsonify({"listing_id": listing_id, "listing_url": listing_url})


@app.route("/api/ebay/batch-publish", methods=["POST"])
def api_ebay_batch_publish():
    """Post several drafts in one go, sequentially, one result per draft.

    The confirmation screen in the app is the review: this endpoint only
    ever publishes drafts the user confirmed there. One draft failing
    never stops the rest. The category comes from the batch screen
    (v29: drafts carry a saved category number from the listing page, but batch still
    uses the one number entered for the whole batch); policies come from
    the saved preset when one exists, otherwise .env (via the helper's
    fallback).
    """
    body = request.get_json(force=True) or {}
    ids = body.get("draft_ids") or []
    category_id = str(body.get("category_id", "") or "").strip()
    if not category_id:
        return jsonify({"error": "Pick a category for the batch first."}), 400
    if not isinstance(ids, list) or not ids:
        return jsonify({"error": "Pick at least one draft first."}), 400
    preset = _load_preset() or {}
    ship_from = body.get("ship_from") \
        if isinstance(body.get("ship_from"), dict) else None
    # v32: a policy pick from the one-tap list overrides preset/.env
    # for the whole re-run (same pattern as the ship-from re-run).
    fulfillment_override = str(body.get("fulfillment_policy_id", "") or "").strip()
    results = []
    for raw_id in ids:
        draft_id = str(raw_id or "")
        d = _load_draft(draft_id) if draft_id else None
        title = (d.get("title", "") if d else "") or "(untitled)"
        if d is None:
            results.append({"draft_id": draft_id, "title": title, "ok": False,
                            "error": "Draft not found."})
            continue
        if d.get("ebay_listing_id"):
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "error": "Already live on eBay."})
            continue
        price_val = _parse_money(d.get("price", ""))
        if price_val is None:
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "error": "No price set."})
            continue
        # v63: quantity, per draft — a draft that never had one
        # publishes as 1, a draft with a bad one is reported and
        # skipped like a draft with no price.
        if "quantity" not in d:
            quantity, quantity_error = 1, None
        else:
            quantity, quantity_error = _parse_quantity(d.get("quantity"))
        if quantity_error:
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "error": quantity_error})
            continue
        title_v = str(d.get("title", "")).strip()[:80]
        if not title_v:
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "error": "The title is empty."})
            continue
        terms, bo_error = _best_offer_terms(
            bool(d.get("best_offer", False)),
            str(d.get("best_offer_auto_decline", "") or ""),
            str(d.get("best_offer_auto_accept", "") or ""), price_val)
        if bo_error:
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "error": bo_error})
            continue
        try:
            listing_id, listing_url = _do_publish(d, {
                "title": title_v,
                "description": str(d.get("description", "")).strip(),
                "price_val": price_val,
                # v63: each draft carries its own quantity (see the
                # per-draft check above); _do_publish sends it on both
                # the inventory item and the offer.
                "quantity": quantity,
                "condition": str(d.get("condition", "") or "").strip(),
                "condition_details": str(d.get("condition_details", "") or "").strip()[:1000],
                "category_id": category_id,
                "fulfillment_id": fulfillment_override or str(preset.get("fulfillment_policy_id", "") or "").strip(),
                "payment_id": str(preset.get("payment_policy_id", "") or "").strip(),
                "return_id": str(preset.get("return_policy_id", "") or "").strip(),
                "attributes": dict(d.get("attributes") or {}),
                "best_offer_terms": terms,
                # v32: batch drafts carry their saved package block
                # (listing-page fields, per draft — framed and unframed
                # parcels differ, so this is never a preset).
                "package": _draft_package(d),
                # v34: fulfillment_override is only ever set by a pick
                # re-run (confirm and ship-from re-runs pass none), so
                # it doubles as the pick flag: a pick re-run discards
                # each draft's pre-pick offer before creating fresh.
                "fresh_offer": bool(fulfillment_override),
            }, ship_from=ship_from)
        except _NeedsShipFromAddress as exc:
            # v31: one draft hitting the empty-location wall tells the
            # whole batch — the rest would hit the same wall. Stop here;
            # the app shows the address form once and re-runs the batch
            # with it (already-listed drafts are skipped above).
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "needs_ship_from": True, "error": str(exc)})
            break
        except _NeedsScopeReconnect as exc:
            # v32: the token lacks sell.account, so every draft would
            # hit the same wall. Stop here; the app shows the plain
            # message and the user reconnects once, then re-runs.
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "needs_scope_reconnect": True,
                            "error": str(exc)})
            break
        except _NeedsFulfillmentPolicyChoice as exc:
            # v32: the stored shipping policy is unusable for every
            # draft in the run. Stop here; the app offers the current
            # policies as a one-tap pick and re-runs with the pick.
            # v35: compliance problems found alongside ride along.
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "needs_policy_pick": True,
                            "policies": exc.policies,
                            "problems": getattr(exc, "problems", []),
                            "error": str(exc)})
            break
        except RuntimeError as exc:
            # v33: a bare scope raise must carry the flag and stop the
            # run (every draft would hit the same wall), like the
            # _NeedsScopeReconnect branch above — never a bare error.
            if str(exc) == SCOPE_RECONNECT_MSG:
                results.append({"draft_id": d["id"], "title": title, "ok": False,
                                "needs_scope_reconnect": True,
                                "error": str(exc)})
                break
            # Covers validation, auth, and eBay-side failures alike: each
            # is reported per draft and never stops the rest.
            results.append({"draft_id": d["id"], "title": title, "ok": False,
                            "error": str(exc)})
            continue
        results.append({"draft_id": d["id"], "title": title, "ok": True,
                        "listing_id": listing_id, "listing_url": listing_url})
    return jsonify({"results": results})


# ---------------------------------------------------------------- v1 routes

@app.route("/")
def index():
    return render_template("index.html",
                           app_version=APP_VERSION,
                           show_qr=bool(os.environ.get("PHONE_URL", "").strip()))


@app.route("/qr.png")
def qr_png():
    """QR code of the phone URL, for opening the app on another device."""
    url = os.environ.get("PHONE_URL", "").strip()
    if not url or not QRCODE_AVAILABLE:
        return ("", 404)
    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")


@app.route("/api/config")
def api_config():
    return jsonify({"gemini_configured": bool(GEMINI_KEY) and GEMINI_KEY != "PASTE_YOUR_KEY_HERE",
                    "max_photos": MAX_PHOTOS,
                    "ebay_configured": _ebay_configured(),
                    "ebay_connected": bool(_load_ebay_tokens())})


@app.route("/api/analyze", methods=["POST"])
def api_analyze():
    files = request.files.getlist("photos")
    if not files:
        return jsonify({"error": "Pick at least one photo first."}), 400
    try:
        draft_id, rels = _store_uploads(files)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        identified = _gemini_identify(rels)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    now = datetime.now().isoformat(timespec="seconds")
    draft = {"id": draft_id, "created": now, "photos": rels, "price": "",
             "condition": "", "condition_details": "",
             # v9: best offer settings. Toggle is a bool; auto prices are kept
             # as raw strings in the draft and validated as money at publish.
             "best_offer": False, "best_offer_auto_decline": "",
             "best_offer_auto_accept": "",
             **identified}
    _save_draft(draft)
    return jsonify({"draft": draft})


@app.route("/api/quick-post", methods=["POST"])
def api_quick_post():
    """Start a listing from photos WITHOUT the AI Identify step.

    Same photo intake as /api/analyze, but the draft starts blank — he
    types the title himself. Never calls Gemini, so it needs no AI key
    and has no AI wait.
    """
    files = request.files.getlist("photos")
    if not files:
        return jsonify({"error": "Pick at least one photo first."}), 400
    try:
        draft_id, rels = _store_uploads(files)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 400
    now = datetime.now().isoformat(timespec="seconds")
    draft = {"id": draft_id, "created": now, "photos": rels, "price": "",
             "condition": "", "condition_details": "",
             "best_offer": False, "best_offer_auto_decline": "",
             "best_offer_auto_accept": "",
             "title": "", "description": "", "category": "",
             "attributes": {}, "identification_notes": ""}
    _save_draft(draft)
    return jsonify({"draft": draft})


@app.route("/api/auto-draft", methods=["POST"])
def api_auto_draft():
    """v50: a blank draft, made the moment the first photo is picked
    or taken — so photos have a home on the server before "Draft my
    listing with AI" or Quick post is ever tapped. No Gemini call,
    no photos yet: the client uploads each photo to it as it arrives
    through the existing draft photo append path. The auto draft is
    an ordinary draft in every other way: it shows in My drafts
    (newest first, "(untitled)" until he types a title), it can be
    deleted there, and Analyze/Quick post reuse it instead of
    making a second draft. An abandoned auto draft just sits in My
    drafts like any other draft — nothing is ever deleted for him.
    """
    now = datetime.now().isoformat(timespec="seconds")
    draft = {"id": uuid.uuid4().hex[:12], "created": now, "photos": [],
             "price": "", "condition": "", "condition_details": "",
             "best_offer": False, "best_offer_auto_decline": "",
             "best_offer_auto_accept": "",
             "title": "", "description": "", "category": "",
             "attributes": {}, "identification_notes": ""}
    _save_draft(draft)
    return jsonify({"draft": draft})


@app.route("/api/resume-draft", methods=["GET"])
def api_resume_draft_get():
    """v50: the draft to return to on launch, or {"draft_id": null}.
    A draft that was listed or deleted since it was remembered is
    forgotten here (and the stale record cleared), so launch never
    offers a finished draft."""
    draft_id = _load_resume_draft_id()
    if not draft_id:
        return jsonify({"draft_id": None})
    d = _load_draft(draft_id)
    if d is None or d.get("ebay_listing_id"):
        _save_resume_draft_id(None)
        return jsonify({"draft_id": None})
    return jsonify({"draft_id": d["id"],
                    "title": str(d.get("title", "") or ""),
                    "photo_count": len(d.get("photos") or []),
                    "updated": str(d.get("updated", "") or "")})


@app.route("/api/resume-draft", methods=["POST"])
def api_resume_draft_set():
    """v50: remember (or clear, with {"draft_id": null}) the draft to
    return to on launch. The client records every draft as it opens
    in the listing page, and clears it on "Start a new item". A
    draft id that does not exist is still stored — the GET above
    validates it and forgets it — so a record can never break
    launch."""
    body = request.get_json(force=True) or {}
    draft_id = str(body.get("draft_id", "") or "").strip()
    _save_resume_draft_id(draft_id or None)
    return jsonify({"draft_id": draft_id or None})


# v51: eBay Browse API image search (search_by_image). The app sends
# the draft's first photo to eBay's own visual matcher and gets back
# active listings that look like it. The Browse API needs an
# application token (client credentials, no user consent);
# _app_token() already fetches and caches exactly that. The image
# half returns ACTIVE listings only: eBay offers no sold-data API
# (the Finding API was decommissioned Feb 2025), so the sold half
# stays the title-based web search and this endpoint never pretends
# otherwise.
SIMILAR_LIMIT = 10
_similar_cache = {}


def _similar_matches(body):
    """Parse a search_by_image reply into plain match rows.

    Keeps only rows with a title and a numeric USD price — the price
    is what "Use this price" sets, so a row without one is useless
    here. Thumbs and links pass through untouched; a missing thumb is
    fine, the row just shows no picture."""
    matches = []
    try:
        items = body.get("itemSummaries") or []
    except AttributeError:
        return matches
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title", "")).strip()
        price = it.get("price") or {}
        try:
            value = float(price.get("value", ""))
        except (TypeError, ValueError):
            continue
        if not title or value <= 0:
            continue
        currency = str(price.get("currency", "USD")).strip() or "USD"
        if currency != "USD":
            continue
        img = it.get("image") or {}
        matches.append({
            "title": title,
            "price": "%.2f" % value,
            "thumb": str(img.get("imageUrl", "") or ""),
            "url": str(it.get("itemWebUrl", "") or ""),
            "item_id": str(it.get("itemId", "") or ""),
        })
        if len(matches) >= SIMILAR_LIMIT:
            break
    return matches


@app.route("/api/drafts/<draft_id>/similar", methods=["GET"])
def api_draft_similar(draft_id):
    """v51: similar items listed now, found from the draft's first photo.

    Never errors hard: every failure comes back as 200 with an empty
    list and a plain-words note, so the image half can never block the
    sold half. Only a missing draft is a 404."""
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    photos = d.get("photos") or []
    if not photos:
        return jsonify({"matches": [],
                        "note": "Add a photo first, then check again."})
    full = _safe_photo_path(photos[0])
    if not full or not os.path.isfile(full):
        return jsonify({"matches": [],
                        "note": "The first photo could not be read. Try again."})
    try:
        stamp = os.path.getmtime(full)
    except OSError:
        stamp = 0
    cache_key = (draft_id, photos[0], str(d.get("category_id", "")).strip(),
                 stamp)
    hit = _similar_cache.get(cache_key)
    if hit and hit[0] > time.time():
        return jsonify({"matches": hit[1], "note": ""})
    try:
        with open(full, "rb") as f:
            image_b64 = base64.b64encode(f.read()).decode()
    except OSError:
        return jsonify({"matches": [],
                        "note": "The first photo could not be read. Try again."})
    try:
        token = _app_token()
    except RuntimeError as exc:
        return jsonify({"matches": [], "note": str(exc)})
    params = {"limit": SIMILAR_LIMIT}
    cat = str(d.get("category_id", "")).strip()
    if cat.isdigit():
        params["category_ids"] = cat
    try:
        resp = requests.post(
            EBAY_API + "/buy/browse/v1/item_summary/search_by_image",
            headers={"Authorization": "Bearer " + token,
                     "Content-Type": "application/json"},
            params=params,
            json={"image": image_b64},
            timeout=30)
    except requests.RequestException as exc:
        return jsonify({"matches": [],
                        "note": f"Could not reach eBay: {exc}"})
    if resp.status_code != 200:
        return jsonify({"matches": [],
                        "note": _plain_ebay_error(resp)})
    try:
        body = resp.json()
    except ValueError:
        return jsonify({"matches": [],
                        "note": "eBay's answer could not be read. Try again."})
    matches = _similar_matches(body)
    _similar_cache[cache_key] = (time.time() + 600, matches)
    if not matches:
        return jsonify({"matches": [],
                        "note": "eBay found no similar items for this photo."})
    return jsonify({"matches": matches, "note": ""})


@app.route("/api/drafts", methods=["GET"])
def api_draft_list():
    out = []
    for fn in sorted(os.listdir(DRAFTS_DIR), reverse=True):
        if not fn.endswith(".json"):
            continue
        try:
            path = os.path.join(DRAFTS_DIR, fn)
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            # v45: sort key is the date shown on the row. "updated" is
            # stamped on every save; "created" is the fallback for a
            # draft that somehow lacks it. ISO strings sort correctly
            # as strings. A draft missing both dates gets "" and sorts
            # last. Filenames are random UUIDs, so the old
            # reverse-filename order was effectively random.
            # v51: "updated" is stamped to the second, so two drafts
            # touched in the same second tie — and a stable sort over
            # random filenames made the tie order a coin flip (the
            # v50 newest-first test failed 4 times in 5 runs). The
            # file's write time breaks the tie: the draft written
            # later is the newer one. It never overrides the date —
            # it only orders drafts whose shown dates are equal.
            # v50: a blank title shows as "(untitled)", not an empty
            # row — a photo-only auto draft (or a blank quick-post
            # draft) has no title yet, and the thumb is its identifier.
            out.append({"id": d["id"], "title": d.get("title") or "(untitled)",
                        "updated": d.get("updated", ""),
                        "listed": bool(d.get("ebay_listing_id")),
                        "thumb": d["photos"][0] if d.get("photos") else None,
                        "_sort": str(d.get("updated") or d.get("created")
                                     or ""),
                        "_mtime": os.path.getmtime(path)})
        except (OSError, KeyError, ValueError):
            continue
    out.sort(key=lambda e: (e["_sort"], e["_mtime"]), reverse=True)
    for e in out:
        del e["_sort"]
        del e["_mtime"]
    return jsonify({"drafts": out})


@app.route("/api/drafts/<draft_id>", methods=["GET"])
def api_draft_get(draft_id):
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    # v68: a stored Brand of "Unknown" reads as "Unbranded" here, so
    # the field he sees says "Unbranded" without him retyping it.
    # The file is fixed on the next autosave, which sends back the
    # value the page shows; every read normalizes, so nothing can
    # resurrect "Unknown" in between.
    d["attributes"] = _normalize_brand(d.get("attributes"))
    return jsonify({"draft": d})


@app.route("/api/drafts/<draft_id>", methods=["PUT"])
def api_draft_save(draft_id):
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    body = request.get_json(force=True) or {}
    for key in ("title", "description", "category", "price", "identification_notes",
                "condition_details", "quantity"):
        if key in body:
            d[key] = str(body[key])[:5000]
    # v6: condition must be one of eBay's condition values (or empty = unset).
    # Invalid values are ignored rather than saved, so a bad write can never
    # corrupt the draft; the publish step validates again.
    if "condition" in body:
        c = str(body["condition"]).strip()
        if not c or c in {v for v, _ in CONDITIONS}:
            d["condition"] = c
    # v9: best offer settings. The toggle is stored as a bool; the auto
    # prices as short raw strings (validated as money at publish time).
    if "best_offer" in body:
        d["best_offer"] = bool(body["best_offer"])
    for key in ("best_offer_auto_decline", "best_offer_auto_accept"):
        if key in body:
            d[key] = str(body[key])[:20]
    # v29: the listing page's eBay fields live in the draft itself (this
    # replaced the v27 separate publish-fields endpoint): the category
    # number + name and the three policy numbers save here with the same
    # draft autosave as everything else, so no separate panel-save chain
    # can lose them. Unknown keys are ignored, so secrets can never be
    # written through this endpoint.
    if "category_id" in body:
        d["category_id"] = str(body["category_id"])[:20]
    if "category_name" in body:
        d["category_name"] = str(body["category_name"])[:200]
    for key in ("fulfillment_policy_id", "payment_policy_id", "return_policy_id"):
        if key in body:
            d[key] = str(body[key])[:30]
    # v32: package weight + size save with the same draft autosave.
    # Deliberately NOT part of the preset (framed and unframed parcels
    # differ), so these keys live only on the draft. v42: the weight
    # is pounds + ounces boxes now; the legacy single value + unit
    # keys are still accepted (old drafts) but no longer written by
    # the page. The carrier + service pick is saved per draft too, so
    # it restores — it is a convenience that resolves to a policy,
    # never the publish itself (the policy number decides).
    for key in ("package_weight_value", "package_weight_lb",
                "package_weight_oz", "package_length",
                "package_width", "package_height"):
        if key in body:
            d[key] = str(body[key])[:20]
    if "package_weight_unit" in body:
        u = str(body["package_weight_unit"]).strip().upper()
        if u in ("POUND", "OUNCE"):
            d["package_weight_unit"] = u
    if "ship_carrier" in body:
        d["ship_carrier"] = _canonical_carrier(body["ship_carrier"]) or ""
    if "ship_service_code" in body:
        # v50: canonicalize on save too, so the rejected code
        # USPSGroundAdvantage can never sit in storage waiting for a
        # future direct read. Every consumer already canonicalizes on
        # read; this closes the storage side.
        d["ship_service_code"] = _canonical_service_code(str(body["ship_service_code"])[:60])
    if "attributes" in body and isinstance(body["attributes"], dict):
        # v68: normalize on save too (v50 precedent for the service
        # code), so a Brand of "Unknown" can never sit in storage
        # waiting for a future direct read. Every consumer already
        # normalizes on read; this closes the storage side.
        d["attributes"] = _normalize_brand(
            {str(k)[:80]: str(v)[:200] for k, v in body["attributes"].items()})
    _save_draft(d)
    return jsonify({"draft": d})


@app.route("/api/drafts/<draft_id>", methods=["DELETE"])
def api_draft_delete(draft_id):
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    os.remove(_draft_path(draft_id))
    # v50: a deleted draft is never the resume target again.
    _clear_resume_if(draft_id)
    return jsonify({"ok": True})


@app.route("/api/preset", methods=["GET"])
def api_preset_get():
    return jsonify({"preset": _load_preset()})


@app.route("/api/preset", methods=["POST"])
def api_preset_save():
    """Save one 'usual settings' preset. Re-saving overwrites it.
    Holds settings only (condition, category, policies, Best Offer) —
    never keys, which stay in .env."""
    body = request.get_json(force=True) or {}
    return jsonify({"preset": _save_preset(_clean_preset(body))})


@app.route("/api/drafts/<draft_id>/reanalyze", methods=["POST"])
def api_reanalyze(draft_id):
    d = _load_draft(draft_id)
    if d is None or not d.get("photos"):
        return jsonify({"error": "Draft not found or has no photos."}), 404
    try:
        identified = _gemini_identify(d["photos"])
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 502
    d.update(identified)  # keeps the price he already typed
    _save_draft(d)
    return jsonify({"draft": d})


@app.route("/api/drafts/<draft_id>/photos.zip", methods=["GET"])
def api_photos_zip(draft_id):
    d = _load_draft(draft_id)
    if d is None or not d.get("photos"):
        return jsonify({"error": "Draft not found or has no photos."}), 404
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, rel in enumerate(d["photos"], 1):
            full = os.path.join(PHOTOS_DIR, rel)
            if os.path.isfile(full):
                zf.write(full, f"photo-{i}.jpg")
    buf.seek(0)
    return send_file(buf, mimetype="application/zip",
                     as_attachment=True, download_name=f"listing-{draft_id}-photos.zip")


@app.route("/api/drafts/<draft_id>/photos", methods=["POST"])
def api_draft_add_photos(draft_id):
    """v36: append photos to an existing draft (listing-page intake).
    Appends only — an append never replaces existing photos; reorder
    via the v40 move endpoint. The 24 cap is enforced with a plain
    message instead of a silent drop. Added photos are ordinary draft
    photos: same folder, same publish and zip inclusion, same editor."""
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    files = request.files.getlist("photos")
    if not files:
        return jsonify({"error": "Choose at least one photo."}), 400
    if len(d.get("photos") or []) >= MAX_PHOTOS:
        return jsonify({"error": f"This listing already has {MAX_PHOTOS} photos."}), 400
    added, dropped = _append_uploads(d, files)
    if added == 0:
        return jsonify({"error": "No usable photos found. Try JPG or PNG files."}), 400
    _save_draft(d)
    return jsonify({"draft": d, "added": added, "dropped": dropped})


@app.route("/api/drafts/<draft_id>/photos/<int:index>/replace", methods=["POST"])
def api_draft_replace_photo(draft_id, index):
    """v36: replace one draft photo in place (listing-page editor save).
    The replacement overwrites the same stored file, so ordering, publish
    inclusion, and zip contents are unchanged. The index comes from the
    draft's own stored list, never from user input, so no path tricks."""
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    photos = d.get("photos") or []
    if index < 0 or index >= len(photos):
        return jsonify({"error": "Photo not found."}), 404
    fs = request.files.get("photo")
    if fs is None:
        return jsonify({"error": "Choose a photo."}), 400
    full = os.path.join(PHOTOS_DIR, photos[index])
    if not _save_image_file(fs, full):
        return jsonify({"error": "That photo couldn't be read. Try a JPG or PNG file."}), 400
    _save_draft(d)
    return jsonify({"draft": d})


def _safe_photo_path(rel):
    """Resolve a draft photo rel inside PHOTOS_DIR, or None if it escapes."""
    full = os.path.normpath(os.path.join(PHOTOS_DIR, rel))
    base = os.path.normpath(PHOTOS_DIR)
    if full != base and not full.startswith(base + os.sep):
        return None
    return full


def _renumber_draft_photos(d):
    """v40: renumber a draft's surviving photos to folder/1..k.jpg in order.

    Delete leaves gaps (folder/1.jpg, folder/3.jpg), and _append_uploads
    numbers the next upload len(existing)+1 — a gap would let a new
    upload overwrite a surviving photo. Renumbering keeps the list and
    the files in lockstep. Entries whose files are gone are dropped
    (they can neither publish nor zip). Two-pass rename (temp names
    first) so no rename ever clobbers a survivor."""
    photos = d.get("photos") or []
    if not photos:
        return
    folder = photos[0].split("/")[0]
    target_dir = os.path.join(PHOTOS_DIR, folder)
    os.makedirs(target_dir, exist_ok=True)
    kept = []
    seen = set()
    for rel in photos:
        full = _safe_photo_path(rel)
        if full is not None and full not in seen and os.path.isfile(full):
            seen.add(full)
            kept.append(full)
    temped = []
    for i, full in enumerate(kept, 1):
        tmp = os.path.join(os.path.dirname(full), f".tmp-renumber-{i}.jpg")
        os.rename(full, tmp)
        temped.append(tmp)
    d["photos"] = []
    for i, tmp in enumerate(temped, 1):
        final = os.path.join(target_dir, f"{i}.jpg")
        os.rename(tmp, final)
        d["photos"].append(f"{folder}/{i}.jpg")


@app.route("/api/drafts/<draft_id>/photos/<int:index>", methods=["DELETE"])
def api_draft_delete_photo(draft_id, index):
    """v40: delete one draft photo (listing-page Delete button). Removes
    the entry from the draft's photo list AND the stored file, then
    renumbers survivors so later appends never overwrite one. The draft
    is saved; the updated draft is returned. Photo changes never touch
    a published listing: ebay_* fields are left alone."""
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    photos = d.get("photos") or []
    if index < 0 or index >= len(photos):
        return jsonify({"error": "Photo not found."}), 404
    rel = photos.pop(index)
    full = _safe_photo_path(rel)
    if full is not None and os.path.isfile(full):
        try:
            os.remove(full)
        except OSError:
            pass
    _renumber_draft_photos(d)
    if "/" in rel:
        try:
            os.rmdir(os.path.join(PHOTOS_DIR, rel.split("/")[0]))
        except OSError:
            pass  # folder still holds photos, or is already gone
    _save_draft(d)
    return jsonify({"draft": d})


@app.route("/api/drafts/<draft_id>/photos/<int:index>/move", methods=["POST"])
def api_draft_move_photo(draft_id, index):
    """v40: move one draft photo left/right (listing-page arrange arrows).
    v44: drag reorder posts {"to": n} instead — same endpoint, the photo
    lands at final index n. Direction swaps adjacent entries; "to" pops
    the photo out and inserts it at n. Either way publish sends
    imageUrls in this order, so the first photo stays the main one.
    Edge moves are plain errors; a "to" equal to the photo's own slot
    is a no-op success."""
    d = _load_draft(draft_id)
    if d is None:
        return jsonify({"error": "Draft not found."}), 404
    photos = d.get("photos") or []
    if index < 0 or index >= len(photos):
        return jsonify({"error": "Photo not found."}), 404
    data = request.get_json(silent=True) or {}
    to = data.get("to")
    if to is not None:
        if not isinstance(to, int) or isinstance(to, bool):
            return jsonify({"error": "Move to a photo number."}), 400
        if to < 0 or to >= len(photos):
            return jsonify({"error": "That spot is past the last photo."}), 400
        if to != index:
            photos.insert(to, photos.pop(index))
    else:
        direction = data.get("direction")
        if direction == "left":
            if index == 0:
                return jsonify({"error": "That photo is already first."}), 400
            photos[index - 1], photos[index] = photos[index], photos[index - 1]
        elif direction == "right":
            if index == len(photos) - 1:
                return jsonify({"error": "That photo is already last."}), 400
            photos[index + 1], photos[index] = photos[index], photos[index + 1]
        else:
            return jsonify({"error": "Move left or right."}), 400
    _save_draft(d)
    return jsonify({"draft": d})


def _photo_file_hash(full):
    h = hashlib.sha256()
    with open(full, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _draft_photo_hashes(photos):
    """v57: sha256 of each draft photo's bytes, in order (None when the
    file is gone). The revise flow matches hashes to the stored eBay
    URLs, so an unchanged photo keeps its URL and only changed or new
    photos are uploaded."""
    out = []
    for rel in photos or []:
        full = _safe_photo_path(rel)
        if full is None or not os.path.isfile(full):
            out.append(None)
        else:
            out.append(_photo_file_hash(full))
    return out


def _log_ebay_failure(context, exc):
    """v57: never discard an eBay failure — status + errorId + message
    go to the log (no tokens, no photo bytes) so the next failure names
    its code instead of arriving as a bare sentence."""
    app.logger.warning("ebay failure [%s]: status=%s error_id=%s message=%s",
                       context, getattr(exc, "status", None),
                       getattr(exc, "error_id", ""), str(exc)[:300])


def _revise_photo_plan(d, token):
    """v57: compare a listed draft's local photos with the live
    listing's photos and plan a photos-only update. GET only — nothing
    is sent to eBay by this function. Returns the live item body, the
    new photo list (None where a photo still needs uploading), the
    upload indexes, the removed count, the reordered flag, and the plain
    change lines the confirm screen shows. Raises RuntimeError with a
    plain message on any failure.

    The stored record (ebay_image_urls + ebay_photo_hashes, written at
    publish and after each successful update) is trusted only when it
    still lines up with what eBay shows now, same URLs in the same
    order. Anything else means the photos changed somewhere other than
    this app — or this is a draft published before v57 kept the record —
    so every photo is uploaded once and the confirm screen says so
    plainly instead of guessing which ones changed."""
    sku = (d.get("ebay_sku") or ("la" + d["id"])).strip()
    try:
        item = _ebay_call("GET",
                          f"/sell/inventory/v1/inventory_item/{sku}", token)
    except _EbayApiError as exc:
        if getattr(exc, "status", None) == 404:
            raise RuntimeError(
                "eBay no longer has this item. It may have been ended, "
                "sold, or removed on eBay's side. Check Seller Hub.")
        raise
    if not isinstance(item, dict):
        raise RuntimeError(
            "eBay returned something unexpected for this item. Try again.")
    product = item.get("product") or {}
    live_urls = [str(u) for u in (product.get("imageUrls") or [])
                 if str(u).strip()]
    photos = d.get("photos") or []
    if not photos:
        raise RuntimeError("This listing has no photos to update.")
    missing = []
    current_hashes = []
    for i, rel in enumerate(photos):
        full = _safe_photo_path(rel)
        if full is None or not os.path.isfile(full):
            missing.append(i + 1)
            current_hashes.append(None)
        else:
            current_hashes.append(_photo_file_hash(full))
    if missing:
        raise RuntimeError(
            "Photo " + ", ".join("#%d" % n for n in missing) +
            " is missing from this phone, so the live listing cannot be "
            "rebuilt from it. Re-add the photo, then try again.")
    stored_urls = [str(u) for u in (d.get("ebay_image_urls") or [])
                   if str(u).strip()]
    stored_hashes = d.get("ebay_photo_hashes") or []
    trusted = (len(stored_urls) == len(stored_hashes) == len(live_urls)
               and stored_urls == live_urls
               and all(isinstance(h, str) and h for h in stored_hashes))
    uploads = []
    new_urls = []
    reused = 0
    used_stored = set()
    if trusted:
        for i, h in enumerate(current_hashes):
            match = None
            for j, sh in enumerate(stored_hashes):
                if j not in used_stored and sh == h:
                    match = j
                    break
            if match is None:
                uploads.append(i)
                new_urls.append(None)
            else:
                used_stored.add(match)
                new_urls.append(stored_urls[match])
                reused += 1
        removed = len(live_urls) - reused
        surviving_old = [stored_hashes[j] for j in sorted(used_stored)]
        surviving_new = [current_hashes[i] for i in range(len(current_hashes))
                         if new_urls[i] is not None]
        reordered = surviving_old != surviving_new
    else:
        uploads = list(range(len(photos)))
        new_urls = [None] * len(photos)
        reused = 0
        reordered = False
    # A replaced photo is not a removed one: every upload stands in
    # for one live photo, so only the live photos left over after the
    # reuses and the replacements count as removed.
    removed = max(0, len(live_urls) - reused - len(uploads))
    changes = []
    if not trusted:
        if stored_urls or stored_hashes:
            changes.append(
                "eBay's photos for this listing changed somewhere other "
                "than this app, so all %d photos will be uploaded fresh."
                % len(photos))
        else:
            changes.append(
                "The app has no record of which photos eBay already has "
                "for this listing, so all %d photos will be uploaded."
                % len(photos))
    else:
        for i in uploads:
            if i < len(stored_hashes):
                changes.append("Photo %d was edited and will be uploaded."
                               % (i + 1))
            else:
                changes.append("Photo %d is new and will be uploaded."
                               % (i + 1))
        if removed:
            changes.append("%d photo%s on the live listing will be "
                           "removed." % (removed, "s" if removed != 1 else ""))
        if reordered:
            changes.append("The photo order changed. Photo 1 stays the "
                           "main photo.")
    if not changes:
        changes.append("No photo changes. The live listing already shows "
                       "these photos.")
    return {
        "item": item, "sku": sku, "live_urls": live_urls,
        "uploads": uploads, "new_urls": new_urls,
        "current_hashes": current_hashes,
        "removed": removed, "reordered": reordered,
        "trusted": trusted, "changes": changes,
        "unchanged": (not uploads and removed == 0 and not reordered
                      and new_urls == live_urls),
    }


def _revise_eligible(d):
    """v57: only a draft this app published can be updated on eBay.
    Returns (error, status), or None when the draft is eligible."""
    if d is None:
        return "Draft not found.", 404
    if not d.get("ebay_listing_id") or not d.get("ebay_offer_id"):
        return ("This draft was not published by the app, so there is no "
                "live listing to update."), 409
    if not d.get("photos"):
        return "This listing has no photos to update.", 400
    return None


def _revise_token_or_response():
    """v57: fresh user token for the revise calls, following the
    publish pattern — a scope shortfall carries its flag, a dead
    sign-in is a plain 502. Returns (token, response); exactly one is
    set."""
    try:
        return _ebay_access_token(), None
    except _NeedsScopeReconnect as exc:
        return None, (jsonify({"needs_scope_reconnect": True,
                               "error": str(exc)}), 200)
    except RuntimeError as exc:
        return None, (jsonify({"error": str(exc)}), 502)


@app.route("/api/drafts/<draft_id>/revise-photos", methods=["GET"])
def api_revise_photos_preview(draft_id):
    """v57: preview a photos-only update for a listed draft. GET only —
    nothing is sent to eBay beyond reading the live item. The plan says
    exactly what the confirm screen will show."""
    d = _load_draft(draft_id)
    err = _revise_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        plan = _revise_photo_plan(d, token)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise-photos preview", exc)
        return jsonify({"error": str(exc)}), 502
    return jsonify({
        "listing_id": d["ebay_listing_id"],
        "listing_url": d.get("ebay_listing_url", ""),
        "title": d.get("title", ""),
        "photo_count": len(d.get("photos") or []),
        "live_count": len(plan["live_urls"]),
        "uploads": plan["uploads"],
        "removed": plan["removed"],
        "reordered": plan["reordered"],
        "unchanged": plan["unchanged"],
        "changes": plan["changes"],
    })


def _apply_photo_revise(d, token):
    """v64: run the photos part of a live-listing update. Recomputes
    the plan fresh, uploads only the changed/new photos, PUTs the
    item back exactly as eBay returned it with only the photo list
    swapped, then reads the item back to prove the new photos took.
    Returns a dict: ok, unchanged, message or error, uploaded,
    removed. A failure returns ok False and leaves the draft record
    untouched, so a retry can recompute the plan instead of trusting
    a failed update. _NeedsScopeReconnect propagates to the caller,
    which answers with the flag. Used by the photos-only endpoint and
    by the combined /revise endpoint; photos runs first there,
    before the quantity part, because each part re-reads live state
    before writing — the photos PUT carries the whole item body, so
    it must run before the quantity change exists, and the quantity
    part then re-reads after the photos PUT and cannot lose them."""
    try:
        plan = _revise_photo_plan(d, token)
    except _NeedsScopeReconnect:
        raise
    except RuntimeError as exc:
        _log_ebay_failure("revise-photos plan", exc)
        return {"ok": False, "error": str(exc)}
    if plan["unchanged"]:
        return {"ok": True, "unchanged": True,
                "message": "The live listing already shows these "
                           "photos."}
    new_urls = list(plan["new_urls"])
    try:
        for i in plan["uploads"]:
            full = _safe_photo_path(d["photos"][i])
            new_urls[i] = _ebay_upload_picture(full, token)
    except RuntimeError as exc:
        _log_ebay_failure("revise-photos upload", exc)
        return {"ok": False, "error": str(exc)}
    # PUT the item back exactly as eBay returned it, with only the
    # photo list swapped — title, price, policies, quantity and
    # everything else ride along untouched. No new offer, no re-publish.
    put_body = json.loads(json.dumps(plan["item"]))
    product = put_body.get("product") or {}
    product["imageUrls"] = new_urls
    put_body["product"] = product
    try:
        _ebay_call("PUT",
                   f"/sell/inventory/v1/inventory_item/{plan['sku']}",
                   token, put_body)
    except RuntimeError as exc:
        _log_ebay_failure("revise-photos put", exc)
        return {"ok": False, "error": str(exc)}
    try:
        after = _ebay_call(
            "GET", f"/sell/inventory/v1/inventory_item/{plan['sku']}", token)
        after_urls = [str(u) for u in
                      ((after.get("product") or {}).get("imageUrls") or [])]
    except RuntimeError as exc:
        _log_ebay_failure("revise-photos verify", exc)
        return {"ok": False,
                "error": "The update was sent but eBay could not "
                         "confirm it. Check Seller Hub before "
                         "trying again: " + str(exc)}
    if after_urls != new_urls:
        app.logger.warning(
            "revise-photos verify mismatch draft=%s sku=%s expected=%s "
            "got=%s", d["id"], plan["sku"], new_urls, after_urls)
        return {"ok": False,
                "error": "eBay did not show the new photos. Check "
                         "the listing in Seller Hub before trying "
                         "again."}
    d["ebay_image_urls"] = list(new_urls)
    d["ebay_photo_hashes"] = list(plan["current_hashes"])
    _save_draft(d)
    return {"ok": True, "unchanged": False,
            "message": "The live listing now shows the new photos.",
            "uploaded": len(plan["uploads"]),
            "removed": plan["removed"]}


@app.route("/api/drafts/<draft_id>/revise-photos", methods=["POST"])
def api_revise_photos_execute(draft_id):
    """v57: run the photos-only update after the confirm screen. The
    plan is recomputed fresh here — the client sends only its agreement,
    never the plan — so a stale preview cannot send a stale update.
    v64: the work lives in _apply_photo_revise now; this endpoint
    keeps the same response shape as before."""
    d = _load_draft(draft_id)
    err = _revise_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    body = request.get_json(silent=True) or {}
    if not body.get("confirmed"):
        return jsonify({"error": "Confirm the photo update first."}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        result = _apply_photo_revise(d, token)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    if not result["ok"]:
        return jsonify({"error": result["error"]}), 502
    if result["unchanged"]:
        return jsonify({"ok": True, "unchanged": True,
                        "message": result["message"],
                        "listing_id": d["ebay_listing_id"],
                        "listing_url": d.get("ebay_listing_url", "")})
    return jsonify({"ok": True,
                    "listing_id": d["ebay_listing_id"],
                    "listing_url": d.get("ebay_listing_url", ""),
                    "uploaded": result["uploaded"],
                    "removed": result["removed"],
                    "message": result["message"]})


def _revise_quantity_eligible(d):
    """v63: only a draft this app published can have its live quantity
    changed. Returns (error, status), or None when the draft is
    eligible. No photos requirement (unlike _revise_eligible for
    photos) — a quantity change needs only the live offer."""
    if d is None:
        return "Draft not found.", 404
    if not d.get("ebay_listing_id") or not d.get("ebay_offer_id"):
        return ("This draft was not published by the app, so there is no "
                "live listing to update."), 409
    return None


def _revise_live_offer(d, token):
    """v70: read the live offer for a listed draft.

    The stored offer id is tried first, then the sku lookup when it
    is missing or gone (the v63 quantity pattern, now shared by the
    quantity and price parts). Returns (sku, offer_id, offer).
    Raises RuntimeError with a plain message when eBay no longer
    has the offer.
    """
    sku = (d.get("ebay_sku") or ("la" + d["id"])).strip()
    offer_id = (d.get("ebay_offer_id") or "").strip()
    offer = None
    if offer_id:
        try:
            offer = _ebay_call("GET",
                               f"/sell/inventory/v1/offer/{offer_id}", token)
        except _EbayApiError as exc:
            if getattr(exc, "status", None) == 404:
                offer = None
            else:
                raise
    if not isinstance(offer, dict) or not offer:
        try:
            found = _ebay_call("GET",
                               f"/sell/inventory/v1/offer?sku={sku}", token)
        except _EbayApiError as exc:
            if getattr(exc, "status", None) == 404:
                found = {}
            else:
                raise
        offers = found.get("offers") if isinstance(found, dict) else None
        if offers:
            if offer_id:
                for o in offers:
                    if isinstance(o, dict) and \
                            str(o.get("offerId") or "").strip() == offer_id:
                        offer = o
                        break
            if offer is None and isinstance(offers[0], dict):
                offer = offers[0]
    if not isinstance(offer, dict) or not offer:
        raise RuntimeError(
            "eBay no longer has this listing's offer. It may have been "
            "ended or removed on eBay's side. Check Seller Hub.")
    offer_id = str(offer.get("offerId") or offer_id or "").strip()
    if not offer_id:
        raise RuntimeError(
            "eBay did not return an offer number for this listing. "
            "Check Seller Hub.")
    return sku, offer_id, offer


def _revise_live_item(d, token, sku=None):
    """v70: read the live inventory item for a listed draft.

    Shared by the quantity and title parts. Raises RuntimeError
    with a plain message when eBay no longer has the item.
    """
    sku = (sku or d.get("ebay_sku") or ("la" + d["id"])).strip()
    try:
        item = _ebay_call("GET",
                          f"/sell/inventory/v1/inventory_item/{sku}", token)
    except _EbayApiError as exc:
        if getattr(exc, "status", None) == 404:
            raise RuntimeError(
                "eBay no longer has this item. It may have been ended, "
                "sold, or removed on eBay's side. Check Seller Hub.")
        raise
    if not isinstance(item, dict):
        raise RuntimeError(
            "eBay returned something unexpected for this item. Try again.")
    return item


def _revise_price_request(raw):
    """v70: a requested live price as (canonical string, error)."""
    value = _canonical_money_value(raw)
    if value is None:
        return None, "Enter a price above $0 for the live listing."
    return value, None


def _revise_title_request(raw):
    """v70: a requested live title as (title, error), capped at 80."""
    title = str(raw or "").strip()
    if not title:
        return None, "Enter a title for the live listing."
    if len(title) > 80:
        return None, ("The title is over 80 characters. Shorten it to "
                      "80 or fewer.")
    return title, None


def _revise_quantity_plan(d, token, requested):
    """v63: the quantity-change plan. Reads the live offer for this
    draft's SKU — the stored offer id first, the sku lookup when it
    is missing or gone — and compares its availableQuantity with the
    requested quantity. The listing shows the smaller of the inventory
    item quantity and the offer quantity (eBay's two-level quantity
    rule), so the update changes BOTH levels and the plan carries
    both live objects. Returns a dict with the live quantity, the
    requested quantity, the offer id, the live offer and item, an
    unchanged flag, and the plain-words changes list."""
    sku, offer_id, offer = _revise_live_offer(d, token)
    live = offer.get("availableQuantity")
    if not isinstance(live, int):
        try:
            live = int(live)
        except (TypeError, ValueError):
            raise RuntimeError(
                "eBay did not say how many this listing has. Try again.")
    item = _revise_live_item(d, token, sku)
    unchanged = (live == requested)
    if unchanged:
        changes = ["The live listing already has a quantity of %d." % live]
    else:
        changes = ["Quantity changes from %d to %d." % (live, requested)]
    return {"sku": sku, "offer_id": offer_id, "offer": offer,
            "item": item, "live_quantity": live, "requested": requested,
            "unchanged": unchanged, "changes": changes}


def _revise_price_plan(d, token, requested):
    """v70: the price-change plan. Reads the live offer and compares
    its pricingSummary price with the requested price, both in the
    canonical money form, so the confirm card names the live price
    as the from value and a stored number that drifted can never
    silently change the listing. GET only."""
    sku, offer_id, offer = _revise_live_offer(d, token)
    pricing = offer.get("pricingSummary")
    price = pricing.get("price") if isinstance(pricing, dict) else None
    live = _canonical_money_value(
        price.get("value") if isinstance(price, dict) else None)
    if live is None:
        raise RuntimeError(
            "eBay did not say what price this listing has. Try again.")
    unchanged = (live == requested)
    if unchanged:
        changes = ["The live listing already has a price of $%s." % live]
    else:
        changes = ["Price changes from $%s to $%s." % (live, requested)]
    return {"sku": sku, "offer_id": offer_id, "offer": offer,
            "live_price": live, "requested": requested,
            "unchanged": unchanged, "changes": changes}


def _revise_title_plan(d, token, requested):
    """v70: the title-change plan. Reads the live inventory item and
    compares product.title with the requested title, so the confirm
    card names both titles before anything is sent. GET only."""
    sku = (d.get("ebay_sku") or ("la" + d["id"])).strip()
    item = _revise_live_item(d, token, sku)
    product = item.get("product")
    live = str(product.get("title") or "").strip() \
        if isinstance(product, dict) else ""
    unchanged = (live == requested)
    if unchanged:
        changes = ["The live listing already has this title."]
    else:
        changes = ['Title changes from "%s" to "%s".' % (live, requested)]
    return {"sku": sku, "item": item, "live_title": live,
            "requested": requested, "unchanged": unchanged,
            "changes": changes}


def _offer_put_body(offer, quantity=None, price=None):
    """v63/v70: the body for PUT /sell/inventory/v1/offer/{offerId}.
    updateOffer replaces the whole offer, so every field the offer
    was made with is required, and for a published offer
    listingDescription is required too. Build it from the live offer
    eBay just returned, swapping only the quantity and/or the price
    the caller asked to change, so nothing else can drift. A
    required field missing from eBay's own read fails plainly here,
    before anything is sent, instead of eBay refusing a half-built
    offer. Read-only fields (status, listingId) are never sent."""
    body = {}
    for k in ("offerId", "sku", "marketplaceId", "format", "categoryId",
              "availableQuantity", "listingDescription",
              "listingPolicies", "pricingSummary",
              "listingDuration", "merchantLocationKey", "charity", "tax"):
        if k in offer and offer[k] is not None:
            body[k] = offer[k]
    body = json.loads(json.dumps(body))
    if quantity is not None:
        body["availableQuantity"] = quantity
    if price is not None:
        pricing = body.get("pricingSummary")
        if not isinstance(pricing, dict):
            pricing = {}
        pricing["price"] = {"currency": "USD", "value": price}
        body["pricingSummary"] = pricing
    missing = [k for k in ("sku", "marketplaceId", "format", "categoryId",
                           "listingDescription", "listingPolicies",
                           "pricingSummary") if k not in body]
    if missing:
        raise RuntimeError(
            "eBay did not return the full listing, so it cannot be "
            "updated safely. Check Seller Hub.")
    return body


@app.route("/api/drafts/<draft_id>/revise-quantity", methods=["GET"])
def api_revise_quantity_preview(draft_id):
    """v63: preview a quantity change for a listed draft. GET only —
    nothing is sent to eBay beyond reading the live offer and item.
    The plan says exactly what the confirm screen will show."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    requested, qerr = _parse_quantity(request.args.get("quantity", ""))
    if qerr:
        return jsonify({"error": qerr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        plan = _revise_quantity_plan(d, token, requested)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise-quantity preview", exc)
        return jsonify({"error": str(exc)}), 502
    return jsonify({
        "listing_id": d["ebay_listing_id"],
        "listing_url": d.get("ebay_listing_url", ""),
        "title": d.get("title", ""),
        "live_quantity": plan["live_quantity"],
        "requested_quantity": plan["requested"],
        "unchanged": plan["unchanged"],
        "changes": plan["changes"],
    })


def _apply_quantity_revise(d, token, requested):
    """v64: run the quantity part of a live-listing update. Recomputes
    the plan fresh, updates the inventory item quantity first, then
    the offer's availableQuantity (the listing shows the smaller of
    the two, so both must agree), then reads both back to prove the
    new quantity took. Title, price, photos, policies, and everything
    else ride along untouched. No new offer, no re-publish. Returns a
    dict: ok, unchanged, message or error, live_quantity. A failure
    returns ok False and leaves the draft record untouched, so a
    retry can recompute the plan. _NeedsScopeReconnect propagates to
    the caller, which answers with the flag. Used by the
    quantity-only endpoint and by the combined /revise endpoint,
    where it runs after the photos part (see _apply_photo_revise for
    why that order is safe)."""
    try:
        plan = _revise_quantity_plan(d, token, requested)
    except _NeedsScopeReconnect:
        raise
    except RuntimeError as exc:
        _log_ebay_failure("revise-quantity plan", exc)
        return {"ok": False, "error": str(exc)}
    if plan["unchanged"]:
        return {"ok": True, "unchanged": True,
                "message": "The live listing already has a "
                           "quantity of %d." % plan["live_quantity"],
                "live_quantity": plan["live_quantity"]}
    new = plan["requested"]
    # The offer body is built (and validated) BEFORE anything is
    # sent, so a half-built offer fails here with nothing changed —
    # the item PUT below must never run on its own.
    try:
        put_offer = _offer_put_body(plan["offer"], new)
    except RuntimeError as exc:
        _log_ebay_failure("revise-quantity offer body", exc)
        return {"ok": False, "error": str(exc)}
    # 1. inventory item first, exactly as eBay returned it, with only
    # the quantity swapped — the listing shows the smaller of the item
    # and offer quantities, so the item is moved before the offer.
    put_item = json.loads(json.dumps(plan["item"]))
    avail = put_item.get("availability")
    if not isinstance(avail, dict):
        avail = {}
    ship_to = avail.get("shipToLocationAvailability")
    if not isinstance(ship_to, dict):
        ship_to = {}
    ship_to["quantity"] = new
    avail["shipToLocationAvailability"] = ship_to
    put_item["availability"] = avail
    try:
        _ebay_call("PUT",
                   f"/sell/inventory/v1/inventory_item/{plan['sku']}",
                   token, put_item)
    except RuntimeError as exc:
        _log_ebay_failure("revise-quantity item put", exc)
        return {"ok": False, "error": str(exc)}
    # 2. the offer, as a full replacement (see _offer_put_body).
    try:
        _ebay_call("PUT",
                   f"/sell/inventory/v1/offer/{plan['offer_id']}",
                   token, put_offer)
    except RuntimeError as exc:
        _log_ebay_failure("revise-quantity offer put", exc)
        return {"ok": False, "error": str(exc)}
    # 3. read both back and prove the new quantity took.
    try:
        after_offer = _ebay_call(
            "GET", f"/sell/inventory/v1/offer/{plan['offer_id']}", token)
        after_item = _ebay_call(
            "GET", f"/sell/inventory/v1/inventory_item/{plan['sku']}", token)
    except RuntimeError as exc:
        _log_ebay_failure("revise-quantity verify", exc)
        return {"ok": False,
                "error": "The update was sent but eBay could not "
                         "confirm it. Check Seller Hub before "
                         "trying again: " + str(exc)}
    after_qty = None
    if isinstance(after_offer, dict):
        try:
            after_qty = int(after_offer.get("availableQuantity"))
        except (TypeError, ValueError):
            after_qty = None
    after_item_qty = None
    if isinstance(after_item, dict):
        try:
            after_item_qty = int(
                ((after_item.get("availability") or {})
                 .get("shipToLocationAvailability") or {}).get("quantity"))
        except (TypeError, ValueError):
            after_item_qty = None
    if after_qty != new or after_item_qty != new:
        app.logger.warning(
            "revise-quantity verify mismatch draft=%s sku=%s expected=%s "
            "offer=%s item=%s", d["id"], plan["sku"], new, after_qty,
            after_item_qty)
        return {"ok": False,
                "error": "eBay did not show the new quantity. "
                         "Check the listing in Seller Hub before "
                         "trying again."}
    d["quantity"] = str(new)
    d["ebay_offer_quantity"] = new
    _save_draft(d)
    return {"ok": True, "unchanged": False,
            "message": "The live listing now has a quantity "
                       "of %d." % new,
            "live_quantity": new}


@app.route("/api/drafts/<draft_id>/revise-quantity", methods=["POST"])
def api_revise_quantity_execute(draft_id):
    """v63: run the quantity change after the confirm screen. The plan
    is recomputed fresh here — the client sends only its agreement and
    the wanted quantity, never the plan — so a stale preview cannot
    send a stale update. v64: the work lives in _apply_quantity_revise
    now; this endpoint keeps the same response shape as before."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    body = request.get_json(silent=True) or {}
    if not body.get("confirmed"):
        return jsonify({"error": "Confirm the quantity update first."}), 400
    requested, qerr = _parse_quantity(body.get("quantity", ""))
    if qerr:
        return jsonify({"error": qerr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        result = _apply_quantity_revise(d, token, requested)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    if not result["ok"]:
        return jsonify({"error": result["error"]}), 502
    if result["unchanged"]:
        return jsonify({"ok": True, "unchanged": True,
                        "message": result["message"],
                        "listing_id": d["ebay_listing_id"],
                        "listing_url": d.get("ebay_listing_url", "")})
    return jsonify({"ok": True,
                    "listing_id": d["ebay_listing_id"],
                    "listing_url": d.get("ebay_listing_url", ""),
                    "live_quantity": result["live_quantity"],
                    "message": result["message"]})


def _apply_price_revise(d, token, requested):
    """v70: run the price part of a live-listing update. Recomputes
    the plan fresh, PUTs the offer back exactly as eBay returned it
    with only pricingSummary.price swapped (updateOffer replaces
    the whole offer, so the body is built from the live offer and
    validated before anything is sent), then reads the offer back
    to prove the new price took. Returns ok, unchanged, message or
    error, live_price. A failure leaves the draft record untouched.
    Used by the price-only endpoint and by the combined /revise
    endpoint, where it runs last so it re-reads the offer after any
    quantity change and cannot lose it."""
    try:
        plan = _revise_price_plan(d, token, requested)
    except _NeedsScopeReconnect:
        raise
    except RuntimeError as exc:
        _log_ebay_failure("revise-price plan", exc)
        return {"ok": False, "error": str(exc)}
    if plan["unchanged"]:
        return {"ok": True, "unchanged": True,
                "message": "The live listing already has a price "
                           "of $%s." % plan["live_price"],
                "live_price": plan["live_price"]}
    try:
        put_offer = _offer_put_body(plan["offer"], price=requested)
    except RuntimeError as exc:
        _log_ebay_failure("revise-price offer body", exc)
        return {"ok": False, "error": str(exc)}
    try:
        _ebay_call("PUT",
                   f"/sell/inventory/v1/offer/{plan['offer_id']}",
                   token, put_offer)
    except RuntimeError as exc:
        _log_ebay_failure("revise-price offer put", exc)
        return {"ok": False, "error": str(exc)}
    try:
        after = _ebay_call(
            "GET", f"/sell/inventory/v1/offer/{plan['offer_id']}", token)
    except RuntimeError as exc:
        _log_ebay_failure("revise-price verify", exc)
        return {"ok": False,
                "error": "The update was sent but eBay could not "
                         "confirm it. Check Seller Hub before "
                         "trying again: " + str(exc)}
    pricing = after.get("pricingSummary") if isinstance(after, dict) else None
    price = pricing.get("price") if isinstance(pricing, dict) else None
    after_price = _canonical_money_value(
        price.get("value") if isinstance(price, dict) else None)
    if after_price != requested:
        app.logger.warning(
            "revise-price verify mismatch draft=%s sku=%s expected=%s "
            "got=%s", d["id"], plan["sku"], requested, after_price)
        return {"ok": False,
                "error": "eBay did not show the new price. "
                         "Check the listing in Seller Hub before "
                         "trying again."}
    d["price"] = requested
    d["ebay_offer_price"] = requested
    _save_draft(d)
    return {"ok": True, "unchanged": False,
            "message": "The live listing now has a price of $%s."
                       % requested,
            "live_price": requested}


@app.route("/api/drafts/<draft_id>/revise-price", methods=["GET"])
def api_revise_price_preview(draft_id):
    """v70: preview a price change for a listed draft. GET only."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    requested, perr = _revise_price_request(request.args.get("price", ""))
    if perr:
        return jsonify({"error": perr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        plan = _revise_price_plan(d, token, requested)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise-price preview", exc)
        return jsonify({"error": str(exc)}), 502
    return jsonify({
        "listing_id": d["ebay_listing_id"],
        "listing_url": d.get("ebay_listing_url", ""),
        "title": d.get("title", ""),
        "live_price": plan["live_price"],
        "requested_price": plan["requested"],
        "unchanged": plan["unchanged"],
        "changes": plan["changes"],
    })


@app.route("/api/drafts/<draft_id>/revise-price", methods=["POST"])
def api_revise_price_execute(draft_id):
    """v70: run the price change after the confirm screen. The plan
    is recomputed fresh here, as the other single-part endpoints do."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    body = request.get_json(silent=True) or {}
    if not body.get("confirmed"):
        return jsonify({"error": "Confirm the price update first."}), 400
    requested, perr = _revise_price_request(body.get("price", ""))
    if perr:
        return jsonify({"error": perr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        result = _apply_price_revise(d, token, requested)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    if not result["ok"]:
        return jsonify({"error": result["error"]}), 502
    return jsonify({"ok": True,
                    "unchanged": result["unchanged"],
                    "listing_id": d["ebay_listing_id"],
                    "listing_url": d.get("ebay_listing_url", ""),
                    "live_price": result["live_price"],
                    "message": result["message"]})


def _apply_title_revise(d, token, requested):
    """v70: run the title part of a live-listing update. Recomputes
    the plan fresh, PUTs the inventory item back exactly as eBay
    returned it with only product.title swapped (aspects, images,
    condition, conditionDescription, and package ride along
    untouched), then reads the item back to prove the new title
    took. Returns ok, unchanged, message or error, live_title. A
    failure leaves the draft record untouched. Used by the
    title-only endpoint and by the combined /revise endpoint,
    where it runs after the photos part so it re-reads the item
    and cannot lose the new photos."""
    try:
        plan = _revise_title_plan(d, token, requested)
    except _NeedsScopeReconnect:
        raise
    except RuntimeError as exc:
        _log_ebay_failure("revise-title plan", exc)
        return {"ok": False, "error": str(exc)}
    if plan["unchanged"]:
        return {"ok": True, "unchanged": True,
                "message": "The live listing already has this title.",
                "live_title": plan["live_title"]}
    put_item = json.loads(json.dumps(plan["item"]))
    product = put_item.get("product")
    if not isinstance(product, dict):
        product = {}
    product["title"] = requested
    put_item["product"] = product
    try:
        _ebay_call("PUT",
                   f"/sell/inventory/v1/inventory_item/{plan['sku']}",
                   token, put_item)
    except RuntimeError as exc:
        _log_ebay_failure("revise-title item put", exc)
        return {"ok": False, "error": str(exc)}
    try:
        after = _ebay_call(
            "GET", f"/sell/inventory/v1/inventory_item/{plan['sku']}",
            token)
    except RuntimeError as exc:
        _log_ebay_failure("revise-title verify", exc)
        return {"ok": False,
                "error": "The update was sent but eBay could not "
                         "confirm it. Check Seller Hub before "
                         "trying again: " + str(exc)}
    after_product = after.get("product") if isinstance(after, dict) else None
    after_title = str(after_product.get("title") or "").strip() \
        if isinstance(after_product, dict) else ""
    if after_title != requested:
        app.logger.warning(
            "revise-title verify mismatch draft=%s sku=%s expected=%s "
            "got=%s", d["id"], plan["sku"], requested, after_title)
        return {"ok": False,
                "error": "eBay did not show the new title. "
                         "Check the listing in Seller Hub before "
                         "trying again."}
    d["title"] = requested
    _save_draft(d)
    return {"ok": True, "unchanged": False,
            "message": "The live listing now has the new title.",
            "live_title": requested}


@app.route("/api/drafts/<draft_id>/revise-title", methods=["GET"])
def api_revise_title_preview(draft_id):
    """v70: preview a title change for a listed draft. GET only."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    requested, terr = _revise_title_request(request.args.get("title", ""))
    if terr:
        return jsonify({"error": terr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        plan = _revise_title_plan(d, token, requested)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise-title preview", exc)
        return jsonify({"error": str(exc)}), 502
    return jsonify({
        "listing_id": d["ebay_listing_id"],
        "listing_url": d.get("ebay_listing_url", ""),
        "title": d.get("title", ""),
        "live_title": plan["live_title"],
        "requested_title": plan["requested"],
        "unchanged": plan["unchanged"],
        "changes": plan["changes"],
    })


@app.route("/api/drafts/<draft_id>/revise-title", methods=["POST"])
def api_revise_title_execute(draft_id):
    """v70: run the title change after the confirm screen. The plan
    is recomputed fresh here, as the other single-part endpoints do."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    body = request.get_json(silent=True) or {}
    if not body.get("confirmed"):
        return jsonify({"error": "Confirm the title update first."}), 400
    requested, terr = _revise_title_request(body.get("title", ""))
    if terr:
        return jsonify({"error": terr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        result = _apply_title_revise(d, token, requested)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    if not result["ok"]:
        return jsonify({"error": result["error"]}), 502
    return jsonify({"ok": True,
                    "unchanged": result["unchanged"],
                    "listing_id": d["ebay_listing_id"],
                    "listing_url": d.get("ebay_listing_url", ""),
                    "live_title": result["live_title"],
                    "message": result["message"]})


@app.route("/api/drafts/<draft_id>/revise", methods=["GET"])
def api_revise_preview(draft_id):
    """v64/v70: preview the combined live-listing update: photos,
    quantity, price, and title in one plan, one confirm card. GET
    only: nothing is sent to eBay beyond reading the live item and
    offer. Each part is planned on its own, so a part that cannot
    be planned (a photo file missing from this phone, for example)
    is reported as that part's error and the other parts still
    plan. When every part fails, the first error answers with a
    502, as the single-part previews do. Price and title default
    to the draft's saved fields when the client does not send
    them, so an older client still previews the same update."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    requested, qerr = _parse_quantity(request.args.get("quantity", ""))
    if qerr:
        return jsonify({"error": qerr}), 400
    price_raw = request.args.get("price")
    if price_raw is None:
        price_raw = d.get("price", "")
    requested_price, perr = _revise_price_request(price_raw)
    if perr:
        return jsonify({"error": perr}), 400
    title_raw = request.args.get("title")
    if title_raw is None:
        title_raw = d.get("title", "")
    requested_title, terr = _revise_title_request(title_raw)
    if terr:
        return jsonify({"error": terr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    photos = {"changes": [], "unchanged": True, "error": None}
    quantity = {"changes": [], "unchanged": True, "error": None,
                "live_quantity": None, "requested_quantity": requested}
    price = {"changes": [], "unchanged": True, "error": None,
             "live_price": None, "requested_price": requested_price}
    title = {"changes": [], "unchanged": True, "error": None,
             "live_title": None, "requested_title": requested_title}
    try:
        plan = _revise_photo_plan(d, token)
        photos["changes"] = plan["changes"]
        photos["unchanged"] = plan["unchanged"]
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise preview photos", exc)
        photos["error"] = str(exc)
    try:
        qplan = _revise_quantity_plan(d, token, requested)
        quantity["changes"] = qplan["changes"]
        quantity["unchanged"] = qplan["unchanged"]
        quantity["live_quantity"] = qplan["live_quantity"]
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise preview quantity", exc)
        quantity["error"] = str(exc)
    try:
        pplan = _revise_price_plan(d, token, requested_price)
        price["changes"] = pplan["changes"]
        price["unchanged"] = pplan["unchanged"]
        price["live_price"] = pplan["live_price"]
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise preview price", exc)
        price["error"] = str(exc)
    try:
        tplan = _revise_title_plan(d, token, requested_title)
        title["changes"] = tplan["changes"]
        title["unchanged"] = tplan["unchanged"]
        title["live_title"] = tplan["live_title"]
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    except RuntimeError as exc:
        _log_ebay_failure("revise preview title", exc)
        title["error"] = str(exc)
    parts = (("Photos", photos), ("Quantity", quantity),
             ("Price", price), ("Title", title))
    if all(part["error"] for _name, part in parts):
        return jsonify({"error": photos["error"]}), 502
    changes = (list(photos["changes"]) + list(quantity["changes"])
               + list(price["changes"]) + list(title["changes"]))
    changing = [name.lower() for name, part in parts
                if not part["unchanged"] and not part["error"]]
    for name, part in parts:
        if part["error"]:
            note = "%s could not be checked: %s" % (name, part["error"])
            others = [n for n in changing if n != name.lower()]
            if others:
                if len(others) == 1:
                    note += " Only the %s will change." % others[0]
                else:
                    note += (" Only the %s will change."
                             % ", ".join(others[:-1])
                             + " and " + others[-1])
            changes.append(note)
    unchanged = all(part["unchanged"] and not part["error"]
                    for _name, part in parts)
    return jsonify({
        "listing_id": d["ebay_listing_id"],
        "listing_url": d.get("ebay_listing_url", ""),
        "title": d.get("title", ""),
        "photos": photos,
        "quantity": quantity,
        "price": price,
        "title_part": title,
        "unchanged": unchanged,
        "changes": changes,
    })


@app.route("/api/drafts/<draft_id>/revise", methods=["POST"])
def api_revise_execute(draft_id):
    """v64/v70: run the combined live-listing update after the one
    confirm card. The plan is recomputed fresh here: the client
    sends only its agreement and the wanted quantity, price, and
    title, never the plan, so a stale preview cannot send a stale
    update. Order is photos, title, quantity, price. Each part
    re-reads live state before writing, so a part that carries a
    whole item or offer body can never overwrite an earlier part:
    the title part re-reads after the photos PUT, the quantity
    part re-reads after the title PUT, and the price part re-reads
    the offer after the quantity PUT. A part that fails does not
    stop the other parts; the answer names each part's result,
    and the draft record updates only for a part that actually
    succeeded. No new offer, no re-publish. A scope shortfall is
    the one exception to running every part: it means the sign-in
    itself is short a permission, so the flag answers at once, as
    the single-part endpoints do."""
    d = _load_draft(draft_id)
    err = _revise_quantity_eligible(d)
    if err:
        return jsonify({"error": err[0]}), err[1]
    body = request.get_json(silent=True) or {}
    if not body.get("confirmed"):
        return jsonify({"error": "Confirm the update first."}), 400
    requested, qerr = _parse_quantity(body.get("quantity", ""))
    if qerr:
        return jsonify({"error": qerr}), 400
    price_raw = body.get("price")
    if price_raw is None:
        price_raw = d.get("price", "")
    requested_price, perr = _revise_price_request(price_raw)
    if perr:
        return jsonify({"error": perr}), 400
    title_raw = body.get("title")
    if title_raw is None:
        title_raw = d.get("title", "")
    requested_title, terr = _revise_title_request(title_raw)
    if terr:
        return jsonify({"error": terr}), 400
    token, resp = _revise_token_or_response()
    if resp is not None:
        return resp
    try:
        photos = _apply_photo_revise(d, token)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    try:
        title = _apply_title_revise(d, token, requested_title)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    try:
        quantity = _apply_quantity_revise(d, token, requested)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    try:
        price = _apply_price_revise(d, token, requested_price)
    except _NeedsScopeReconnect as exc:
        return jsonify({"needs_scope_reconnect": True,
                        "error": str(exc)}), 200
    # The combined message says plainly what went through and what
    # did not, part by part, in full sentences.
    done = []
    failed = []
    if photos["ok"]:
        if not photos["unchanged"]:
            done.append("The live listing now shows the new photos.")
    else:
        failed.append("the photos did not change: " + photos["error"])
    if quantity["ok"]:
        if not quantity["unchanged"]:
            done.append("The live listing now has a quantity of %d."
                        % quantity["live_quantity"])
    else:
        failed.append("the quantity did not change: " + quantity["error"])
    if price["ok"]:
        if not price["unchanged"]:
            done.append("The live listing now has a price of $%s."
                        % price["live_price"])
    else:
        failed.append("the price did not change: " + price["error"])
    if title["ok"]:
        if not title["unchanged"]:
            done.append("The live listing now has the new title.")
    else:
        failed.append("the title did not change: " + title["error"])
    if done and not failed:
        message = " ".join(done)
    elif done and failed:
        message = (" ".join(done) + " But " + "; ".join(failed) + ".")
    elif failed:
        message = "Nothing changed: " + "; ".join(failed) + "."
    else:
        message = ("Nothing to change. The live listing already shows "
                   "these photos, has a quantity of %d, has a price "
                   "of $%s, and already has this title."
                   % (quantity["live_quantity"], price["live_price"]))
    result = {"photos": photos, "quantity": quantity, "price": price,
              "title_part": title,
              "listing_id": d["ebay_listing_id"],
              "listing_url": d.get("ebay_listing_url", ""),
              "message": message}
    if failed and not done:
        # Every part failed: a 502, as the single-part endpoints
        # answer, with the per-part detail attached.
        result["ok"] = False
        return jsonify(dict(result, error=message)), 502
    result["ok"] = True
    return jsonify(result)


@app.route("/photos/<path:rel>")
def serve_photo(rel):
    resp = send_from_directory(PHOTOS_DIR, rel)
    # v54: a replaced photo must show its new bytes, never a cached
    # copy. The old 12h cache meant an edited thumbnail kept showing
    # the pre-edit picture on the draft page and after a
    # restart/restore, even though the edited bytes had landed.
    # no-cache forces a revalidation on every load, so the current
    # file is always what shows (an unchanged photo still answers
    # 304, so this costs nothing on a normal view).
    resp.cache_control.no_cache = True
    resp.cache_control.max_age = 0
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
