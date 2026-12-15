"""Bind an operator's OCR review to the exact extracted evidence."""

import hashlib
import json
from collections import defaultdict


def evidence_hash(rows):
    text = sorted(({key: value for key, value in row.items() if key != "checked_at"} for row in rows),
                  key=lambda row: row["id"])
    return hashlib.sha256(json.dumps(text, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def apply_receipts(events, receipts):
    result = []
    for item in events:
        event = {key: value for key, value in item.items() if key != "ocr_verified"}
        if (event.get("ocr_hash") and event.get("status") in {"indexed", "partial_text"}
                and receipts.get(event["url"]) == event["ocr_hash"]):
            event["ocr_verified"] = True
        result.append(event)
    return result


def assign_reviews(archive, receipts):
    pages = defaultdict(list)
    for row in archive["records"]:
        if "OCR" in row.get("section", ""):
            pages[row["url"].split("#")[0]].append(row)
    events = []
    for item in archive["coverage"]:
        if records := pages.get(item["url"]):
            item = {**item, "ocr_hash": evidence_hash(records),
                    "ocr_pages": sorted({row["page"] for row in records if row["page"]})}
        events.append(item)
    return {**archive, "coverage": apply_receipts(events, receipts)}
