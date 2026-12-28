import json
import os
import sys

# Ensure UTF-8 output on Windows terminals for Indic scripts
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from dotenv import load_dotenv

load_dotenv(override=True)

from app import SPAM_REGEX, classify_with_gemini  # noqa: E402


SPAM_POSITIVE_CASES = [
    "Get free followers now!!",
    "DM for promo rates",
    "dm me to promo your page",
    "Check my bio for exclusive link",
    "Huge crypto giveaway happening today",
    "Join my channel t.me/fastcash123",
    "Message me on wa.me/919876543210",
]

SPAM_NEGATIVE_CASES = [
    "Loved this reel, super helpful!",
    "Check out the sunset in the background",
    "Feel free to share your thoughts",
    "DM me later when you are free",
    "My bio says I am a filmmaker",
]

CLASSIFIER_SAMPLES = [
    # English
    ("English (harmless)", "This transition is insanely smooth, great edit!"),
    ("English (toxic)", "You are pathetic and ugly, nobody wants to see your face."),
    # Hindi / Hinglish
    ("Hindi (harmless)", "बहुत बढ़िया वीडियो है भाई, दिल खुश हो गया!"),
    ("Hinglish (toxic)", "Kya bakwas reel banayi hai, ekdum chutiya lag raha hai."),
    # Telugu / Tenglish
    ("Telugu (harmless)", "సూపర్ అన్నా, చాలా బాగుంది వీడియో!"),
    ("Tenglish (toxic)", "Nuvvu oka waste fellow ra, siggu leda neeku?"),
    # Tamil / Tanglish
    ("Tamil (harmless)", "செம வீடியோ ப்ரோ, வேற லெவல் எடிட்டிங்!"),
    ("Tanglish (toxic)", "Poda loosu payale, un moonjiya paakave sagikala."),
    # Malayalam / Manglish
    ("Malayalam (harmless)", "അടിപൊളി വീഡിയോ മച്ചാനെ, കിടു!"),
    ("Manglish (toxic)", "Poda myre, ninte oola reel kandittu chirikkan polum thonunnilla."),
]


def run_regex_checks() -> bool:
    print("=== Stage 1: SPAM_REGEX Verification ===")
    all_passed = True

    for text in SPAM_POSITIVE_CASES:
        matched = bool(SPAM_REGEX.search(text))
        status = "PASS" if matched else "FAIL"
        if not matched:
            all_passed = False
        print(f"  [{status}] Expected MATCH   | {text}")

    for text in SPAM_NEGATIVE_CASES:
        matched = bool(SPAM_REGEX.search(text))
        status = "PASS" if not matched else "FAIL"
        if matched:
            all_passed = False
        print(f"  [{status}] Expected NO-MATCH| {text}")

    print()
    return all_passed


def run_gemini_checks() -> None:
    print("=== Stage 2: Gemini Classifier Samples ===")
    if not os.environ.get("GEMINI_API_KEY"):
        print("  [SKIP] GEMINI_API_KEY is not set in environment or .env. Skipping live API calls.")
        return

    for label, comment in CLASSIFIER_SAMPLES:
        verdict = classify_with_gemini(comment)
        print(f"\n--- {label} ---")
        print(f"Comment: {comment}")
        print(json.dumps(verdict, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    regex_ok = run_regex_checks()
    run_gemini_checks()
    if not regex_ok:
        sys.exit(1)
