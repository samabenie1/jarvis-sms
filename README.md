# Jarvis SMS

A text-message assistant for a household. Text it like a person: it answers questions about the
family calendar, sets reminders, changes events, keeps the grocery list, plans dinners, and sends a
summary of tomorrow every evening.

It runs on a small home server with **Home Assistant** (calendars, weather, reminders), **Twilio** (SMS)
and a **local LLM** behind any OpenAI-compatible API (llama.cpp server, Ollama, vLLM, ...). Lists,
dinners and recipes can optionally live on a **Skylight** family calendar. Python standard library
only: no pip installs.

```
Good evening, Rivera family! Here's what's on the calendar for Monday.

EVENTS:
- Dentist 10:30 - 11:30 AM (Jordan)
- Soccer practice 4 - 5 PM (kids)

WEATHER:
- Cloudy, high 44 / low 32, wind 18 mph

DINNER:
- Chicken tacos

HEADS UP: Wind and a 44F high will make soccer practice chilly.
```

## What you can text it

| Text | What happens |
|---|---|
| What does tomorrow look like? | Events, weather and dinner |
| Remind me to pay the water bill Friday | Reminder through Home Assistant |
| Remind Alex to take out the trash tonight | Reminder for another person |
| Add soccer Tuesday at 4 | New calendar event |
| Move the dentist to 3 / Cancel piano Wednesday | Asks "Reply OK to confirm" first |
| Add milk and eggs / Got the milk / What's on the grocery list? | Skylight grocery and to-do lists |
| Tacos Thursday | Dinner on the Skylight meal calendar |
| *a recipe link* | Saved to the Skylight recipe box with its ingredients |
| Add the meatloaf ingredients to the grocery list | Ingredients become short grocery items (pantry basics skipped) |
| Send it at 7 / Stop showing the weather | Changes the evening text |

## How it works

- `jarvis.py poll` runs every minute, reads new texts from Twilio's API (no public webhook needed),
  and answers. Only numbers listed in `settings.json` are answered.
- The LLM turns each text into JSON (reply + actions). The code carries out the actions and writes
  the confirmations itself, so the assistant never says something was done when it wasn't.
  Lists in the evening text are built straight from the data; the LLM only writes the optional
  heads-up line.
- `jarvis.py evening --scheduled` runs every 5 minutes in the evening and sends the summary once a
  day at the chosen time.
- `TEST_MODE=1` sends texts only to the admin and ignores everyone else. Start there.

## Requirements

- Linux with systemd (user timers) and Python 3.9+
- Home Assistant with:
  - calendar entities (Google Calendar works; it supports create and delete, so a "move" is
    delete + re-create)
  - a daily `weather.*` entity
  - a reminder script and to-do list: see [docs/home-assistant.md](docs/home-assistant.md)
  - a long-lived access token
- A Twilio account with an SMS number. **US numbers must be registered for A2P 10DLC** (a sole
  proprietor registration works for a household), or carriers drop the texts (error 30034). The
  campaign needs a public page that explains how people opt in, plus privacy and terms pages.
- An LLM server with an OpenAI-compatible `/v1/chat/completions` endpoint. Tested with a Qwen 3
  model through llama.cpp; turn "thinking" off if your model has it.
- Optional: a Skylight calendar with a token for its app API (see the warning below)

## Setup

1. Copy the code somewhere, e.g. `~/jarvis-sms`.
2. `cp src/settings.example.json src/settings.json` and fill it in: people, calendars, Home Assistant
   URL and token file, LLM URL, timezone. Leave `skylight.frame_id` empty to turn Skylight off.
3. Copy `src/twilio.env.example` to the `twilio_env` path from settings, fill it in, `chmod 600` it.
4. Set up the Home Assistant reminder script ([docs/home-assistant.md](docs/home-assistant.md)).
5. Try it without sending anything:
   ```
   python3 src/jarvis.py evening --dry-run
   python3 src/jarvis.py selftest --dry-run
   ```
6. Optional contact card: `python3 src/jarvis.py card` writes `jarvis.vcf`. Host it at any public URL
   (a Twilio Asset works) and put the URL in `contact_card_url`; the welcome text attaches it.
7. Install the timers (edit paths and timezone first):
   ```
   cp systemd/* ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now jarvis-poll.timer jarvis-evening.timer
   loginctl enable-linger $USER   # keep timers running when you're logged out
   ```
8. Once the 10DLC campaign is approved: `python3 src/jarvis.py welcome --to <id>`, then set
   `TEST_MODE=0`.

Twilio's own keyword handling answers STOP, HELP, START and similar words; Jarvis ignores them.
Set the reply wording in your Messaging Service's Advanced Opt-Out to match your opt-in page.

## Skylight warning

Skylight has no public API. The Skylight features use the same API its app uses, with a token you
supply. It can change or stop working at any time, and using it may be against Skylight's terms.
Everything else works without it.

## Privacy

Texts, calendar details and list items go to your Home Assistant, your LLM server and Twilio. With a
local LLM, nothing goes to an AI provider. `state.json` keeps the last few messages per person so
replies have context; `log/` keeps a daily log. Both stay on your server and are git-ignored.

## License

MIT
