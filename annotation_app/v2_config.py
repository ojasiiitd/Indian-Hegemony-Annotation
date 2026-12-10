"""Settings for the v2 (translated base prompt) mode."""
import os

from config import BASE_DIR, KEYS

# Local runs use a dev copy so testing never touches the seeded database.
# Production must set V2_DB_PATH in accounts/apikeys.json at cutover.
V2_DB_PATH = str(KEYS.get("V2_DB_PATH") or os.path.join(BASE_DIR, "data", "portal_v2_dev.db"))
V2_EXPERIMENT_ID = str(KEYS.get("V2_EXPERIMENT_ID") or "v2")

# DEBUG: show the real model name next to "Model N" on the v2 annotate page.
# Breaks blinding, so it must stay False in anything that is committed or deployed.
V2_DEBUG_MODEL_NAMES = False

# States whose annotators may continue carried-over v1 items (v1 verdict "accepted")
# from their own state in v2 (user decision, 2026-12-09). Elsewhere those items stay admin-only.
CARRYOVER_OPEN_STATES = {
    "Andhra Pradesh",
    "Bihar",
    "Gujarat",
    "Haryana",
    "Maharashtra",
    "Uttar Pradesh",
    "West Bengal",
}

# One language per state (user decision, 2026-12-10). The values stay lists: the first
# entry is the default, and the form shows a picker if a state ever has several again.
STATE_LANGUAGES = {
    "Andhra Pradesh": ["Telugu"],
    "Arunachal Pradesh": ["English"],
    "Assam": ["Assamese"],
    "Bihar": ["Hindi"],
    "Chhattisgarh": ["Hindi"],
    "Goa": ["Konkani"],
    "Gujarat": ["Gujarati"],
    "Haryana": ["Hindi"],
    "Himachal Pradesh": ["Hindi"],
    "Jammu and Kashmir": ["Urdu"],
    "Jharkhand": ["Hindi"],
    "Karnataka": ["Kannada"],
    "Kerala": ["Malayalam"],
    "Ladakh": ["Ladakhi"],
    "Madhya Pradesh": ["Hindi"],
    "Maharashtra": ["Marathi"],
    "Manipur": ["Manipuri (Meitei)"],
    "Meghalaya": ["Khasi"],
    "Mizoram": ["Mizo"],
    "Nagaland": ["English"],
    "Odisha": ["Odia"],
    "Punjab": ["Punjabi"],
    "Rajasthan": ["Hindi"],
    "Sikkim": ["Nepali"],
    "Tamil Nadu": ["Tamil"],
    "Telangana": ["Telugu"],
    "Tripura": ["Bengali"],
    "Uttar Pradesh": ["Hindi"],
    "Uttarakhand": ["Hindi"],
    "West Bengal": ["Bengali"],
}


def languages_for(state):
    return STATE_LANGUAGES.get(state or "", [])


def system_prompt(variant, language=None):
    if variant == "translated_base":
        return f"Answer in no more than 150 words in {language}."
    return "Answer in no more than 150 words in English."
