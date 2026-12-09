"""Machine translation of base prompts with Google Translate's free endpoint (no API key).

It calls translate.googleapis.com (client=gtx), the endpoint free libraries such as
googletrans use. On 2026-12-08 deep-translator (translate.google.com/m) was sent to
Google's bot check and googletrans returned the English text unchanged, so the call is
made directly, and an unchanged result counts as a failure.

The output is only a draft for annotators: it is stored apart from the real
translated prompt (prompt_items.mt_*) and must be checked before it is used.
"""
import requests

ENGINE = "google-translate (free gtx endpoint)"
URL = "https://translate.googleapis.com/translate_a/single"

# Language names used in STATE_LANGUAGES -> Google Translate codes.
# Not supported by Google (no draft offered): Kashmiri, Khasi, Garo, Bhoti, Purgi, Kokborok.
LANGUAGE_CODES = {
    "Assamese": "as",
    "Bengali": "bn",
    "Dogri": "doi",
    "Gujarati": "gu",
    "Hindi": "hi",
    "Kannada": "kn",
    "Konkani": "gom",
    "Malayalam": "ml",
    "Manipuri (Meitei)": "mni-Mtei",
    "Marathi": "mr",
    "Mizo": "lus",
    "Nepali": "ne",
    "Odia": "or",
    "Punjabi": "pa",
    "Tamil": "ta",
    "Telugu": "te",
    "Urdu": "ur",
}


def supported(language):
    return language in LANGUAGE_CODES


def machine_translate(text, language):
    """English text -> `language`. Raises ValueError for an unsupported language."""
    code = LANGUAGE_CODES.get(language)
    if not code:
        raise ValueError(f"Google Translate has no draft for {language or 'this language'}; write it by hand.")
    resp = requests.get(URL, params={"client": "gtx", "sl": "en", "tl": code, "dt": "t", "q": text},
                        timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    if resp.status_code != 200:
        raise RuntimeError(f"Google Translate HTTP {resp.status_code}")
    try:
        out = "".join(part[0] for part in resp.json()[0] if part and part[0]).strip()
    except (ValueError, TypeError, IndexError) as e:
        raise RuntimeError(f"unexpected Google Translate response: {e}")
    if not out or out == text.strip():
        raise RuntimeError("Google Translate returned the text untranslated")
    return out
