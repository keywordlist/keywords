#!/usr/bin/env python3
"""
cron_app.py
"""

import os
import json
import logging
import requests
from datetime import datetime, timezone
from typing import List, Dict, Any

# -------------------- CONFIG & ENV CHECK --------------------
REQUIRED_ENV = ["SUPABASE_URL", "SUPABASE_KEY", "DF_API_BASIC_AUTH", "PINGBACK_BASE_URL"]
_missing = [e for e in REQUIRED_ENV if e not in os.environ]
if _missing:
    raise SystemExit(f"Missing required environment variables: {', '.join(_missing)}")

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"]
DF_AUTH = os.environ["DF_API_BASIC_AUTH"]
PINGBACK = os.environ["PINGBACK_BASE_URL"].rstrip("/")

HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json"
}

DF_HEADERS = {
    "Authorization": f"Basic {DF_AUTH}",
    "Content-Type": "application/json"
}

PROJECTS_URL = f"{SUPABASE_URL}/rest/v1/projects"
KEYWORDS_URL = f"{SUPABASE_URL}/rest/v1/keywords"
PROCESSING_URL = f"{SUPABASE_URL}/rest/v1/processing"

DF_GOOGLE_ENDPOINT = "https://api.dataforseo.com/v3/serp/google/organic/task_post"
DF_BING_ENDPOINT   = "https://api.dataforseo.com/v3/serp/bing/organic/task_post"

# -------------------- LOGGING --------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("cron_dataforseo")

# -------------------- TRACK API CALLS --------------------
api_calls_summary: List[Dict[str, Any]] = []

# -------------------- SUPABASE HELPERS --------------------
def sb_get(table_url: str, params: Dict[str, Any] = None) -> List[Dict[str, Any]]:
    params = dict(params or {})
    if "select" not in params:
        params["select"] = "*"
    r = requests.get(table_url, headers=HEADERS, params=params, timeout=30)
    r.raise_for_status()
    return r.json()

def sb_insert(table_url: str, rows: List[Dict[str, Any]]):
    if not rows:
        return []
    r = requests.post(
        table_url,
        headers={**HEADERS, "Prefer": "return=representation"},
        json=rows,
        timeout=30
    )
    r.raise_for_status()
    return r.json()

def sb_update_project(project_id, frequency_override=None):
    now = datetime.now(timezone.utc).isoformat()
    params = {"project_id": f"eq.{project_id}"}

    payload = {"date_processed": now}
    if frequency_override:
        payload["frequency"] = frequency_override

    r = requests.patch(
        PROJECTS_URL,
        headers=HEADERS,
        params=params,
        json=payload,
        timeout=30
    )
    r.raise_for_status()

    if not r.text:
        return None

    try:
        return r.json()
    except Exception:
        return None

# -------------------- CORE LOGIC --------------------
def is_due(freq: str, last_date: str) -> bool:
    now = datetime.now(timezone.utc)
    today = now.date()

    if not freq:
        return False

    freq = freq.lower().strip()

    if freq in ("instant_daily", "instant_weekly"):
        return True

    last_day = None
    if last_date:
        try:
            last_day = datetime.fromisoformat(last_date.replace("Z", "+00:00")).date()
        except Exception:
            last_day = None

    if freq == "daily":
        return last_day is None or last_day < today

    if freq == "weekly":
        if now.weekday() != 0:  # Monday UTC
            return False
        return last_day is None or last_day < today

    return False

def build_task_payload(kw: Dict[str, Any]) -> Dict[str, Any]:
    try:
        depth_val = int(kw.get("depth", 100) or 100)
    except Exception:
        depth_val = 100

    return {
        "keyword": kw.get("keyword", "") or "",
        "priority": 1,
        "tag": str(kw.get("keyword_id", "")),
        "pingback_url": f"{PINGBACK}?id=$id&tag=$tag",
        "device": kw.get("device", "") or "",
        "depth": depth_val,
        "os": kw.get("os", "windows") or "windows",
        "language_code": kw.get("language_code", "") or "",
        "location_code": kw.get("location_code", "") or ""
    }

def post_to_dataforseo(endpoint: str, tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
    r = requests.post(endpoint, headers=DF_HEADERS, json=tasks, timeout=60)

    api_calls_summary.append({
        "url": endpoint,
        "status_code": r.status_code,
        "request_body": tasks,
        "response_snippet": r.text[:2000]
    })

    r.raise_for_status()
    return r.json()

# -------------------- MAIN FLOW --------------------
def main():
    projects = sb_get(PROJECTS_URL)

    for proj in projects:
        project_id = proj.get("project_id") or proj.get("id")
        freq = (proj.get("frequency") or "").lower()
        last = proj.get("date_processed")

        if not is_due(freq, last):
            continue

        keywords = sb_get(KEYWORDS_URL, params={"project_id": f"eq.{project_id}"})

        for i in range(0, len(keywords), 100):
            batch = keywords[i:i + 100]

            google_tasks = []
            bing_tasks = []

            for kw in batch:
                engine = (kw.get("search_engine") or "google").lower()
                payload = build_task_payload(kw)

                if engine == "bing":
                    bing_tasks.append(payload)
                else:
                    google_tasks.append(payload)

            for endpoint, tasks in (
                (DF_GOOGLE_ENDPOINT, google_tasks),
                (DF_BING_ENDPOINT, bing_tasks),
            ):
                if not tasks:
                    continue

                df_response = post_to_dataforseo(endpoint, tasks)
                tasks_resp = df_response.get("tasks") or []

                processing_rows = []
                for t in tasks_resp:
                    processing_rows.append({
                        "processing_id": t.get("id"),
                        "status_code": t.get("status_code"),
                        "status_message": t.get("status_message"),
                        "keyword_id": (t.get("data") or {}).get("tag"),
                        "project_id": project_id
                    })

                if processing_rows:
                    sb_insert(PROCESSING_URL, processing_rows)

        if freq == "instant_daily":
            sb_update_project(project_id, frequency_override="daily")
        elif freq == "instant_weekly":
            sb_update_project(project_id, frequency_override="weekly")
        else:
            sb_update_project(project_id)

    _print_final_summary()

def _print_final_summary():
    logger.info("=== DataForSEO API CALLS SUMMARY ===")
    if not api_calls_summary:
        logger.info("No DataForSEO calls were made during this run.")
        return

    for idx, call in enumerate(api_calls_summary, start=1):
        logger.info(
            "Call %d | Status=%s | Body size=%d",
            idx,
            call.get("status_code"),
            len(json.dumps(call.get("request_body", [])))
        )

if __name__ == "__main__":
    main()
