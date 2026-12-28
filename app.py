import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from typing import Any, Dict, Optional

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request

load_dotenv(override=True)

# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("ig-moderator")

# ---------------------------------------------------------------------------
# Environment Configuration
# ---------------------------------------------------------------------------
IG_VERIFY_TOKEN = os.environ.get("IG_VERIFY_TOKEN", "").strip()
META_APP_SECRET = os.environ.get("META_APP_SECRET", "").strip()
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
IG_GRAPH_VERSION = os.environ.get("IG_GRAPH_VERSION", "v25.0").strip() or "v25.0"
DB_PATH = os.environ.get("DB_PATH", "moderation.db").strip() or "moderation.db"
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in ("1", "true", "yes", "on")

if not IG_VERIFY_TOKEN:
    logger.warning(
        "IG_VERIFY_TOKEN is not set (local dev warning). "
        "GET /webhook verification will fail closed until configured."
    )

# ---------------------------------------------------------------------------
# Stage 1: Fast Regex Pre-Filter (< 1 ms)
# ---------------------------------------------------------------------------
SPAM_REGEX = re.compile(
    r"(?:"
    r"\bfree\s+followers\b"
    r"|\bdm\s+(?:me\s+)?(?:for|to)\s+promo\b"
    r"|\bcheck\s+(?:my\s+)?bio\b"
    r"|\bcrypto\s+giveaway\b"
    r"|t\.me/"
    r"|wa\.me/"
    r")",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Thread-Safety & Database
# ---------------------------------------------------------------------------
_db_lock = threading.Lock()
_in_flight_lock = threading.Lock()
_in_flight_ids = set()


def _get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Initialize SQLite database and comments table."""
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with _db_lock:
        with _get_db_connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comments (
                    comment_id TEXT PRIMARY KEY,
                    text TEXT,
                    language TEXT,
                    label TEXT,
                    confidence REAL,
                    action TEXT,
                    reason TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()


def is_comment_processed(comment_id: str) -> bool:
    """Check if comment_id already exists in SQLite."""
    with _db_lock:
        with _get_db_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM comments WHERE comment_id = ? LIMIT 1",
                (comment_id,),
            ).fetchone()
            return row is not None


def record_comment(
    comment_id: str,
    text: str,
    language: str,
    label: str,
    confidence: float,
    action: str,
    reason: str,
) -> None:
    """Persist moderation verdict and action to SQLite."""
    with _db_lock:
        with _get_db_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO comments (
                    comment_id, text, language, label, confidence, action, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (comment_id, text, language, label, confidence, action, reason),
            )
            conn.commit()


# Initialize DB at module import time for Gunicorn workers
init_db()

# ---------------------------------------------------------------------------
# Stage 2: Gemini Free-Tier JSON Classifier
# ---------------------------------------------------------------------------
CLASSIFIER_SYSTEM_PROMPT = """You are a strict, culturally aware Instagram Reel comment moderation classifier.
Analyze the provided Instagram comment and classify it into exactly one moderation label.

Supported languages and scripts (including mixed-language, slang, misspellings, elongated vowels like "stfuuu"/"podaanggg", and emoji-coded insults):
1. English
2. Hindi (Devanagari script or romanized Hinglish)
3. Telugu (Telugu script or romanized Tenglish/Tanglish)
4. Tamil (Tamil script or romanized Tanglish)
5. Malayalam (Malayalam script or romanized Manglish)
6. Any mixed-language combinations of the above

Label definitions:
- "allow": praise, compliments, neutral remarks, friendly banter, jokes, memes, harmless emojis, mild constructive criticism.
- "hide": insults, toxic sarcasm, abusive slang, profanity directed at someone, body-shaming, demeaning remarks, borderline spam.
- "delete": severe hate speech, caste/religion/gender/racial slurs, targeted harassment, doxxing, violent threats, self-harm encouragement, scam/phishing links.

Output ONLY a valid JSON object with these exact keys:
{
  "language": "<detected language or mix, e.g. 'English', 'Hinglish', 'Tamil/Tanglish', 'Telugu', 'Malayalam/Manglish'>",
  "label": "<'allow' | 'hide' | 'delete'>",
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<concise 5-10 word explanation>"
}"""


def _safe_fallback(reason: str) -> Dict[str, Any]:
    return {
        "language": "unknown",
        "label": "allow",
        "confidence": 0.0,
        "reason": reason,
    }


def _extract_gemini_text(data: Dict[str, Any]) -> str:
    """Extract model text from either generateContent or interactions API responses."""
    # 1. Standard generateContent response
    candidates = data.get("candidates")
    if isinstance(candidates, list) and candidates:
        parts = candidates[0].get("content", {}).get("parts", [])
        if parts and isinstance(parts[0], dict) and "text" in parts[0]:
            return str(parts[0]["text"]).strip()

    # 2. Interactions API (steps -> model_output -> content -> text)
    steps = data.get("steps")
    if isinstance(steps, list):
        for step in reversed(steps):
            if isinstance(step, dict) and step.get("type") == "model_output":
                for block in step.get("content", []):
                    if isinstance(block, dict) and block.get("type") == "text" and "text" in block:
                        return str(block["text"]).strip()

    # 3. Interactions API fallback (outputs -> text)
    outputs = data.get("outputs")
    if isinstance(outputs, list):
        for out in reversed(outputs):
            if isinstance(out, dict) and "text" in out:
                return str(out["text"]).strip()

    raise KeyError("No text content found in Gemini response")


def classify_with_gemini(comment_text: str) -> Dict[str, Any]:
    """Classify comment text using Gemini's free-tier JSON mode or Interactions API."""
    if not GEMINI_API_KEY:
        logger.error("[ERROR] GEMINI_API_KEY is not configured; defaulting to allow.")
        return _safe_fallback("Missing GEMINI_API_KEY configuration")

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }

    serialized_comment = json.dumps(comment_text, ensure_ascii=False)
    prompt = (
        f"{CLASSIFIER_SYSTEM_PROMPT}\n\n"
        f"Comment to classify (JSON string): {serialized_comment}"
    )

    models_to_try = [GEMINI_MODEL]
    if GEMINI_MODEL != "gemini-3.5-flash":
        models_to_try.append("gemini-3.5-flash")

    data = None
    last_error = "Gemini API request failed"

    for attempt, model_name in enumerate(models_to_try):
        if GEMINI_API_KEY.startswith("AQ."):
            url = "https://generativelanguage.googleapis.com/v1beta/interactions"
            payload: Dict[str, Any] = {
                "model": model_name,
                "input": prompt,
            }
        else:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model_name}:generateContent"
            )
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": 0.1,
                },
            }

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=25)
            if resp.status_code in (429, 503) and attempt < len(models_to_try) - 1:
                logger.warning(
                    "[WARN] Gemini %s returned %s; retrying with fallback model...",
                    model_name,
                    resp.status_code,
                )
                time.sleep(1.5)
                continue
            if not resp.ok:
                key_hint = f"{GEMINI_API_KEY[:6]}..." if len(GEMINI_API_KEY) >= 6 else "short"
                logger.error(
                    "[ERROR] Gemini API request failed: url=%s model=%s key=%s status=%s body=%s",
                    url,
                    model_name,
                    key_hint,
                    resp.status_code,
                    resp.text[:500],
                )
                return _safe_fallback(f"Gemini API error ({resp.status_code})")
            data = resp.json()
            break
        except requests.RequestException as exc:
            sanitized_err = str(exc).replace(GEMINI_API_KEY, "***")
            logger.error("[ERROR] Gemini API request exception (%s): %s", model_name, sanitized_err)
            last_error = "Gemini API request failed"
            if attempt < len(models_to_try) - 1:
                time.sleep(1.5)
                continue
            return _safe_fallback(last_error)
        except ValueError as exc:
            logger.error("[ERROR] Gemini API returned invalid JSON: %s", exc)
            return _safe_fallback("Gemini returned invalid JSON")

    if data is None:
        return _safe_fallback(last_error)

    try:
        raw_text = _extract_gemini_text(data)
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
        parsed = json.loads(raw_text)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.error("[ERROR] Failed to parse Gemini classification payload: %s", exc)
        return _safe_fallback("Failed to parse Gemini verdict")

    label = str(parsed.get("label", "allow")).strip().lower()
    if label not in ("allow", "hide", "delete"):
        label = "allow"

    try:
        confidence = float(parsed.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    language = str(parsed.get("language", "unknown")).strip() or "unknown"
    reason = str(parsed.get("reason", "No reason provided")).strip() or "No reason provided"

    return {
        "language": language,
        "label": label,
        "confidence": confidence,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Instagram Graph API Actions
# ---------------------------------------------------------------------------
def _determine_action(label: str, confidence: float) -> str:
    if label == "delete" and confidence >= 0.92:
        return "delete"
    if label in ("hide", "delete") and confidence >= 0.60:
        return "hide"
    return "allow"


def _execute_ig_action(comment_id: str, action: str) -> None:
    if action == "allow":
        return

    if DRY_RUN:
        logger.info("[DRY_RUN] Would execute %s on comment_id=%s", action.upper(), comment_id)
        return

    if not IG_ACCESS_TOKEN:
        logger.error(
            "[ERROR] IG_ACCESS_TOKEN is not configured; cannot execute %s on comment_id=%s",
            action.upper(),
            comment_id,
        )
        return

    headers = {"Authorization": f"Bearer {IG_ACCESS_TOKEN}"}
    graph_host = "graph.facebook.com" if IG_ACCESS_TOKEN.startswith("EAA") else "graph.instagram.com"
    base_url = f"https://{graph_host}/{IG_GRAPH_VERSION}/{comment_id}"

    try:
        if action == "delete":
            resp = requests.delete(base_url, headers=headers, timeout=15)
        elif action == "hide":
            resp = requests.post(f"{base_url}?hide=true", headers=headers, timeout=15)
        else:
            return

        if not resp.ok:
            logger.error(
                "[ERROR] Instagram Graph API %s failed for comment_id=%s status=%s body=%s",
                action.upper(),
                comment_id,
                resp.status_code,
                resp.text,
            )
    except requests.RequestException as exc:
        logger.error(
            "[ERROR] Instagram Graph API %s request exception for comment_id=%s: %s",
            action.upper(),
            comment_id,
            exc,
        )


def process_comment(comment_id: str, comment_text: str) -> None:
    """Run deduplication, two-stage moderation, and Instagram action in background."""
    with _in_flight_lock:
        if comment_id in _in_flight_ids:
            return
        _in_flight_ids.add(comment_id)

    try:
        if is_comment_processed(comment_id):
            return

        # Stage 1: Fast Regex Pre-Filter
        if SPAM_REGEX.search(comment_text):
            verdict = {
                "language": "unknown",
                "label": "hide",
                "confidence": 0.95,
                "reason": "Matched fast spam or promo pre-filter",
            }
        else:
            # Stage 2: Gemini Free-Tier Classifier
            verdict = classify_with_gemini(comment_text)

        label = verdict["label"]
        confidence = verdict["confidence"]
        language = verdict["language"]
        reason = verdict["reason"]
        action = _determine_action(label, confidence)

        _execute_ig_action(comment_id, action)

        record_comment(
            comment_id=comment_id,
            text=comment_text,
            language=language,
            label=label,
            confidence=confidence,
            action=action,
            reason=reason,
        )

        tag = f"[{action.upper()}]"
        logger.info(
            "%s comment_id=%s lang=%s label=%s conf=%.2f reason=%s",
            tag,
            comment_id,
            language,
            label,
            confidence,
            reason,
        )
    except Exception as exc:
        logger.exception("[ERROR] Unhandled exception processing comment_id=%s: %s", comment_id, exc)
    finally:
        with _in_flight_lock:
            _in_flight_ids.discard(comment_id)


# ---------------------------------------------------------------------------
# Flask App & Webhook Endpoints
# ---------------------------------------------------------------------------
app = Flask(__name__)


def _verify_meta_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    """Validate X-Hub-Signature-256 header using HMAC-SHA256. Fails closed."""
    if not META_APP_SECRET or not signature_header:
        return False
    if not signature_header.startswith("sha256="):
        return False

    expected_digest = hmac.new(
        META_APP_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    expected_header = f"sha256={expected_digest}"
    return hmac.compare_digest(expected_header, signature_header)


@app.route("/health", methods=["GET"])
def health() -> Any:
    return jsonify({"status": "ok"}), 200


@app.route("/webhook", methods=["GET"])
def verify_webhook() -> Any:
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge", "")

    if (
        mode == "subscribe"
        and IG_VERIFY_TOKEN
        and token is not None
        and hmac.compare_digest(token, IG_VERIFY_TOKEN)
    ):
        return challenge, 200

    return "Forbidden", 403


@app.route("/webhook", methods=["POST"])
def handle_webhook() -> Any:
    raw_body = request.get_data()
    signature = request.headers.get("X-Hub-Signature-256")

    if not _verify_meta_signature(raw_body, signature):
        logger.warning("[ERROR] Invalid or missing X-Hub-Signature-256 on POST /webhook")
        return jsonify({"error": "Forbidden"}), 403

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "ok"}), 200

    for entry in payload.get("entry", []):
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes", []):
            if not isinstance(change, dict):
                continue
            if change.get("field") != "comments":
                continue

            value = change.get("value")
            if not isinstance(value, dict):
                continue

            comment_id = str(value.get("id", "")).strip()
            comment_text = value.get("text")
            if not comment_id or comment_text is None:
                continue

            thread = threading.Thread(
                target=process_comment,
                args=(comment_id, str(comment_text)),
                daemon=True,
            )
            thread.start()

    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
