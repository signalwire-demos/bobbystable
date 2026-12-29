"""
═══════════════════════════════════════════════════════════════════════════════
Bobby's Table - Restaurant Reservation System
═══════════════════════════════════════════════════════════════════════════════

A SignalWire AI agent for making restaurant reservations via telephone,
with a web dashboard to view current reservations.

Features:
- Multi-context conversation flow for guided reservation process
- In-memory reservation storage with availability tracking
- Time slot management (5 parties max per hour slot)
- Web API for viewing reservations grouped by date
- Real-time updates to frontend via user events

Usage:
    python app.py                    # Run locally
    gunicorn app:app ...            # Run in production (see Procfile)

Environment Variables (see .env.example):
    SIGNALWIRE_SPACE_NAME           # Required: Your SignalWire space
    SIGNALWIRE_PROJECT_ID           # Required: Your project ID
    SIGNALWIRE_TOKEN                # Required: Your API token
    SWML_PROXY_URL_BASE or APP_URL  # Auto-detected on Dokku/Heroku, set for local

═══════════════════════════════════════════════════════════════════════════════
"""

import os
import time
import logging
import threading
import warnings
import json
import random
import re
from datetime import datetime, date as _date, timedelta
from pathlib import Path
from dotenv import load_dotenv

# ─────────────────────────────────────────────────────────────────────────────
# SignalWire Agents SDK imports
# ─────────────────────────────────────────────────────────────────────────────
from signalwire import AgentBase, AgentServer
from signalwire.core.function_result import SwaigFunctionResult
from signalwire.rest import RestClient
from fastapi.responses import JSONResponse


def spoken_result(response):
    """A tool result after which the model must answer in words.

    Without it the model may call another function straight after a result,
    and some models chain on with nobody speaking: record a name, then a
    party size and a date the guest never gave. back_to_back_functions(False)
    sends the next request with tool_choice "none", so every result is
    followed by speech and the next function waits for the guest.
    """
    return SwaigFunctionResult(response).back_to_back_functions(False)

# Load environment variables from .env file (for local development)
load_dotenv()

# ─────────────────────────────────────────────────────────────────────────────
# Logging Configuration
# ─────────────────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Global State
# ─────────────────────────────────────────────────────────────────────────────
# This dict stores the SWML handler info after registration on startup.
# It's used by the /get_token endpoint to provide the call address to clients.
swml_handler_info = {
    "id": None,           # Handler resource ID
    "address_id": None,   # Address resource ID (used to scope tokens)
    "address": None       # The SIP address clients dial to reach the agent
}
# Reason the last handler-setup attempt didn't complete (surfaced via /get_token)
swml_setup_error = None
# Serializes the lazy /get_token re-registration so workers don't race
_swml_setup_lock = threading.Lock()

# ─────────────────────────────────────────────────────────────────────────────
# Reservation Data Structures (In-Memory)
# ─────────────────────────────────────────────────────────────────────────────
# Stores all reservations keyed by reservation ID
RESERVATIONS = {}

# Tracks availability per date and time slot
AVAILABILITY = {}

# Configuration
TIME_SLOTS = ["17:00", "18:00", "19:00", "20:00", "21:00"]  # 5pm-9pm
MAX_PER_SLOT = 5  # Maximum reservations per time slot
MAX_PARTY_SIZE = 20
MAX_DAYS_AHEAD = 365

# What each required field is called and how to ask for it, in the order
# they are collected.
REQUIRED_FIELDS = [
    ("name", "May I have the name for the reservation?"),
    ("party_size", "How many guests will be joining you?"),
    ("date", "What date would you like to dine with us?"),
    ("time", "What time would you like? We seat at 5, 6, 7, 8 and 9 PM."),
    ("phone", "May I have a phone number for the reservation, including the area code?"),
]

_NUMBER_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}


def latest_turns(raw_data):
    """(guest's latest turn, the agent's turn just before it), lowercased,
    from the transcript sent with swaig_post_conversation. None without one."""
    log = (raw_data or {}).get("call_log") or []
    caller = before = None
    for entry in reversed(log):
        role, content = entry.get("role"), entry.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if caller is None:
            if role == "user":
                caller = content.lower()
            continue
        if role == "assistant":
            before = content.lower()
            break
    return None if caller is None else (caller, before or "")


def guest_said(pattern, raw_data):
    """Whether the guest's latest turn matches `pattern`. True when there is
    no transcript to check, so the check never blocks for lack of data."""
    turns = latest_turns(raw_data)
    return True if turns is None else bool(re.search(pattern, turns[0]))


def first_missing(pending):
    """The first required field not filled in yet, with its question."""
    for field, question in REQUIRED_FIELDS:
        if not pending.get(field):
            return field, question
    return None, None


def spoken_date(iso):
    """2026-12-28 -> "Monday, December 28"; anything else unchanged."""
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
    except (TypeError, ValueError):
        return iso
    return f"{d:%A}, {d:%B} {d.day}"


def spoken_time(slot):
    """19:00 -> "7 PM"."""
    try:
        h = int(slot.split(":")[0])
    except (AttributeError, ValueError):
        return slot
    return f"{h - 12 if h > 12 else h} {'PM' if h >= 12 else 'AM'}"


def spoken_phone(e164):
    """+15551234567 -> "5 5 5, 1 2 3, 4 5 6 7"."""
    d = re.sub(r"\D", "", e164 or "")[-10:]
    if len(d) != 10:
        return e164
    return ", ".join(" ".join(part) for part in (d[:3], d[3:6], d[6:]))


def normalize_phone(raw):
    """A US number as +1 and ten digits, or None when it isn't one (the
    guest said seven digits, for example)."""
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return "+1" + d if len(d) == 10 else None


def date_problem(iso):
    """Why a reservation date can't be used, or None when it can."""
    try:
        d = datetime.strptime(iso, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return "I didn't catch the date. What day would you like to come in?"
    today = _date.today()
    if d < today - timedelta(days=1):   # a day's slack for time zones
        return f"{spoken_date(iso)} has already passed. What date would you like instead?"
    if d > today + timedelta(days=MAX_DAYS_AHEAD):
        return "We take reservations up to a year ahead. What date would you like?"
    return None


def slot_in_words(raw_data):
    """The one slot the guest's latest turn names as a time ("at seven",
    "seven PM", "7 o'clock"), or None. "For seven people" is not a time."""
    turns = latest_turns(raw_data)
    if turns is None or re.search(r"\b(or|either|maybe)\b", turns[0]) or off_hour_said(raw_data):
        return None   # "at 6 or 7" hasn't chosen yet; "seven thirty" isn't a slot
    found = set()
    for slot in TIME_SLOTS:
        h = int(slot.split(":")[0]) - 12
        word = [k for k, v in _NUMBER_WORDS.items() if v == h][0]
        n = r"(?:%d|%s)" % (h, word)
        if re.search(r"\bat %s\b|\b%s(?::00)? ?(?:p\.?m\.?|pm|o'?clock)\b" % (n, n), turns[0]):
            found.add(slot)
    return found.pop() if len(found) == 1 else None


_MINUTES = r"(?:thirty|fifteen|forty[- ]?five|forty|twenty|ten|45|30|15|:\d\d)"


def off_hour_said(raw_data):
    """The hour, when the guest asked for a time that isn't on the hour
    ("seven thirty", "7:30", "half past seven"), or None. Tables are only
    seated on the hour; "seven thirty" was booked as 7 PM without a word."""
    turns = latest_turns(raw_data)
    if turns is None:
        return None
    for h in range(5, 10):
        word = [k for k, v in _NUMBER_WORDS.items() if v == h][0]
        n = r"(?:%d|%s)" % (h, word)
        if re.search(r"\b%s ?%s\b|\bhalf past %s\b|\bquarter (?:past|to|after) %s\b"
                     % (n, _MINUTES.replace(":\\d\\d", ":(?!00)\\d\\d"), n, n), turns[0]) \
                and not re.search(r"\b%s:00\b" % h, turns[0]):
            return h
    return None


def on_the_hour(h):
    """What to say when the guest asked for a time between two slots."""
    near = [f"{x} PM" for x in (h, h + 1) if f"{x + 12}:00" in TIME_SLOTS]
    return ("We seat on the hour, from 5 to 9 PM. Would "
            + " or ".join(near) + " work for you?")


def read_back(text):
    """Speak a read-back word for word with the say action and wait for the
    guest. The model reworded it ("+12179126229" for the spoken digits) when
    it was a response to retell. Chaining is set back to free here; the next
    spoken_result turns it off again."""
    return (SwaigFunctionResult(
                tool_result=f'Said to the guest, word for word: "{text}"',
                tool_prompt="Wait for the guest's answer. Do not repeat or reword it.")
            .back_to_back_functions("forever")
            .say(text)
            .wait_for_user(True))


def summary_text(pending):
    """The read-back of a complete pending reservation."""
    text = (f"Let me confirm your reservation: {pending['name']}, party of "
            f"{pending['party_size']}, on {spoken_date(pending['date'])} at "
            f"{spoken_time(pending['time'])}. Phone: {spoken_phone(pending['phone'])}.")
    if pending.get("special_requests"):
        text += f" Special requests: {pending['special_requests'].rstrip('.')}."
    return text + " Is this correct?"


def read_back_signature(pending):
    """What a read-back covered, so a later change makes it stale."""
    return json.dumps({k: pending.get(k) for k in
                       ("name", "party_size", "date", "time", "phone", "special_requests")},
                      sort_keys=True)


def reservation_read_back(pending, global_data):
    """Read the reservation back word for word and remember exactly what was
    read, for confirm_reservation's check."""
    global_data["read_back_of"] = read_back_signature(pending)
    return (read_back(summary_text(pending))
            .update_global_data(global_data)
            .swml_change_context("confirmation"))


# A plain yes to the read-back, and not "yes, but make it eight".
_YES = r"\b(yes|yeah|yep|yup|ya|sure|correct|right|perfect|good|great|fine|ok|okay|uh-huh|mhm|that works|sounds good|looks good|that's it|confirm|book it|do it|go ahead)\b"
_NOT_YET = r"\b(no|nope|not|wrong|change|actually|but|wait|instead|make it|different|hold on|hang on|except)\b"


def guest_confirmed(raw_data):
    """Whether the guest's latest turn is a plain yes."""
    turns = latest_turns(raw_data)
    if turns is None:
        return True
    return bool(re.search(_YES, turns[0])) and not re.search(_NOT_YET, turns[0])


def reread_if_complete(pending, global_data):
    """After a change once everything has been collected (special requests
    reached), read the whole reservation back again for a fresh yes, instead
    of asking the next question in the collection order."""
    if "special_requests" in pending and first_missing(pending)[0] is None:
        return reservation_read_back(pending, global_data)
    return None


def said_slot(slot, raw_data):
    """Whether the guest's latest turn names this slot's hour ("seven",
    "7 PM", "19:00"). True when there is no transcript."""
    h = int(slot.split(":")[0])
    words = {str(h), str(h - 12), [k for k, v in _NUMBER_WORDS.items() if v == h - 12][0]}
    return guest_said(r"\b(%s)\b" % "|".join(sorted(words, key=len, reverse=True)), raw_data)


def generate_confirmation_number():
    """Generate a unique 6-digit confirmation number."""
    return str(random.randint(100000, 999999))


def say_digits(number_str: str) -> str:
    """Convert a number string to spoken words for TTS.

    Example: "123456" -> "one two three four five six"
    """
    digit_words = {
        '0': 'zero', '1': 'one', '2': 'two', '3': 'three', '4': 'four',
        '5': 'five', '6': 'six', '7': 'seven', '8': 'eight', '9': 'nine'
    }
    return ' '.join(digit_words.get(d, d) for d in number_str)


def get_slot_availability(date: str, time_slot: str) -> dict:
    """Check availability for a specific date and time slot."""
    if date not in AVAILABILITY:
        AVAILABILITY[date] = {
            slot: {"max": MAX_PER_SLOT, "booked": 0, "reservation_ids": []}
            for slot in TIME_SLOTS
        }

    slot = AVAILABILITY[date].get(time_slot)
    if not slot:
        return {"available": False, "remaining": 0, "reason": "Invalid time slot"}

    remaining = slot["max"] - slot["booked"]
    return {
        "available": remaining > 0,
        "remaining": remaining,
        "reason": None if remaining > 0 else "Time slot is fully booked"
    }


def book_slot(date: str, time_slot: str, reservation_id: str) -> bool:
    """Book a time slot for a reservation."""
    avail = get_slot_availability(date, time_slot)
    if not avail["available"]:
        return False

    AVAILABILITY[date][time_slot]["booked"] += 1
    AVAILABILITY[date][time_slot]["reservation_ids"].append(reservation_id)
    return True


def release_slot(date: str, time_slot: str, reservation_id: str):
    """Release a booked time slot."""
    if date in AVAILABILITY and time_slot in AVAILABILITY[date]:
        slot = AVAILABILITY[date][time_slot]
        if reservation_id in slot["reservation_ids"]:
            slot["reservation_ids"].remove(reservation_id)
            slot["booked"] = max(0, slot["booked"] - 1)

# Server configuration
HOST = "0.0.0.0"
PORT = int(os.environ.get('PORT', 5000))


# ═══════════════════════════════════════════════════════════════════════════════
# SWML Handler Registration Functions
# ═══════════════════════════════════════════════════════════════════════════════
# These functions handle automatic registration of your agent with SignalWire
# so that incoming calls are routed to your SWML endpoint.
#
# URL Detection:
# - On Dokku/Heroku: APP_URL is set automatically by the platform
# - For local dev: Set SWML_PROXY_URL_BASE to your ngrok/tunnel URL
# - The SDK's get_full_url() also auto-detects from X-Forwarded headers at runtime

def get_signalwire_host():
    """
    Get the full SignalWire API host from the space name.

    The space name can be provided as either:
    - Just the space: "myspace" -> "myspace.signalwire.com"
    - Full domain: "myspace.signalwire.com" -> used as-is
    """
    space = os.getenv("SIGNALWIRE_SPACE_NAME", "")
    if not space:
        return None
    if "." in space:
        return space
    return f"{space}.signalwire.com"


def find_resource_address(addresses, agent_name):
    """
    Find the resource address matching /public/{agent_name} from a list of addresses.

    When phone numbers are attached to a handler, multiple addresses exist.
    We want the resource address (e.g., /public/bobbystable) not the phone number address.
    """
    expected_address = f"/public/{agent_name}"

    # First, try to find exact match for /public/{agent_name}
    for addr in addresses:
        audio_channel = addr.get("channels", {}).get("audio", "")
        if audio_channel == expected_address:
            return addr

    # Fallback: find any address that looks like a SIP address (not a phone number)
    for addr in addresses:
        audio_channel = addr.get("channels", {}).get("audio", "")
        # SIP addresses start with /public/ and don't contain phone number patterns
        if audio_channel.startswith("/public/") and not any(c.isdigit() for c in audio_channel.split("/")[-1][:3]):
            return addr

    # Last resort: return first address
    return addresses[0] if addresses else None


def build_rest_client():
    """Construct a RestClient from env, or None if credentials are incomplete.

    RestClient() with no args reads SIGNALWIRE_API_TOKEN / SIGNALWIRE_SPACE, which
    do NOT match this demo's SIGNALWIRE_TOKEN / SIGNALWIRE_SPACE_NAME convention --
    so always pass project/token/host explicitly.
    """
    sw_host = get_signalwire_host()
    project = os.getenv("SIGNALWIRE_PROJECT_ID", "")
    token = os.getenv("SIGNALWIRE_TOKEN", "")
    if not all([sw_host, project, token]):
        return None
    return RestClient(project=project, token=token, host=sw_host)


def find_existing_handler(client, agent_name):
    """
    Find an existing SWML handler by name via the SDK RestClient.

    This prevents creating duplicate handlers on each deployment.
    We search by agent name rather than URL because the URL may change
    (e.g., different basic auth credentials).

    Args:
        client: A RestClient instance
        agent_name: The name to search for

    Returns:
        Dict with handler info if found, None otherwise
    """
    try:
        # swml_webhooks == External SWML Handler; response shape matches the
        # legacy REST endpoint 1:1.
        handlers = client.fabric.swml_webhooks.list().get("data", [])

        for handler in handlers:
            # The name is nested in the swml_webhook object
            swml_webhook = handler.get("swml_webhook", {})
            handler_name = swml_webhook.get("name") or handler.get("display_name")

            # Check if this handler matches our agent name
            if handler_name == agent_name:
                handler_id = handler.get("id")
                handler_url = swml_webhook.get("primary_request_url", "")

                # Get the address for this handler (needed for token scoping)
                addresses = client.fabric.swml_webhooks.list_addresses(handler_id).get("data", [])
                resource_addr = find_resource_address(addresses, agent_name)
                if resource_addr:
                    return {
                        "id": handler_id,
                        "name": handler_name,
                        "url": handler_url,
                        "address_id": resource_addr["id"],
                        "address": resource_addr["channels"]["audio"]
                    }
    except Exception as e:
        logger.error(f"Error finding existing handler: {e}")
    return None


def setup_swml_handler():
    """
    Set up SWML handler on startup.

    This function:
    1. Checks if a handler with our agent name already exists
    2. If yes: Updates the URL (in case credentials changed)
    3. If no: Creates a new handler
    4. Stores the handler info globally for use by /get_token

    The SWML URL includes basic auth credentials embedded in it so that
    SignalWire can authenticate when calling back to our endpoint.

    URL Priority:
    1. SWML_PROXY_URL_BASE (if set explicitly)
    2. APP_URL (auto-set by Dokku/Heroku)
    """
    global swml_setup_error

    # Get configuration from environment
    agent_name = os.getenv("AGENT_NAME", "bobbystable")

    # URL priority: SWML_PROXY_URL_BASE > APP_URL (auto-set by Dokku/Heroku)
    proxy_url = os.getenv("SWML_PROXY_URL_BASE", os.getenv("APP_URL", ""))
    auth_user = os.getenv("SWML_BASIC_AUTH_USER", "signalwire")
    auth_pass = os.getenv("SWML_BASIC_AUTH_PASSWORD", "")

    client = build_rest_client()
    if client is None:
        swml_setup_error = "SignalWire credentials not configured"
        logger.warning(f"{swml_setup_error} - skipping SWML handler setup")
        return

    if not proxy_url:
        swml_setup_error = "SWML_PROXY_URL_BASE/APP_URL not set"
        logger.warning(f"{swml_setup_error} - skipping SWML handler setup")
        return

    # Build SWML URL with basic auth credentials embedded
    # Format: https://user:pass@example.com/bobbystable. The path is the agent's
    # route, not AGENT_NAME: a preview names its handler bobbystable-pr-N but
    # still serves the agent at /bobbystable.
    if auth_user and auth_pass and "://" in proxy_url:
        scheme, rest = proxy_url.split("://", 1)
        swml_url = f"{scheme}://{auth_user}:{auth_pass}@{rest}/bobbystable"
    else:
        swml_url = f"{proxy_url}/bobbystable"

    # Look for an existing handler by name
    existing = find_existing_handler(client, agent_name)

    if existing:
        # Handler exists - update the URL (credentials may have changed)
        swml_handler_info["id"] = existing["id"]
        swml_handler_info["address_id"] = existing["address_id"]
        swml_handler_info["address"] = existing["address"]

        try:
            client.fabric.swml_webhooks.update(
                existing["id"],
                primary_request_url=swml_url,
                primary_request_method="POST"
            )
            logger.info(f"Updated SWML handler: {existing['name']}")
        except Exception as e:
            logger.error(f"Failed to update handler URL: {e}")

        logger.info(f"Call address: {existing['address']}")
        swml_setup_error = None
        return

    # Create a new external SWML handler
    try:
        with warnings.catch_warnings():
            # create() emits a DeprecationWarning steering phone-number setups
            # toward phone_numbers.set_swml_webhook; a standalone dialable handler
            # (guest tokens dial its /public/{name} address) is intentional here.
            warnings.simplefilter("ignore", DeprecationWarning)
            handler = client.fabric.swml_webhooks.create(
                name=agent_name,
                used_for="calling",
                primary_request_url=swml_url,
                primary_request_method="POST"
            )
        handler_id = handler.get("id")
        swml_handler_info["id"] = handler_id

        # Get the address for this handler
        addresses = client.fabric.swml_webhooks.list_addresses(handler_id).get("data", [])
        resource_addr = find_resource_address(addresses, agent_name)
        if resource_addr:
            swml_handler_info["address_id"] = resource_addr["id"]
            swml_handler_info["address"] = resource_addr["channels"]["audio"]
            logger.info(f"Created SWML handler '{agent_name}' with address: {swml_handler_info.get('address')}")
            swml_setup_error = None
        else:
            swml_setup_error = "No address found for created handler"
            logger.error(swml_setup_error)
    except Exception as e:
        swml_setup_error = f"Failed to create SWML handler: {e}"
        logger.error(swml_setup_error)
        # Retry finding existing handler (another worker may have just created it)
        time.sleep(0.5)
        existing = find_existing_handler(client, agent_name)
        if existing:
            swml_handler_info["id"] = existing["id"]
            swml_handler_info["address_id"] = existing["address_id"]
            swml_handler_info["address"] = existing["address"]
            logger.info(f"Found existing SWML handler after retry: {existing['name']}")
            logger.info(f"Call address: {existing['address']}")
            swml_setup_error = None


# ═══════════════════════════════════════════════════════════════════════════════
# Agent Definition
# ═══════════════════════════════════════════════════════════════════════════════
# The agent class defines the AI personality, conversation flow, and tools (SWAIG
# functions) that the agent can use.

class ReservationAgent(AgentBase):
    """
    Bobby's Table - Restaurant Reservation Agent.

    This agent uses a multi-context workflow to guide callers through
    making, modifying, or canceling reservations.
    """

    def __init__(self):
        """Initialize the agent with name and route."""
        super().__init__(
            name="Bobby's Table",
            route="/bobbystable"
        )

        # Pinned so every demo in the fleet answers on the same model.
        # Unset would mean the platform chooses, which can differ per call.
        self.set_params({
            "ai_model": "gpt-6-luna",
            # The transcript on every tool request, so handlers can check
            # what the guest actually said (cancelling, the time they chose).
            "swaig_post_conversation": True,
        })

        self._setup_prompts()
        self._setup_contexts()
        self._setup_functions()

    def _setup_prompts(self):
        """Configure the agent's personality."""
        self.prompt_add_section(
            "Role",
            "You are the host at Bobby's Table, an upscale restaurant. "
            "You help guests make, modify, or cancel reservations. "
            "Be warm, professional, and welcoming."
        )

        self.prompt_add_section(
            "Reservation Flow",
            "When collecting a new reservation, gather info in this order: "
            "1) Name, 2) Party size, 3) Date (convert 'tomorrow' etc to YYYY-MM-DD), "
            "4) Time slot, 5) Phone number, 6) Special requests. "
            "Call each function once the guest has given you that piece of info; "
            "if they haven't, ask for it and wait for their answer. "
            "After special requests, the system will show confirmation."
        )

        self.prompt_add_section(
            "Guidelines",
            bullets=[
                "Always confirm reservation details before finalizing",
                "Suggest alternative times if requested slot is full",
                "Convert natural language dates to YYYY-MM-DD format"
            ]
        )

        self.prompt_add_section(
            "Time Slots",
            f"Available time slots are: {', '.join(TIME_SLOTS)} (5 PM to 9 PM). "
            f"Maximum party size is {MAX_PARTY_SIZE}."
        )

    def _setup_contexts(self):
        """Define multi-context workflow for reservation process."""
        contexts = self.define_contexts()

        # ─────────────────────────────────────────────────────────────────────
        # Greeting Context - Entry point
        # ─────────────────────────────────────────────────────────────────────
        greeting = contexts.add_context("greeting")
        # The step's own functions move the call on, so valid_steps is empty:
        # no next_step tool for the model to wander with. This step's tools
        # used to sit on a second step that only the model's next_step could
        # reach, which left this one with every function registered.
        greeting.add_step("welcome") \
            .set_text(
                "Welcome to Bobby's Table! I can help you make a new reservation "
                "or look up an existing one. What would you like to do? "
                "Call start_new_reservation or lookup_reservation once the guest "
                "has said which they want."
            ) \
            .set_step_criteria("Customer indicates their intent") \
            .set_functions(["start_new_reservation", "lookup_reservation"]) \
            .set_valid_steps([])

        # ─────────────────────────────────────────────────────────────────────
        # New Reservation Context - Collect all reservation details
        # Single step with ALL collection functions - AI decides which to call
        # ─────────────────────────────────────────────────────────────────────
        new_res = contexts.add_context("new_reservation")
        new_res.add_step("collect") \
            .set_text("Let's get your reservation details.") \
            .set_step_criteria("All reservation details have been collected") \
            .set_functions([
                "set_reservation_name",
                "set_party_size",
                "set_reservation_date",
                "set_reservation_time",
                "set_phone_number",
                "set_special_requests",
                "check_availability",
                "cancel_flow"
            ]) \
            .set_valid_steps([])

        # ─────────────────────────────────────────────────────────────────────
        # Confirmation Context - Review and confirm
        # ─────────────────────────────────────────────────────────────────────
        confirm = contexts.add_context("confirmation")
        confirm.add_step("confirm") \
            .set_text(
                "Please review your reservation details. Call confirm_reservation "
                "only after the guest says yes to the details you read back. "
                "If they want to change something, call the matching set_ function."
            ) \
            .set_functions(["confirm_reservation", "set_reservation_name", "set_party_size",
                            "set_reservation_date", "set_reservation_time", "set_phone_number",
                            "set_special_requests", "check_availability", "cancel_flow"]) \
            .set_valid_steps([])

        # ─────────────────────────────────────────────────────────────────────
        # Manage Context - Lookup, modify, or cancel existing reservations
        # ─────────────────────────────────────────────────────────────────────
        manage = contexts.add_context("manage")
        manage.add_step("found") \
            .set_text(
                "I found your reservation. Would you like to modify or cancel it? "
                "Change or cancel it only when the guest has asked you to."
            ) \
            .set_functions(["modify_reservation", "cancel_existing_reservation",
                            "lookup_reservation", "cancel_flow"]) \
            .set_valid_steps([])

    def _setup_functions(self):
        """Define SWAIG functions for reservation workflow."""

        # ─────────────────────────────────────────────────────────────────────
        # Start New Reservation
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="start_new_reservation",
            description="Start making a new reservation. Use when customer wants to book a table. After this, collect: name, party size, date, time, phone, then special requests."
        )
        def start_new_reservation(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            return (
                spoken_result("Wonderful! Let's get you a table. May I have the name for the reservation?")
                .swml_change_context("new_reservation")
                .update_global_data({"pending_reservation": {}})
            )

        # ─────────────────────────────────────────────────────────────────────
        # Set Reservation Name
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="set_reservation_name",
            description="Record the guest's name for the reservation. After setting name, ask for party size.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The name for the reservation"
                    }
                },
                "required": ["name"]
            }
        )
        def set_reservation_name(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            name = args.get("name", "")
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation", {})

            # The model sometimes fills a name the guest never gave ("Guest").
            words = [w for w in re.findall(r"[a-z']+", name.lower()) if len(w) > 1]
            if not words or not guest_said(r"\b(%s)\b" % "|".join(map(re.escape, words)), raw_data):
                return spoken_result("May I have the name for the reservation?")

            pending["name"] = name
            global_data["pending_reservation"] = pending
            again = reread_if_complete(pending, global_data)
            if again:
                return again

            return (
                spoken_result(f"Thank you, {name}. How many guests will be joining us?")
                .update_global_data(global_data)
            )

        # ─────────────────────────────────────────────────────────────────────
        # Set Party Size
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="set_party_size",
            description="Record the number of guests for the reservation. After setting party size, ask for date.",
            parameters={
                "type": "object",
                "properties": {
                    "party_size": {
                        "type": "integer",
                        "description": "Number of guests",
                        "minimum": 1,
                        "maximum": MAX_PARTY_SIZE
                    }
                },
                "required": ["party_size"]
            }
        )
        def set_party_size(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            party_size = args.get("party_size", 2)
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation", {})

            if party_size > MAX_PARTY_SIZE:
                return spoken_result(
                    f"I'm sorry, we can only accommodate parties up to {MAX_PARTY_SIZE}. "
                    "For larger groups, please call us directly."
                )

            pending["party_size"] = party_size
            global_data["pending_reservation"] = pending
            again = reread_if_complete(pending, global_data)
            if again:
                return again

            return (
                spoken_result(f"Party of {party_size}, got it. What date would you like to dine with us?")
                .update_global_data(global_data)
            )

        # ─────────────────────────────────────────────────────────────────────
        # Set Reservation Date
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="set_reservation_date",
            description="Record the date for the reservation. Convert natural language like 'tomorrow', 'next Friday', 'January 5th' to YYYY-MM-DD format before calling. After setting date, ask for time.",
            parameters={
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "The date in YYYY-MM-DD format (e.g., 2025-01-15). Convert 'tomorrow' to actual date."
                    },
                    "time": {
                        "type": "string",
                        "description": "Only if the guest gave a time in the same breath ('today at 7'): the slot in 24h format.",
                        "enum": TIME_SLOTS
                    }
                },
                "required": ["date"]
            }
        )
        def set_reservation_date(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            date = args.get("date", "")
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation", {})

            problem = date_problem(date)
            if problem:
                return spoken_result(problem)

            pending["date"] = date
            global_data["pending_reservation"] = pending

            h = off_hour_said(raw_data)
            if h:
                return spoken_result(on_the_hour(h)).update_global_data(global_data)

            # A new date after everything was collected: the time must still
            # be open that day, then read it all back.
            if pending.get("time") and not get_slot_availability(date, pending["time"])["available"]:
                pending.pop("time")
            again = reread_if_complete(pending, global_data)
            if again:
                return again

            # "Today at seven": record the time too, if the guest said it and
            # it's open, instead of asking for a time they already gave.
            slot = args.get("time") or slot_in_words(raw_data)
            if slot in TIME_SLOTS and said_slot(slot, raw_data) \
                    and get_slot_availability(date, slot)["available"]:
                pending["time"] = slot
                again = reread_if_complete(pending, global_data)
                if again:
                    return again
                return (
                    spoken_result(
                        f"{spoken_date(date)} at {spoken_time(slot)} is available. "
                        "May I have a phone number for the reservation, including the area code?")
                    .update_global_data(global_data)
                )

            # Check overall availability for the date
            available_slots = []
            for slot in TIME_SLOTS:
                avail = get_slot_availability(date, slot)
                if avail["available"]:
                    available_slots.append(slot)

            if not available_slots:
                return (
                    spoken_result(
                        f"I'm sorry, we're fully booked on {date}. Would you like to try a different date?"
                    )
                    .update_global_data(global_data)
                )

            slots_display = ", ".join(spoken_time(s) for s in available_slots)
            return (
                spoken_result(
                    f"We have availability on {spoken_date(date)}. "
                    f"Available times are: {slots_display}. What time would you prefer?"
                )
                .update_global_data(global_data)
            )

        # ─────────────────────────────────────────────────────────────────────
        # Set Reservation Time
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="set_reservation_time",
            description="Record the time slot for the reservation. Convert '7pm' to '19:00' format. After setting time, ask for phone number.",
            parameters={
                "type": "object",
                "properties": {
                    "time": {
                        "type": "string",
                        "description": "The time slot in 24h format: 17:00, 18:00, 19:00, 20:00, or 21:00",
                        "enum": TIME_SLOTS
                    }
                },
                "required": ["time"]
            }
        )
        def set_reservation_time(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            time_slot = args.get("time", "")
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation", {})
            date = pending.get("date", "")
            if not date:
                return spoken_result("What date would you like to dine with us?")

            h = off_hour_said(raw_data)
            if h:
                return spoken_result(on_the_hour(h))

            if time_slot not in TIME_SLOTS:
                return spoken_result(
                    f"I'm sorry, that's not a valid time slot. "
                    f"We have openings at: {', '.join(TIME_SLOTS)}."
                )

            avail = get_slot_availability(date, time_slot)
            if not avail["available"]:
                # Find alternative times
                alternatives = [s for s in TIME_SLOTS if get_slot_availability(date, s)["available"]]
                if alternatives:
                    return spoken_result(
                        f"I'm sorry, {time_slot} is fully booked. "
                        f"We have availability at: {', '.join(alternatives)}. Would you like one of those?"
                    )
                else:
                    return spoken_result(
                        f"I'm sorry, we're fully booked on {date}. Would you like to try a different date?"
                    )

            pending["time"] = time_slot
            global_data["pending_reservation"] = pending
            again = reread_if_complete(pending, global_data)
            if again:
                return again

            return (
                spoken_result(f"Great, {spoken_time(time_slot)} is available! "
                              "May I have a phone number for the reservation, including the area code?")
                .update_global_data(global_data)
            )

        # ─────────────────────────────────────────────────────────────────────
        # Set Phone Number
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="set_phone_number",
            description="Record the phone number for the reservation. After setting phone, ask about special requests.",
            parameters={
                "type": "object",
                "properties": {
                    "phone": {
                        "type": "string",
                        "description": "The phone number for the reservation in e.164 format"
                    }
                },
                "required": ["phone"]
            }
        )
        def set_phone_number(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation", {})

            # "8675309" was stored as +18675309: seven digits isn't a number
            # anyone can call back. Ask for the area code instead.
            phone = normalize_phone(args.get("phone", ""))
            if not phone:
                return spoken_result(
                    "Could I get the full ten-digit number, including the area code?")

            pending["phone"] = phone
            global_data["pending_reservation"] = pending
            again = reread_if_complete(pending, global_data)
            if again:
                return again

            return (
                spoken_result(
                    "Perfect! Any special requests or occasions we should know about? "
                    "For example, a birthday, anniversary, dietary restrictions, or seating preferences?"
                )
                .update_global_data(global_data)
            )

        # ─────────────────────────────────────────────────────────────────────
        # Set Special Requests
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="set_special_requests",
            description="Record any special requests for the reservation. Call this even if customer says 'none' or 'no'. This completes the collection and shows confirmation.",
            parameters={
                "type": "object",
                "properties": {
                    "requests": {
                        "type": "string",
                        "description": "Special requests or notes. Use empty string if none."
                    }
                },
                "required": []
            }
        )
        def set_special_requests(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            requests = args.get("requests", "")
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation", {})

            pending["special_requests"] = requests if requests else ""
            global_data["pending_reservation"] = pending

            # A missing field used to go to confirmation anyway ("on December
            # 28 at ."), where nothing can fill it in. Ask for it here.
            field, question = first_missing(pending)
            if field:
                return spoken_result(question).update_global_data(global_data)

            return reservation_read_back(pending, global_data)

        # ─────────────────────────────────────────────────────────────────────
        # Check Availability
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="check_availability",
            description="Check availability for a specific date and time.",
            parameters={
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "The date to check (YYYY-MM-DD)"
                    },
                    "time": {
                        "type": "string",
                        "description": "The time slot to check (optional)",
                        "enum": TIME_SLOTS
                    }
                },
                "required": ["date"]
            }
        )
        def check_availability(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            date = args.get("date", "")
            time_slot = args.get("time")
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation")

            if time_slot:
                avail = get_slot_availability(date, time_slot)
                # While booking, a guest answering "what time?" with "seven"
                # came through as a check, not set_reservation_time, and the
                # time was never recorded. If they named this time for the
                # date being booked, record it.
                h = off_hour_said(raw_data)
                if h and isinstance(pending, dict):
                    return spoken_result(on_the_hour(h))
                if (avail["available"] and isinstance(pending, dict) and pending.get("date") == date
                        and not pending.get("time") and said_slot(time_slot, raw_data)):
                    pending["time"] = time_slot
                    global_data["pending_reservation"] = pending
                    return (
                        spoken_result(
                            f"{spoken_time(time_slot)} on {spoken_date(date)} is available. "
                            "May I have a phone number for the reservation, including the area code?")
                        .update_global_data(global_data)
                    )
                if avail["available"]:
                    return spoken_result(
                        f"Yes, {spoken_time(time_slot)} on {spoken_date(date)} is available."
                    )
                else:
                    return spoken_result(
                        f"I'm sorry, {time_slot} on {date} is fully booked."
                    )
            else:
                available_slots = []
                for slot in TIME_SLOTS:
                    avail = get_slot_availability(date, slot)
                    if avail["available"]:
                        available_slots.append(f"{slot} ({avail['remaining']} spots)")

                if available_slots:
                    return spoken_result(
                        f"On {date}, we have availability at: {', '.join(available_slots)}."
                    )
                else:
                    return spoken_result(
                        f"I'm sorry, we're fully booked on {date}."
                    )

        # ─────────────────────────────────────────────────────────────────────
        # Confirm Reservation
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="confirm_reservation",
            description="Finalize and confirm the reservation.",
            # Confirming books the table. The read-back is spoken word for
            # word (say), and the platform's semantic gate didn't see it: a
            # gate here refused "Okay." three times after a read-back. So the
            # check is in the handler: the last read-back covered exactly
            # these details, and the guest's answer is a plain yes.
        )
        def confirm_reservation(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            pending = global_data.get("pending_reservation", {})

            # Validate required fields
            # Missing something: go back to collecting it. This step has no
            # tool that can fill it in, so staying here left the call stuck.
            field, question = first_missing(pending)
            if field:
                return spoken_result(question).swml_change_context("new_reservation")

            # Only a plain yes to a read-back of exactly these details.
            if global_data.get("read_back_of") != read_back_signature(pending):
                return reservation_read_back(pending, global_data)
            if not guest_confirmed(raw_data):
                return spoken_result(
                    "confirm_reservation was not run: the guest hasn't said yes to the read-back. "
                    "If they asked for a change, make it with the matching set_ function; "
                    "otherwise answer them and ask whether the details are correct.")

            # Check availability one more time
            avail = get_slot_availability(pending["date"], pending["time"])
            if not avail["available"]:
                pending.pop("time", None)
                global_data["pending_reservation"] = pending
                others = [spoken_time(t) for t in TIME_SLOTS
                          if get_slot_availability(pending["date"], t)["available"]]
                return (
                    spoken_result(
                        "I'm sorry, that time was just taken. "
                        + (f"We still have {', '.join(others)}. Which would you like?" if others
                           else "We're now full that day. Would you like a different date?"))
                    .update_global_data(global_data)
                    .swml_change_context("new_reservation")
                )

            # Create the reservation
            confirmation_number = generate_confirmation_number()
            reservation = {
                "id": confirmation_number,
                "name": pending["name"],
                "party_size": pending["party_size"],
                "date": pending["date"],
                "time": pending["time"],
                "phone": pending["phone"],
                "special_requests": pending.get("special_requests", ""),
                "created_at": datetime.utcnow().isoformat(),
                "status": "confirmed"
            }

            # Book the slot and save reservation
            book_slot(pending["date"], pending["time"], confirmation_number)
            RESERVATIONS[confirmation_number] = reservation

            # Clear pending reservation
            global_data["pending_reservation"] = {}
            global_data["read_back_of"] = None
            global_data["last_reservation_id"] = confirmation_number

            # Use say_digits for TTS-friendly pronunciation
            spoken_number = say_digits(confirmation_number)
            # Word for word, so the confirmation number is read digit by digit.
            result = read_back(
                f"Your reservation is confirmed! "
                f"{pending['name']}, party of {pending['party_size']}, "
                f"on {spoken_date(pending['date'])} at {spoken_time(pending['time'])}. "
                f"Your confirmation number is {spoken_number}. We look forward to seeing you! "
                "Is there anything else I can help with?"
            )
            result.update_global_data(global_data)

            # Send event to frontend
            result.swml_user_event({
                "type": "reservation_confirmed",
                "reservation": reservation
            })

            return result

        # ─────────────────────────────────────────────────────────────────────
        # Lookup Reservation
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="lookup_reservation",
            description="Look up an existing reservation by phone number or name.",
            parameters={
                "type": "object",
                "properties": {
                    "phone": {
                        "type": "string",
                        "description": "Phone number to search"
                    },
                    "name": {
                        "type": "string",
                        "description": "Name to search"
                    },
                    "date": {
                        "type": "string",
                        "description": "To pick one of several matches: the reservation's date (YYYY-MM-DD)"
                    },
                    "time": {
                        "type": "string",
                        "description": "To pick one of several matches: the reservation's time slot",
                        "enum": TIME_SLOTS
                    }
                },
                "required": []
            }
        )
        def lookup_reservation(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            phone = args.get("phone", "")
            name = args.get("name", "")
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})

            # Ask, and stay here: the manage step used to be entered with
            # nothing found, and it has no tool to search with.
            if not phone and not name:
                return spoken_result(
                    "I can look up your reservation by phone number or name. Which would you like to provide?"
                )

            # Phone by its last ten digits, whatever the formatting; name by
            # whole words, so "Al" doesn't find "Alice".
            digits = re.sub(r"\D", "", phone)[-10:]
            words = set(re.findall(r"[a-z']+", name.lower()))
            matches = []
            for res_id, res in RESERVATIONS.items():
                if res["status"] != "confirmed":
                    continue
                if len(digits) >= 7 and re.sub(r"\D", "", res.get("phone", "")).endswith(digits):
                    matches.append(res)
                elif words and words <= set(re.findall(r"[a-z']+", res.get("name", "").lower())):
                    matches.append(res)

            if not matches:
                return spoken_result(
                    "I couldn't find a reservation with that information. "
                    "Would you like to try different details or make a new reservation?"
                )

            if len(matches) == 1:
                res = matches[0]
                global_data["found_reservation_id"] = res["id"]
                return (
                    spoken_result(
                        f"I found your reservation: {res['name']}, party of {res['party_size']}, "
                        f"on {spoken_date(res['date'])} at {spoken_time(res['time'])}. "
                        "Would you like to modify or cancel this reservation?"
                    )
                    .swml_change_context("manage")
                    .update_global_data(global_data)
                )

            # Several: narrow by the date or time the guest named ("the 8 PM
            # one"). Asking for "more details" with no way to take them left
            # the call unable to reach the reservation.
            narrowed = [r for r in matches
                        if (not args.get("date") or r["date"] == args["date"])
                        and (not args.get("time") or r["time"] == args["time"])]
            if (args.get("date") or args.get("time")) and len(narrowed) == 1:
                res = narrowed[0]
                global_data["found_reservation_id"] = res["id"]
                return (
                    spoken_result(
                        f"I found your reservation: {res['name']}, party of {res['party_size']}, "
                        f"on {spoken_date(res['date'])} at {spoken_time(res['time'])}. "
                        "Would you like to modify or cancel this reservation?"
                    )
                    .swml_change_context("manage")
                    .update_global_data(global_data)
                )
            if narrowed:
                matches = narrowed

            # Multiple matches
            res_list = "; ".join(
                f"{r['name']} on {spoken_date(r['date'])} at {spoken_time(r['time'])}"
                for r in matches[:3]
            )
            return spoken_result(
                f"I found {len(matches)} reservations: {res_list}. Which one do you mean?"
            )

        # ─────────────────────────────────────────────────────────────────────
        # Modify Reservation
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="modify_reservation",
            description="Modify an existing reservation.",
            parameters={
                "type": "object",
                "properties": {
                    "party_size": {"type": "integer", "description": "New party size"},
                    "date": {"type": "string", "description": "New date (YYYY-MM-DD)"},
                    "time": {"type": "string", "description": "New time slot", "enum": TIME_SLOTS},
                    "special_requests": {"type": "string", "description": "Updated special requests"}
                },
                "required": []
            }
        )
        def modify_reservation(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            res_id = global_data.get("found_reservation_id")

            if not res_id or res_id not in RESERVATIONS:
                return spoken_result(
                    "I need to look up your reservation first. "
                    "Can you provide your phone number or name?"
                )

            res = RESERVATIONS[res_id]
            old_date = res["date"]
            old_time = res["time"]

            # Check if date/time is changing
            new_date = args.get("date") or old_date
            new_time = args.get("time") or old_time

            if new_date != old_date:
                problem = date_problem(new_date)
                if problem:
                    return spoken_result(problem)
            if "party_size" in args and not (1 <= int(args["party_size"] or 0) <= MAX_PARTY_SIZE):
                return spoken_result(
                    f"We can seat parties of 1 to {MAX_PARTY_SIZE}. How many will be joining you?")

            if new_date != old_date or new_time != old_time:
                # Check new slot availability
                avail = get_slot_availability(new_date, new_time)
                if not avail["available"]:
                    return spoken_result(
                        f"I'm sorry, {spoken_time(new_time)} on {spoken_date(new_date)} is not available. "
                        "Would you like to try a different time?"
                    )
                # Release old slot and book new
                release_slot(old_date, old_time, res_id)
                book_slot(new_date, new_time, res_id)
                res["date"] = new_date
                res["time"] = new_time

            if "party_size" in args:
                res["party_size"] = args["party_size"]
            if "special_requests" in args:
                res["special_requests"] = args["special_requests"]

            result = spoken_result(
                f"Your reservation has been updated: {res['name']}, party of {res['party_size']}, "
                f"on {spoken_date(res['date'])} at {spoken_time(res['time'])}. Is there anything else?"
            )
            result.swml_user_event({
                "type": "reservation_modified",
                "reservation": res
            })
            return result

        # ─────────────────────────────────────────────────────────────────────
        # Cancel Existing Reservation
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="cancel_existing_reservation",
            description="Cancel an existing reservation."
        )
        def cancel_existing_reservation(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            raw_data = raw_data or {}
            global_data = raw_data.get("global_data", {})
            res_id = global_data.get("found_reservation_id")

            if not res_id or res_id not in RESERVATIONS:
                return spoken_result(
                    "I need to look up your reservation first. "
                    "Can you provide your phone number or name?"
                )

            # It gives the table away, so the guest's own words have to ask.
            turns = latest_turns(raw_data)
            asked = guest_said(r"\b(cancel|call (it )?off|can'?t make|won'?t make|"
                               r"not coming|don'?t need|scrap|drop)\b", raw_data)
            # Or yes to the agent asking whether to cancel it.
            agreed = turns is not None and "cancel" in turns[1] and \
                re.search(r"\b(yes|yeah|yep|sure|please|do it|go ahead|correct)\b", turns[0])
            if not (asked or agreed):
                return spoken_result(
                    "cancel_existing_reservation was not run: the guest hasn't asked to cancel. "
                    "Their reservation is unchanged.")

            res = RESERVATIONS[res_id]
            res["status"] = "cancelled"
            release_slot(res["date"], res["time"], res_id)

            global_data["found_reservation_id"] = None

            result = spoken_result(
                f"Your reservation for {res['name']} on {spoken_date(res['date'])} at {spoken_time(res['time'])} "
                "has been cancelled. Is there anything else I can help with?"
            )
            result.update_global_data(global_data)
            result.swml_user_event({
                "type": "reservation_cancelled",
                "reservation_id": res_id
            })
            result.swml_change_context("greeting")
            return result

        # ─────────────────────────────────────────────────────────────────────
        # Cancel Flow (return to greeting)
        # ─────────────────────────────────────────────────────────────────────
        @self.tool(
            name="cancel_flow",
            description="Cancel the current action and return to the main menu."
        )
        def cancel_flow(args: dict, raw_data: dict = None) -> SwaigFunctionResult:
            # It throws away what has been collected so far.
            if not guest_said(r"\b(cancel|never ?mind|forget (it|that)|stop|start over|"
                              r"don'?t want|no thanks|something else|main menu|go back)\b", raw_data):
                return spoken_result(
                    "cancel_flow was not run: the guest hasn't asked to stop. Carry on where you were.")
            return (
                spoken_result(
                    "No problem! Is there anything else I can help you with?"
                )
                .swml_change_context("greeting")
                .update_global_data({"pending_reservation": {}, "found_reservation_id": None})
            )

    def on_swml_request(self, request_data, callback_path, request=None):
        """Configure dynamic settings for each request."""
        self.set_param("end_of_speech_timeout", 700)

        base_url = self.get_full_url(include_auth=False)

        if base_url:
            self.set_param("video_idle_file", f"{base_url}/sigmond_pc_idle.mp4")
            self.set_param("video_talking_file", f"{base_url}/sigmond_pc_talking.mp4")

        # Optional post-prompt URL from environment
        post_prompt_url = os.environ.get("POST_PROMPT_URL")
        if post_prompt_url:
            self.set_post_prompt(
                "Summarize the reservation call including: "
                "whether a reservation was made, modified, or cancelled; "
                "the guest name, party size, date and time if applicable; "
                "and any special requests mentioned."
            )
            self.set_post_prompt_url(post_prompt_url)

        self.add_language(
            name="English",
            code="en-US",
            voice="elevenlabs.adam"
        )

        self.add_hints([
            "Bobby's Table",
            "reservation",
            "party of",
            "five PM", "six PM", "seven PM", "eight PM", "nine PM",
            "17:00", "18:00", "19:00", "20:00", "21:00"
        ])

        return super().on_swml_request(request_data, callback_path, request)


# ═══════════════════════════════════════════════════════════════════════════════
# Server Creation
# ═══════════════════════════════════════════════════════════════════════════════
# The create_server function sets up the FastAPI application with all routes
# and middleware.

def create_server(port=None):
    """
    Create AgentServer with static file mounting and API endpoints.

    This function:
    1. Creates an AgentServer instance
    2. Registers the agent at its route
    3. Serves static files from the web/ directory
    4. Adds custom API endpoints (/get_token, /health, /api/reservations)
    5. Registers startup event for SWML handler setup

    Returns:
        AgentServer instance with everything configured
    """
    # Create the server
    server = AgentServer(host=HOST, port=port or PORT)

    # Create and register the agent
    agent = ReservationAgent()
    server.register(agent, "/bobbystable")

    # Serve static files from web/ directory (index.html, app.js, styles.css)
    web_dir = Path(__file__).parent / "web"
    if web_dir.exists():
        server.serve_static_files(str(web_dir))

    # ─────────────────────────────────────────────────────────────────────────
    # Health Check Endpoint
    # Required for Dokku/Heroku deployments to verify the app is running
    # ─────────────────────────────────────────────────────────────────────────
    @server.app.get("/health")
    def health_check():
        """Health check endpoint for deployment verification."""
        return {"status": "healthy", "agent": "example"}

    @server.app.get("/ready")
    def ready_check():
        """Readiness check - verifies SWML handler is configured."""
        if swml_handler_info.get("address"):
            return {"status": "ready", "address": swml_handler_info["address"]}
        return {"status": "initializing"}

    # ─────────────────────────────────────────────────────────────────────────
    # Token Generation Endpoint
    # This is how web clients get authentication tokens for WebRTC calls
    # ─────────────────────────────────────────────────────────────────────────
    @server.app.get("/get_token")
    def get_token():
        """
        Generate a guest token for the web client.

        This endpoint:
        1. Validates SignalWire credentials are configured
        2. Verifies SWML handler is registered
        3. Creates a scoped guest token via SignalWire API
        4. Returns token and destination address

        The frontend uses this to initialize the SignalWire client and dial.
        """
        # Handler registration may have been skipped/failed at startup (e.g. proxy
        # URL not yet set). Lazily retry once, serialized so workers don't race.
        if not swml_handler_info.get("address_id"):
            with _swml_setup_lock:
                if not swml_handler_info.get("address_id"):
                    setup_swml_handler()

        if not swml_handler_info.get("address_id"):
            return JSONResponse(
                {"error": f"SWML handler not registered: {swml_setup_error or 'check startup logs'}"},
                status_code=500
            )

        client = build_rest_client()
        if client is None:
            return JSONResponse({"error": "SignalWire credentials not configured"}, status_code=500)

        try:
            # Create guest token with 24-hour expiry, scoped to our address
            expire_at = int(time.time()) + 3600 * 24  # 24 hours
            guest = client.fabric.tokens.create_guest_token(
                allowed_addresses=[swml_handler_info["address_id"]],
                expire_at=expire_at
            )
            return {
                "token": guest.get("token", ""),
                "address": swml_handler_info["address"]
            }
        except Exception as e:
            logger.error(f"Token request failed: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    # ─────────────────────────────────────────────────────────────────────────
    # Debug Endpoint (optional - remove in production if desired)
    # ─────────────────────────────────────────────────────────────────────────
    @server.app.get("/get_resource_info")
    def get_resource_info():
        """Return SWML handler info for debugging."""
        return swml_handler_info

    # ─────────────────────────────────────────────────────────────────────────
    # Config Endpoint
    # ─────────────────────────────────────────────────────────────────────────
    @server.app.get("/api/config")
    def get_config():
        """Return public configuration for the frontend."""
        phone_number = os.getenv("PHONE_NUMBER", "")
        return {
            "phone_number": phone_number if phone_number else None,
            "restaurant_name": "Bobby's Table"
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Reservation API Endpoints
    # ─────────────────────────────────────────────────────────────────────────
    @server.app.get("/api/reservations")
    def get_reservations():
        """Return all reservations grouped by date, sorted by time."""
        grouped = {}
        for res_id, res in RESERVATIONS.items():
            if res["status"] == "confirmed":
                date = res["date"]
                if date not in grouped:
                    grouped[date] = []
                grouped[date].append(res)

        # Sort each date's reservations by time
        for date in grouped:
            grouped[date].sort(key=lambda x: x["time"])

        # Sort dates
        sorted_grouped = dict(sorted(grouped.items()))

        return {
            "reservations": sorted_grouped,
            "total_count": sum(len(v) for v in grouped.values())
        }

    @server.app.get("/api/availability/{date}")
    def get_availability(date: str):
        """Return availability for all time slots on a date."""
        if date not in AVAILABILITY:
            # Initialize if not exists
            return {
                slot: {"available": MAX_PER_SLOT, "total": MAX_PER_SLOT}
                for slot in TIME_SLOTS
            }

        return {
            slot: {
                "available": data["max"] - data["booked"],
                "total": data["max"]
            }
            for slot, data in AVAILABILITY[date].items()
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Startup: Register SWML handler
    # ─────────────────────────────────────────────────────────────────────────
    setup_swml_handler()

    return server


# ═══════════════════════════════════════════════════════════════════════════════
# Module-Level Exports
# ═══════════════════════════════════════════════════════════════════════════════
# These are required for gunicorn to find the application.

# Create server instance
server = create_server()

# Expose the FastAPI app for gunicorn
# Usage in Procfile: gunicorn app:app --bind 0.0.0.0:$PORT ...
app = server.app


# ═══════════════════════════════════════════════════════════════════════════════
# Main Entry Point
# ═══════════════════════════════════════════════════════════════════════════════
# This runs when executing the script directly (not through gunicorn).

if __name__ == "__main__":
    server.run()
