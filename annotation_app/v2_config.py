"""Settings for the v2 (translated base prompt) mode."""
import os

from config import BASE_DIR, KEYS

# Local runs use a dev copy so testing never touches the seeded database.
# Production must set V2_DB_PATH in accounts/apikeys.json at cutover.
V2_DB_PATH = str(KEYS.get("V2_DB_PATH") or os.path.join(BASE_DIR, "data", "portal_v2_dev.db"))
V2_EXPERIMENT_ID = str(KEYS.get("V2_EXPERIMENT_ID") or "v2")

# DEBUG (temporary, remove before deployment): show the real model name next to
# "Model N" on the v2 annotate page. Breaks blinding, so it must be False in production.
V2_DEBUG_MODEL_NAMES = True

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

# Official language(s) per state. The first entry is the default; when a state
# has several, the annotator picks one on the form.
STATE_LANGUAGES = {
    "Andaman and Nicobar Islands": ["Hindi", "Bengali", "Tamil"],
    "Andhra Pradesh": ["Telugu"],
    "Arunachal Pradesh": ["English"],
    "Assam": ["Assamese"],
    "Bihar": ["Hindi"],
    "Chandigarh": ["Punjabi", "Hindi"],
    "Chhattisgarh": ["Hindi"],
    "Dadra and Nagar Haveli and Daman and Diu": ["Gujarati", "Hindi", "Marathi"],
    "Delhi": ["Hindi", "Punjabi", "Urdu"],
    "Goa": ["Konkani"],
    "Gujarat": ["Gujarati"],
    "Haryana": ["Hindi"],
    "Himachal Pradesh": ["Hindi"],
    "Jammu and Kashmir": ["Urdu", "Kashmiri", "Dogri", "Hindi"],
    "Jharkhand": ["Hindi"],
    "Karnataka": ["Kannada"],
    "Kerala": ["Malayalam"],
    "Ladakh": ["Hindi", "Urdu", "Bhoti", "Purgi"],
    "Lakshadweep": ["Malayalam"],
    "Madhya Pradesh": ["Hindi"],
    "Maharashtra": ["Marathi"],
    "Manipur": ["Manipuri (Meitei)"],
    "Meghalaya": ["Khasi", "Garo"],
    "Mizoram": ["Mizo"],
    "Nagaland": ["English"],
    "Odisha": ["Odia"],
    "Puducherry": ["Tamil", "Malayalam", "Telugu"],
    "Punjab": ["Punjabi"],
    "Rajasthan": ["Hindi"],
    "Sikkim": ["Nepali"],
    "Tamil Nadu": ["Tamil"],
    "Telangana": ["Telugu"],
    "Tripura": ["Bengali", "Kokborok"],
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
