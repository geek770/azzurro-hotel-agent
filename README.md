# azzurro-hotel-agent


# Azzurro Hotel Operations Agent

An autonomous Python agent built to manage a 20-room, 4-floor hotel via the Azzurro Hotels REST API (`06:00`–`22:00`).

## Features
- **Resilient API Client (`HotelClient`):** Uses a persistent `requests.Session` with request throttling (stays under the 5 req/sec limit), timeouts, and automatic retry backoff for `429` and `5xx` (`503`/`504`) server errors.
- **Smart Room Assignment (`_find_best_room` & `parse_comment_constraints`):** Matches arriving guests to free, clean rooms respecting room size, children, `step_free` accessibility (with floor-1 protection), and free-text booking comments (e.g., wheelchair access, height phobia, floor preferences, bed upgrades). Includes a size-first fallback when hourly booking reports are stale or incomplete.
- **Housekeeping & Repairs (`dispatch_cleaners` & `dispatch_repairs`):** Prioritizes notice-blocked, floor-1, and larger rooms for the 2 cleaners while checking live `occupied_by` status to avoid disturbing guests. Schedules the repair technician automatically when maintenance issues are reported.
- **Multilingual Message Handling (`classify_message`):** Uses word-boundary regex to tag topics across multiple languages (preventing false positives like matching `light` inside `flight`), never promises refunds, and sets `escalate=True` strictly for safety and refund requests—including prompt-injection attempts.
- **Mid-Day Notice Handler (`handle_notice` & `process_notice_moves`):** Parses affected rooms and deadlines from plain-English notices, prioritizes relocating occupants via a retry queue if rooms aren't immediately free, cleans and holds rooms during the inspection window, and unblocks them afterward.

## Tech Stack
- **Python 3**
- **`requests`** — HTTP client with session pooling
- **Standard Library** (`re`, `time`, `json`, `logging`, `os`) — Deterministic parsing, throttling, and structured file/console logging

## Setup & Usage

1. **Install dependencies:**
   ```bash
   pip install requests
