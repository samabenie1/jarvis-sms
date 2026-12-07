"""Settings for Jarvis texts: everything household-specific lives in settings.json (not in git).
Copy settings.example.json to settings.json and fill it in. JARVIS_SETTINGS overrides the path."""
import json, os

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.environ.get("JARVIS_SETTINGS", os.path.join(HERE, "settings.json"))

try:
    S = json.load(open(PATH))
except FileNotFoundError:
    raise SystemExit(f"missing {PATH}: copy settings.example.json to settings.json and fill it in")


def path(p):
    return os.path.expanduser(p) if p else p


ASSISTANT = S.get("assistant_name", "Jarvis")
HOUSEHOLD = S["household_name"]                 # used in "Good evening, <household>!"
TIMEZONE = S["timezone"]
PEOPLE = S["people"]                            # id -> {name, number_env, calendar}
ADMIN = S["admin"]                              # person id: gets every text in TEST_MODE, sets things up
EVENING_TO = S["evening_to"]                    # person id that gets the evening text
RELATIONSHIP = S.get("relationship", "")        # one sentence for the AI, e.g. "Alex and Jordan are married."
CALENDARS = S["calendars"]                      # entity -> {label, owner?, writable_name?}
SHARED_CALENDARS = S.get("shared_calendars", {})  # key the AI may use ("family", "kids", "us") -> entity
HA_URL = S["home_assistant"]["url"].rstrip("/")
HA_TOKEN_FILE = path(S["home_assistant"]["token_file"])
WEATHER = S.get("weather_entity", "weather.home")
DINNER_HELPERS = S.get("dinner_helpers", [])    # optional input_text entities holding "Mon 12/7: dish"
REMINDER_SCRIPT = S.get("reminders", {}).get("script", "script.set_reminder")
REMINDER_TODO = S.get("reminders", {}).get("todo", "todo.voice_reminders")
LLM_URL = S["llm_url"]
TWILIO_ENV = path(S["twilio_env"])
CARD_URL = S.get("contact_card_url") or None
SKY = S.get("skylight") or {}


def name(pid):
    return PEOPLE[pid]["name"]


def skylight_token():
    src = SKY.get("token_source") or {}
    if src.get("file"):
        return open(path(src["file"])).read().strip()
    if src.get("json_file"):
        v = json.load(open(path(src["json_file"])))
        for k in src["json_keys"]:
            v = v[k]
        return v
    return os.environ["SKYLIGHT_TOKEN"]
