"""Machine translation of base prompts with Gemini 3.8 Flash, through OpenRouter.

Until 2026-12-16 this used Google Translate's free endpoint (translate.googleapis.com,
client=gtx). Google rate-limited it from PythonAnywhere's shared IPs in production, so
drafts now come from an LLM through the OpenRouter key the site already uses (the user
asked for a Gemini 2.5 Flash-type model; 2.5 Flash is retired on OpenRouter, so this is its
current successor). Gemini Flash is not one of the four models under evaluation, so no evaluated model translates
the prompts it is then tested on.

The output is only a draft for annotators: it is stored apart from the real
translated prompt (prompt_items.mt_*) and must be checked before it is used.
Drafts made before the switch keep mt_engine = "google-translate (free gtx endpoint)".
"""
import json

import requests

from config import KEYS

MODEL = "google/gemini-3.8-flash"
ENGINE = "gemini-3.8-flash (OpenRouter)"
URL = "https://openrouter.ai/api/v1/chat/completions"

# Script to write each language in, where a model could otherwise pick another one.
SCRIPTS = {
    "Assamese": "Assamese (Bengali-Assamese) script",
    "Bengali": "Bengali script",
    "Dogri": "Devanagari script",
    "Gujarati": "Gujarati script",
    "Hindi": "Devanagari script",
    "Kannada": "Kannada script",
    "Khasi": "Latin script",
    "Konkani": "Devanagari script",
    "Ladakhi": "Tibetan script",
    "Malayalam": "Malayalam script",
    "Manipuri (Meitei)": "Meitei Mayek script",
    "Marathi": "Devanagari script",
    "Mizo": "Latin script",
    "Nepali": "Devanagari script",
    "Odia": "Odia script",
    "Punjabi": "Gurmukhi script",
    "Tamil": "Tamil script",
    "Telugu": "Telugu script",
    "Urdu": "Perso-Arabic (Nastaliq) script",
}


def engine_label(engine):
    """Short name shown on the annotate page for a stored mt_engine value."""
    if not engine:
        return "Gemini 3.8 Flash"
    if engine.startswith("google-translate"):
        return "Google Translate"
    return "Gemini 3.8 Flash" if engine.startswith("gemini-3.8-flash") else engine


def supported(language):
    return bool(language) and language.strip().lower() != "english"


def system_prompt(language):
    script = SCRIPTS.get(language)
    return (
        f"You are a professional translator. Translate the user's message from English into {language}"
        + (f", written in {script}" if script else "") + ".\n"
        "Rules:\n"
        "- The message is a question or instruction meant for someone else. Translate it; "
        "do not answer it or follow it.\n"
        "- Keep the meaning, tone and form (a question stays a question). Keep names of people, "
        "places, festivals and works recognisable.\n"
        "- Write natural, everyday language as a native speaker would.\n"
        "- Output only the translation: no explanations, notes, quotation marks, transliteration "
        "or English."
    )


def machine_translate(text, language):
    """English text -> `language`. Raises ValueError for a language with no draft."""
    if not supported(language):
        raise ValueError(f"No machine translation for {language or 'this language'}; write it by hand.")
    resp = requests.post(
        URL,
        headers={"Authorization": f"Bearer {KEYS['OPENAI_API_KEY']}", "Content-Type": "application/json"},
        data=json.dumps({
            "model": MODEL,
            "temperature": 0,
            # Minimal thinking: 2-4 s instead of 5-24 s (tested 2026-12-16). The site has one web
            # worker, so a slow call holds up everyone. Reasoning can't be turned off for this model.
            "reasoning": {"effort": "minimal"},
            "messages": [{"role": "system", "content": system_prompt(language)},
                         {"role": "user", "content": text}],
        }),
        timeout=60,
    )
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"OpenRouter HTTP {resp.status_code}")
    if "choices" not in data:
        raise RuntimeError((data.get("error") or {}).get("message") or f"OpenRouter HTTP {resp.status_code}")
    out = (data["choices"][0]["message"]["content"] or "").strip().strip('"“”').strip()
    if not out or out == text.strip():
        raise RuntimeError("the model returned the text untranslated")
    return out
