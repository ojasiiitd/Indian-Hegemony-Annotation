"""Read-only view of a v1 Sheet1 CSV snapshot for the local Admin page.

Local runs read the dev sheet tab (`testing`), which holds only test rows. This
lets an admin browse the production data from a downloaded snapshot without
pointing the app at Sheet1. Nothing here writes anywhere.

The snapshot file lives under the gitignored data/ folder, so on a server
without it the switch simply doesn't appear.
"""
import csv
import os
import sys

from config import BASE_DIR, KEYS

SNAPSHOT_CSV = str(KEYS.get("V1_SNAPSHOT_CSV") or os.path.join(
    BASE_DIR, "data", "sheet_snapshot_20261130_2245", "Sheet1.csv"))

_cache = {"mtime": None, "records": []}


def available():
    return os.path.isfile(SNAPSHOT_CSV)


def label():
    folder = os.path.basename(os.path.dirname(SNAPSHOT_CSV))
    return f"Production snapshot (read-only): {folder}/{os.path.basename(SNAPSHOT_CSV)}"


def load_records():
    """Snapshot rows as nested records, the same shape load_records_from_sheet returns."""
    from sheets import _row_map_to_record  # same row → record conversion as the live sheet

    mtime = os.path.getmtime(SNAPSHOT_CSV)
    if _cache["mtime"] == mtime:
        return _cache["records"]
    csv.field_size_limit(sys.maxsize)
    records = []
    with open(SNAPSHOT_CSV, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        headers = next(reader)
        for row in reader:
            if not any(str(c).strip() for c in row):
                continue
            row = row + [""] * max(0, len(headers) - len(row))
            record = _row_map_to_record({headers[i]: row[i] for i in range(len(headers))})
            if record["id"]:
                records.append(record)
    _cache.update(mtime=mtime, records=records)
    return records
