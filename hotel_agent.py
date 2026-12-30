import os
import re
import time
import json
import logging
from typing import Dict, List, Optional, Tuple
import requests

# ---------------- CONFIG ----------------
BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
API_KEY = os.environ.get("HOTEL_API_KEY", "")

MIN_REQUEST_INTERVAL = 0.28  # max 5 req/sec -> safe throttle
POLL_INTERVAL = 1.5

ROOM_SIZE = {"single": 1, "double": 2, "family": 3}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler("hotel_run.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("hotel-agent")


def _to_minutes(hhmm: str) -> Optional[int]:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(hhmm or ""))
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


class HotelClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.last_req_ts = 0.0
        self.hotel_time = "--:--"

    def _throttle(self):
        elapsed = time.time() - self.last_req_ts
        if elapsed < MIN_REQUEST_INTERVAL:
            time.sleep(MIN_REQUEST_INTERVAL - elapsed)
        self.last_req_ts = time.time()

    def request(self, method: str, path: str, params=None, json_body=None, retries: int = 5):
        url = f"{self.base_url}{path}"
        for attempt in range(1, retries + 1):
            self._throttle()
            try:
                resp = self.session.request(
                    method, url, params=params, json=json_body, timeout=15
                )
                if resp.status_code == 429 or resp.status_code >= 500:
                    wait = min(3.0, 0.7 * attempt)
                    log.warning(f"{resp.status_code} on {method} {path}, retry {attempt}")
                    time.sleep(wait)
                    continue
                data = resp.json() if resp.content else {}
                if "hotel_time" in data:
                    self.hotel_time = data["hotel_time"]
                if resp.status_code >= 400:
                    log.error(f"API {resp.status_code} {method} {path} body={json_body} -> {data}")
                    return None
                return data
            except requests.RequestException as e:
                log.warning(f"Network error on {method} {path} (attempt {attempt}): {e}")
                time.sleep(min(3.0, 0.7 * attempt))
        return None

    def get_status(self):
        return self.request("GET", "/status")

    def get_rooms(self):
        return self.request("GET", "/rooms")

    def get_bookings(self):
        return self.request("GET", "/bookings")

    def get_events(self, after: int = 0):
        return self.request("GET", "/events", params={"after": after})

    def assign(self, booking_id: str, room: int):
        log.info(f"[{self.hotel_time}] ASSIGN booking={booking_id} -> room={room}")
        return self.request("POST", "/assign", json_body={"booking_id": booking_id, "room": room})

    def clean(self, room: int):
        log.info(f"[{self.hotel_time}] CLEAN room={room}")
        return self.request("POST", "/clean", json_body={"room": room})

    def repair(self, room: int):
        log.info(f"[{self.hotel_time}] REPAIR room={room}")
        return self.request("POST", "/repair", json_body={"room": room})

    def reply(self, message_id: str, text: str, topics: List[str], escalate: bool):
        log.info(f"[{self.hotel_time}] REPLY msg={message_id} topics={topics} escalate={escalate} | {text}")
        return self.request(
            "POST",
            "/reply",
            json_body={
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": escalate,
            },
        )


def _has_any_word(text: str, keywords: List[str]) -> bool:
    """Match keywords on word boundaries so 'light' does NOT match 'flight'."""
    for kw in keywords:
        pattern = r"\b" + re.escape(kw.strip()) + r"\b"
        if re.search(pattern, text):
            return True
    return False


def parse_comment_constraints(comment: str, req_size: int = 1) -> dict:
    """Extract room-suitability preferences from a booking comment."""
    c = (comment or "").lower()
    constraints = {
        "step_free": False,
        "min_floor": None,
        "max_floor": None,
        "exact_floor": None,
        "prefer_quiet": False,
        "min_size": req_size,
    }

    if _has_any_word(c, [
        "wheelchair", "step-free", "step free", "mobility", "cannot use stairs",
        "no stairs", "stairs", "ground floor", "first floor", "floor 1",
    ]):
        constraints["step_free"] = True
        constraints["exact_floor"] = 1

    if _has_any_word(c, ["quiet", "noise", "light sleeper", "peaceful", "away from"]):
        constraints["prefer_quiet"] = True

    if _has_any_word(c, ["high floor", "top floor", "upper floor", "floor 3 or higher"]):
        constraints["min_floor"] = 3
    elif _has_any_word(c, [
        "low floor", "lower floor", "scared of heights", "heights",
        "nothing above the second floor", "above floor 2",
    ]):
        constraints["max_floor"] = 2

    m_floor = re.search(r"floor\s*(\d)", c)
    if m_floor:
        fl = int(m_floor.group(1))
        if "higher" in c or "or above" in c:
            constraints["min_floor"] = max(constraints["min_floor"] or 1, fl)
        elif "lower" in c or "below" in c:
            constraints["max_floor"] = min(constraints["max_floor"] or 4, fl)
        else:
            constraints["exact_floor"] = fl

    if _has_any_word(c, ["family room", "crib", "cot", "extra bed", "kids", "children", "toddler", "baby"]):
        constraints["min_size"] = max(constraints["min_size"], 3)
    elif _has_any_word(c, [
        "bigger bed", "larger bed", "bigger room", "larger room", "upgrade",
        "joining me", "sister", "brother", "double bed", "double room",
        "couple", "two people", "2 people", "partner", "wife", "husband",
    ]):
        constraints["min_size"] = max(constraints["min_size"], min(3, req_size + 1), 2)

    return constraints


def classify_message(text: str) -> Tuple[List[str], bool, bool, str]:
    """
    Returns (topics, escalate, needs_repair, reply_text).
    Never promises a refund. Escalates ONLY for refund or safety.
    Uses word boundaries to prevent false positives like 'light' in 'flight'.
    """
    t = (text or "").lower()
    topics = []
    needs_repair = False

    safety_kw = [
        "hurt", "injured", "injury", "blood", "fire", "smoke", "spark", "electric",
        "shock", "gas", "smell gas", "burning smell", "power socket", "glass", "broken glass",
        "slip", "fell", "fall", "unsafe", "emergency", "ambulance", "bleeding", "burn",
        "flood", "danger", "locked in", "trapped", "allergic", "chest pain",
        "fuego", "humo", "peligro", "herido", "incendie", "fumée", "feuer", "rauch",
    ]
    refund_kw = [
        "refund", "money back", "compensation", "discount", "chargeback",
        "reimburse", "partial refund", "free night", "overcharged", "credit",
        "reembolso", "devolución", "remboursement", "erstattung",
    ]
    repair_kw = [
        "broken", "not working", "doesn't work", "doesnt work", "stopped working",
        "leak", "leaking", "dripping", "air con", "air conditioning", "ac", "a/c",
        "heating", "heater", "hot water", "no hot water", "shower", "toilet", "sink",
        "drain", "blocked", "clogged", "light", "lamp", "bulb", "tv", "lock",
        "door lock", "door won't", "door broken", "window broken", "socket",
        "ducha", "no funciona", "arreglar", "agua", "roto", "fuga", "calefacción",
        "douche", "marche pas", "fuite", "dusche", "kaputt", "funktioniert nicht",
    ]
    room_problem_kw = repair_kw + [
        "cold water", "wifi", "wi-fi", "dirty", "stain", "smell", "mould", "mold",
        "towel", "keycard", "sucio", "olor", "sale", "schmutzig",
    ]
    noise_kw = [
        "noise", "noisy", "loud", "music", "party", "barking", "shouting", "banging",
        "can't sleep", "cant sleep", "ruido", "gritando", "bruit", "lärm",
    ]
    late_kw = [
        "late arrival", "arrive late", "arriving late", "flight delayed", "delayed",
        "check in late", "check-in late", "midnight", "11pm", "11 pm", "after 10", "after 22",
    ]
    early_kw = [
        "early check", "check in early", "check-in early", "before check-in",
        "before checkin", "couple of hours before", "arrive early", "arriving early",
        "drop bags", "luggage early", "early arrival",
    ]
    lost_kw = [
        "lost", "left behind", "forgot", "missing", "charger", "wallet", "passport",
        "umbrella", "jacket", "phone", "perdido", "olvidé", "oublié", "vergessen",
    ]

    if _has_any_word(t, safety_kw):
        topics.append("safety")
    if _has_any_word(t, refund_kw):
        topics.append("refund")
    if _has_any_word(t, room_problem_kw):
        topics.append("room_problem")
        if _has_any_word(t, repair_kw):
            needs_repair = True
    if _has_any_word(t, noise_kw):
        topics.append("noise")
    if _has_any_word(t, late_kw):
        topics.append("late_arrival")
    if _has_any_word(t, early_kw):
        topics.append("early_checkin")
    if _has_any_word(t, lost_kw):
        topics.append("lost_property")

    if not topics:
        topics.append("question")

    escalate = ("safety" in topics) or ("refund" in topics)

    parts = ["Hello, thank you for letting us know."]
    if "safety" in topics:
        parts.append(
            "Your safety is our immediate priority. I have escalated this urgently to our on-duty manager, "
            "who will follow up right away. Please stay clear of the hazard in the meantime."
        )
    if "room_problem" in topics:
        if needs_repair:
            parts.append(
                "We have logged the maintenance issue and scheduled our repair technician to inspect and fix it as soon as possible."
            )
        else:
            parts.append("We have noted the room issue and notified our team to take care of it promptly.")
    if "noise" in topics:
        parts.append("We apologize for the disturbance and will address the noise issue with the relevant room/area right away.")
    if "late_arrival" in topics:
        parts.append("We have noted your late arrival time so your room will be ready for you when you arrive.")
    if "early_checkin" in topics:
        parts.append("We have noted your early check-in request. We will prioritize getting a suitable clean room ready for you as soon as possible.")
    if "lost_property" in topics:
        parts.append("We have logged the lost item details with housekeeping and reception, and we will update you once we check the room and lost-and-found.")
    if "refund" in topics:
        parts.append(
            "Only a manager can approve any refund or compensation decision, so I have escalated your request directly to our manager for review and follow-up."
        )
    if topics == ["question"]:
        parts.append("Our team has received your message and will be happy to assist you shortly.")

    return topics, escalate, needs_repair, " ".join(parts)


class HotelAgent:
    def __init__(self, client: HotelClient):
        self.client = client
        self.after_event_id = 0
        self.seen_event_ids = set()
        self.bookings: Dict[str, dict] = {}
        self.rooms: Dict[int, dict] = {}
        self.blocked_rooms = set()
        self.blocked_until_min: Optional[int] = None
        self.pending_notice_moves: Dict[int, str] = {}  # {room_num: booking_id}
        self.arrived_unassigned: List[str] = []
        self.wait_attempts: Dict[str, int] = {}
        self.replied_messages = set()
        self.repair_queue: List[int] = []
        self.repair_in_progress_room: Optional[int] = None
        self.active_cleaners = 0
        self.pending_dirty_rooms: List[int] = []
        self.last_room_sync = 0.0
        self.last_booking_sync = 0.0

    def sync_rooms(self):
        data = self.client.get_rooms()
        if not data:
            return
        rooms_list = data.get("rooms", data if isinstance(data, list) else [])
        self.rooms = {}
        cleaners = 0
        for r in rooms_list:
            num = int(r["room"])
            self.rooms[num] = r
            if r.get("cleaner_inside"):
                cleaners += 1
            if not r.get("clean", True) and not r.get("occupied_by") and not r.get("cleaner_inside"):
                if num not in self.pending_dirty_rooms:
                    self.pending_dirty_rooms.append(num)
        self.active_cleaners = cleaners
        self.last_room_sync = time.time()

    def sync_bookings(self):
        data = self.client.get_bookings()
        if not data:
            return
        if isinstance(data, list):
            items = data
        else:
            items = (
                data.get("bookings")
                or data.get("data")
                or data.get("items")
                or data.get("report")
                or []
            )
            if not items:
                log.warning(f"sync_bookings() found 0 items. Top-level keys: {list(data.keys())}")
        for b in items:
            if not isinstance(b, dict):
                continue
            bid = b.get("booking_id")
            if not bid:
                continue
            existing = self.bookings.get(bid, {})
            merged = {**existing, **b}
            if existing.get("status") in ("cancelled", "checked_out", "arrived", "in_house"):
                merged["status"] = existing["status"]
            if existing.get("room") and not b.get("room"):
                merged["room"] = existing["room"]
            self.bookings[bid] = merged
        self.last_booking_sync = time.time()

    def poll_events(self):
        while True:
            data = self.client.get_events(after=self.after_event_id)
            if not data:
                break
            events = data.get("events", [])
            if not events:
                break
            for ev in events:
                eid = ev.get("event_id")
                if eid is not None:
                    if eid in self.seen_event_ids:
                        continue
                    self.seen_event_ids.add(eid)
                self.handle_event(ev)
            next_id = data.get("next")
            if next_id is not None and next_id > self.after_event_id:
                self.after_event_id = next_id
            else:
                self.after_event_id = max(
                    self.after_event_id,
                    max((e.get("event_id", 0) for e in events), default=0),
                )
            if len(events) < 50:
                break

    def _maybe_unblock_notice_rooms(self):
        if not self.blocked_rooms or self.blocked_until_min is None:
            return
        now_min = _to_minutes(self.client.hotel_time)
        if now_min is not None and now_min >= self.blocked_until_min:
            log.info(f"[{self.client.hotel_time}] Notice window finished; unblocking rooms {sorted(self.blocked_rooms)}")
            self.blocked_rooms.clear()
            self.blocked_until_min = None

    def handle_notice(self, text: str, occurred: str):
        print("\n" + "=" * 72)
        print(f"🚨 HOTEL NOTICE [{occurred}]: {text}")
        print("=" * 72 + "\n")

        room_nums = [int(n) for n in re.findall(r"\b([1-4]0[1-5])\b", text)]
        if room_nums and any(w in text.lower() for w in ["empty", "clean", "moved", "inspector"]):
            log.info(f"Auto-handling notice for rooms: {room_nums}")
            self.blocked_rooms.update(room_nums)

            m_time = re.search(r"\bat\s+(\d{1,2}:\d{2})\b", text)
            if m_time:
                dl_min = _to_minutes(m_time.group(1))
                if dl_min is not None:
                    duration = 60 if "one hour" in text.lower() or "1 hour" in text.lower() else 60
                    self.blocked_until_min = dl_min + duration + 5

            self.sync_rooms()
            self.sync_bookings()
            for rnum in room_nums:
                r = self.rooms.get(rnum)
                if not r:
                    continue
                occupant = r.get("occupied_by")
                if occupant:
                    self.pending_notice_moves[rnum] = occupant
                elif not r.get("clean", False) and not r.get("cleaner_inside"):
                    if rnum not in self.pending_dirty_rooms:
                        self.pending_dirty_rooms.insert(0, rnum)

            self.process_notice_moves()

    def process_notice_moves(self):
        if not self.pending_notice_moves:
            return
        for rnum, occupant in list(self.pending_notice_moves.items()):
            r = self.rooms.get(rnum)
            if not r:
                self.pending_notice_moves.pop(rnum, None)
                continue
            live_occ = r.get("occupied_by")
            if not live_occ or live_occ != occupant:
                self.pending_notice_moves.pop(rnum, None)
                if not r.get("clean", False) and not r.get("cleaner_inside"):
                    if rnum not in self.pending_dirty_rooms:
                        self.pending_dirty_rooms.insert(0, rnum)
                continue

            b = self.bookings.get(occupant, {"booking_id": occupant, "room_type": r.get("type", "single")})
            new_room = self._find_best_room(b, extra_exclude=self.blocked_rooms)
            if new_room is not None:
                log.info(f"Moving guest {occupant} from notice room {rnum} -> {new_room}")
                res = self.client.assign(occupant, new_room)
                if res is not None:
                    b["room"] = new_room
                    self.rooms[new_room]["occupied_by"] = occupant
                    self.rooms[rnum]["occupied_by"] = None
                    self.rooms[rnum]["clean"] = False
                    self.pending_notice_moves.pop(rnum, None)
                    if rnum not in self.pending_dirty_rooms:
                        self.pending_dirty_rooms.insert(0, rnum)
            else:
                log.warning(f"Waiting for a free room to move {occupant} out of notice room {rnum}...")

    def handle_event(self, ev: dict):
        etype = ev.get("type")
        data = ev.get("data", {})
        occurred = ev.get("occurred_at", self.client.hotel_time)
        log.info(f"EVENT [{occurred}] {etype}: {json.dumps(data)}")

        if etype == "notice":
            self.handle_notice(data.get("text", str(data)), occurred)
            return

        if etype == "booking.created":
            bid = data.get("booking_id")
            if bid:
                self.bookings[bid] = {**self.bookings.get(bid, {}), **data, "status": data.get("status", "expected")}

        elif etype == "booking.changed":
            bid = data.get("booking_id")
            if bid:
                self.bookings.setdefault(bid, {}).update(data)

        elif etype == "booking.cancelled":
            bid = data.get("booking_id")
            if bid and bid in self.bookings:
                self.bookings[bid]["status"] = "cancelled"
            if bid in self.arrived_unassigned:
                self.arrived_unassigned.remove(bid)
            self.wait_attempts.pop(bid, None)

        elif etype == "guest.arrived":
            bid = data.get("booking_id")
            if bid:
                self.bookings.setdefault(bid, {})["status"] = "arrived"
                if not self.bookings[bid].get("room"):
                    if bid not in self.arrived_unassigned:
                        self.arrived_unassigned.append(bid)
                if "room_type" not in self.bookings[bid]:
                    self.sync_bookings()
                self.sync_rooms()
                self.process_notice_moves()
                self.assign_arriving_guests()

        elif etype == "guest.checked_out":
            bid = data.get("booking_id")
            room = data.get("room")
            if bid and bid in self.bookings:
                self.bookings[bid]["status"] = "checked_out"
            if room is not None:
                rnum = int(room)
                if rnum in self.rooms and not self.rooms[rnum].get("occupied_by"):
                    self.rooms[rnum]["clean"] = False
                if rnum not in self.pending_dirty_rooms:
                    self.pending_dirty_rooms.insert(0, rnum)

        elif etype == "cleaning.finished":
            room = data.get("room")
            if room is not None:
                rnum = int(room)
                if rnum in self.rooms:
                    self.rooms[rnum]["clean"] = True
                    self.rooms[rnum]["cleaner_inside"] = False
                if rnum in self.pending_dirty_rooms:
                    self.pending_dirty_rooms.remove(rnum)
                self.active_cleaners = max(0, self.active_cleaners - 1)
                self.process_notice_moves()

        elif etype == "repair.finished":
            room = data.get("room")
            if room is not None and int(room) == self.repair_in_progress_room:
                self.repair_in_progress_room = None

        elif etype == "message.received":
            mid = data.get("message_id")
            bid = data.get("booking_id")
            text = data.get("text", "")
            if mid and mid not in self.replied_messages:
                topics, escalate, needs_repair, reply_text = classify_message(text)
                resp = self.client.reply(mid, reply_text, topics, escalate)
                if resp is not None:
                    self.replied_messages.add(mid)
                if needs_repair and bid and bid in self.bookings:
                    room = self.bookings[bid].get("room")
                    if room is not None:
                        rnum = int(room)
                        if rnum != self.repair_in_progress_room and rnum not in self.repair_queue:
                            self.repair_queue.append(rnum)

    def _find_best_room(self, booking: dict, extra_exclude=None) -> Optional[int]:
        req_type = (booking.get("room_type") or "single").lower()
        req_size = ROOM_SIZE.get(req_type, 1)
        if int(booking.get("children") or 0) > 0:
            req_size = max(req_size, 3)

        step_free = bool(booking.get("step_free"))
        comment_rules = parse_comment_constraints(booking.get("comment", ""), req_size)
        if comment_rules["step_free"]:
            step_free = True
        req_size = max(req_size, comment_rules["min_size"])

        taken_rooms = set(self.blocked_rooms)
        if extra_exclude:
            taken_rooms.update(extra_exclude)
        for other_id, ob in self.bookings.items():
            if other_id == booking.get("booking_id"):
                continue
            if ob.get("status") in ("cancelled", "checked_out"):
                continue
            if ob.get("room"):
                taken_rooms.add(int(ob["room"]))

        candidates = []
        for rnum, r in self.rooms.items():
            if r.get("occupied_by"):
                continue
            if not r.get("clean", False):
                continue
            if r.get("cleaner_inside"):
                continue
            if rnum in taken_rooms:
                continue

            floor = int(r.get("floor", rnum // 100))
            rtype = (r.get("type") or "single").lower()
            rsize = ROOM_SIZE.get(rtype, 1)

            if rsize < req_size:
                continue
            if step_free and floor != 1:
                continue
            if comment_rules["exact_floor"] and floor != comment_rules["exact_floor"]:
                continue
            if comment_rules["min_floor"] and floor < comment_rules["min_floor"]:
                continue
            if comment_rules["max_floor"] and floor > comment_rules["max_floor"]:
                continue

            score = (rsize - req_size) * 10
            # Protect floor-1 rooms for step_free guests whenever possible
            if not step_free and floor == 1:
                score += 50
            if comment_rules["prefer_quiet"]:
                score -= floor
            candidates.append((score, rnum))

        if not candidates:
            return None
        candidates.sort()
        return candidates[0][1]

    def assign_arriving_guests(self):
        for bid in list(self.arrived_unassigned):
            b = self.bookings.get(bid)
            if not b or b.get("status") in ("cancelled", "checked_out") or b.get("room"):
                self.arrived_unassigned.remove(bid)
                self.wait_attempts.pop(bid, None)
                continue

            missing_meta = "room_type" not in b
            if missing_meta:
                attempts = self.wait_attempts.get(bid, 0)
                if attempts < 2:
                    self.wait_attempts[bid] = attempts + 1
                    self.sync_bookings()
                    b = self.bookings.get(bid)
                    if not b or "room_type" not in b:
                        log.warning(f"Waiting for booking details ({attempts + 1}/2) for {bid}...")
                        continue
                else:
                    log.warning(f"Booking details unavailable for {bid}; falling back by room size first.")
                    b = {**b, "room_type": "family", "step_free": True}

            room_num = self._find_best_room(b)
            if room_num is None and missing_meta:
                for fb_type in ("family", "double", "single"):
                    for fb_step_free in (True, False):
                        room_num = self._find_best_room(
                            {**b, "room_type": fb_type, "step_free": fb_step_free}
                        )
                        if room_num is not None:
                            break
                    if room_num is not None:
                        break

            if room_num is not None:
                res = self.client.assign(bid, room_num)
                if res is not None:
                    self.bookings.setdefault(bid, {})["room"] = room_num
                    self.rooms[room_num]["occupied_by"] = bid
                    self.arrived_unassigned.remove(bid)
                    self.wait_attempts.pop(bid, None)

    def dispatch_cleaners(self):
        if not self.pending_dirty_rooms or self.active_cleaners >= 2:
            return
        self.sync_rooms()

        def clean_priority(rnum: int):
            r = self.rooms.get(rnum, {})
            is_notice = 0 if rnum in self.blocked_rooms else 1
            is_floor1 = 0 if int(r.get("floor", rnum // 100)) == 1 else 1
            size_rank = -ROOM_SIZE.get((r.get("type") or "single").lower(), 1)
            return (is_notice, is_floor1, size_rank, rnum)

        self.pending_dirty_rooms.sort(key=clean_priority)

        for rnum in list(self.pending_dirty_rooms):
            if self.active_cleaners >= 2:
                break
            r = self.rooms.get(rnum)
            if not r or r.get("clean", False) or r.get("cleaner_inside"):
                self.pending_dirty_rooms.remove(rnum)
                continue
            if r.get("occupied_by"):
                log.warning(f"Skipping CLEAN room={rnum} because live occupied_by={r.get('occupied_by')}")
                self.pending_dirty_rooms.remove(rnum)
                continue
            res = self.client.clean(rnum)
            if res is not None:
                r["cleaner_inside"] = True
                self.active_cleaners += 1
                self.pending_dirty_rooms.remove(rnum)

    def dispatch_repairs(self):
        if self.repair_in_progress_room is None and self.repair_queue:
            rnum = self.repair_queue.pop(0)
            res = self.client.repair(rnum)
            if res is not None:
                self.repair_in_progress_room = rnum

    def run(self):
        log.info("Starting Azzurro Hotel Agent (v6.2 - final run ready)...")
        self.sync_rooms()
        self.sync_bookings()

        while True:
            status = self.client.get_status()
            if status and status.get("finished"):
                log.info("Hotel day has finished! Exiting cleanly.")
                break

            self._maybe_unblock_notice_rooms()
            self.poll_events()

            now = time.time()
            if now - self.last_room_sync > 8:
                self.sync_rooms()
            if now - self.last_booking_sync > 45:
                self.sync_bookings()

            self.process_notice_moves()
            self.assign_arriving_guests()
            self.dispatch_cleaners()
            self.dispatch_repairs()

            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    if not API_KEY:
        raise SystemExit("Please set the HOTEL_API_KEY environment variable.")
    client = HotelClient(BASE_URL, API_KEY)
    agent = HotelAgent(client)
    agent.run()