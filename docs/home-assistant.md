# Home Assistant setup

## Reminders

Jarvis sets reminders by calling a script (`reminders.script` in settings.json, default
`script.set_reminder`) and reads open reminders from a to-do list (`reminders.todo`).

The script receives:

| Field | Meaning |
|---|---|
| `message` | What to remind about, e.g. "pay the water bill" |
| `when` | Local date and time, `YYYY-MM-DD HH:MM:SS` (or empty) |
| `in_minutes` | Minutes from now (used instead of `when`) |
| `for_person` | Person id from settings.json |

It can return a response with `reminder` and `time` (text shown in the confirmation). Items on the to-do
list should have `for:<person id>` in their description; items without one count as the admin's.

Example to start from (add it to `scripts.yaml`, then adjust the to-do entity):

```yaml
set_reminder:
  alias: Set reminder
  mode: parallel
  fields:
    message: {description: What to remind about, required: true}
    when: {description: "Local date and time, e.g. 2026-09-25 07:30:00"}
    in_minutes: {description: Minutes from now}
    for_person: {description: Person id from Jarvis settings.json}
  sequence:
    - variables:
        due: >-
          {% if when %}{{ when }}{% else %}{{ (now() + timedelta(minutes=in_minutes | int(0))).strftime('%Y-%m-%d %H:%M:%S') }}{% endif %}
    - action: todo.add_item
      target:
        entity_id: todo.reminders
      data:
        item: "{{ message }}"
        due_datetime: "{{ due }}"
        description: "for:{{ for_person }}"
    - variables:
        result:
          reminder: "{{ message }}"
          time: "{{ as_datetime(due).strftime('%-I:%M %p on %A') }}"
    - stop: Reminder set
      response_variable: result
```

You also need something that delivers a reminder when it comes due, for example an automation that
checks the list every minute and sends a push notification to the phone of the person in `for:`.

## Calendars

List every calendar Jarvis should read in `calendars`, with a short `label`. Add `owner` to show whose
event it is in the evening text. Each person's `calendar` is "mine" when they add an event;
`shared_calendars` are the other calendars the LLM may choose ("family", "kids", ...).

## Dinner

If you keep tonight's and tomorrow's dinner in `input_text` helpers (value like `Mon 12/7: Tacos`),
list them in `dinner_helpers`. A dinner on the Skylight meal calendar wins over the helpers.
