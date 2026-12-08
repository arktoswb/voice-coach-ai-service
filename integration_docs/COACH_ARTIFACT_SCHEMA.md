# Coach artifact schema

A coach artifact is something the coach plays step by step: an exercise routine, a yoga flow, Twister moves, language drills, quiz questions. Each artifact is one JSON document that holds everything about it. Nothing about an artifact lives outside its document.

The service saves only documents it has checked and repaired, so every stored artifact plays. Limits and defaults below come from `configs/services/artifacts.json`. The endpoints are in `API_USER.md`.

## Schema version

This document describes schema version `1`. Every document carries it in `schema_version`. When the schema changes, the version goes up and the service updates every stored document, including the versions kept to undo remakes, so a client sees only the current version.

## The document

```json
{
  "schema_version": 1,
  "title": "Morning yoga",
  "description": "A gentle 10 minute flow for a beginner.",
  "step_kind": "timed",
  "steps": [
    {"text": "Mountain pose", "seconds": 60},
    {"text": "Downward dog", "seconds": 45},
    {"text": "Child's pose", "seconds": 60}
  ],
  "playlist": {"shuffle": false, "random": false, "repeat": false},
  "voice_commands": [
    {"phrases": ["switch sides", "other side"], "reply": "Switch to the other side."}
  ],
  "remake_placeholders": [
    "Make every pose 30 seconds longer",
    "Add a short breathing exercise at the end"
  ],
  "ai_can_read": true
}
```

Fields, all always present:

- `schema_version`: integer, set by the service.
- `title`: one line, not empty, at most 200 characters.
- `description`: one line, at most 500 characters. May be empty.
- `step_kind`: how every step of the artifact is measured. One of:
  - `timed`: each step lasts `seconds`. "Squats, 45 seconds."
  - `counted`: each step is done `reps` times; the user says when it is done. "Jumping jacks, 30 reps."
  - `unmeasured`: each step is only its text, and the user moves on. "Left hand, yellow."
- `steps`: 1 to 200 steps, in order. Each has `text` (one line, at most 300 characters), plus `seconds` (1 to 86400) for a timed artifact or `reps` (1 to 10000) for a counted one. A step never has the other amount. A step may also have an `answer` (one line, at most 300 characters): the coach says it at the end of the step, before the next one. That is after its seconds for a timed step, and when the user says done or next otherwise. Questions, quizzes and language drills use it: the text asks, the user answers aloud, the coach says the right answer. A step without an answer has no `answer` field.
- `playlist`: how the player orders the steps.
  - `shuffle`: every step once, in a random order. Good for poses.
  - `random`: each next step picked at random, so one can come twice in a row. Good for Twister. When `random` is on, `shuffle` is stored off.
  - `repeat`: start over after the last step.
- `voice_commands`: up to 20 commands of the artifact's own, next to the player's commands. When the user says any of a command's `phrases` (1 to 10, each at most 60 characters), the coach says its `reply` (at most 500 characters). Phrases match ignoring case and extra spaces, are unique across the artifact, and never use a phrase the player keeps for itself: `pause`, `resume`, `repeat`, `next`, `done`, `exit`, `stop`.
- `remake_placeholders`: up to 10 example edit prompts for this artifact, each at most 200 characters, unique. The remake box shows them as placeholder text. The agent that creates or remakes an artifact writes them, suggesting only changes a remake can make within the fields and limits on this page; an artifact made by hand may have none.
- `ai_can_read`: whether an agent that creates or remakes another artifact may read this one. Set by the user only, with its own endpoint. New artifacts get `true`. An agent is never shown artifacts with `false`.

## What a client sends

To create or update an artifact, a client sends its content: every field above but `schema_version` and `ai_can_read`. Sending either of them, or any unknown field, answers `422`.

```json
{
  "title": "Twister",
  "description": "Every player does each move.",
  "steps": [
    "Left hand, red",
    "Left hand, blue",
    "Left hand, yellow",
    "Left hand, green",
    "Right hand, red",
    "Right hand, blue",
    "Right hand, yellow",
    "Right hand, green",
    "Left foot, red",
    "Left foot, blue",
    "Left foot, yellow",
    "Left foot, green",
    "Right foot, red",
    "Right foot, blue",
    "Right foot, yellow",
    "Right foot, green",
    "Head on red",
    "Head on blue",
    "Head on yellow",
    "Head on green",
    "Take a shot"
  ],
  "playlist": {"random": true}
}
```

Defaults for what is left out: `description` empty, `playlist` all off, `voice_commands` and `remake_placeholders` empty, and `step_kind` taken from the steps (see below).

A step may be sent in either form:

- An object: `{"text": "Squats", "seconds": 45}`, `{"text": "Squats", "reps": 20}`, `{"text": "Left hand, yellow"}`, `{"text": "Sine of 30 degrees?", "seconds": 20, "answer": "One half."}`. Only an object can have an answer.
- Text with the amount at its end, as a person would write it: `"Squats. 45 seconds"`, `"Plank - 1 min"`, `"Lunges: 30s"`, `"Jumping jacks 30 reps"`, `"Sit-ups 10 times"`. A list marker at the start (`"- "`, `"1. "`) is dropped. Minutes are turned into seconds: `"Meditation. 1.5 minutes"` is 90 seconds. Text with no amount at its end is an unmeasured step.

An object whose text ends in an amount is read the same way, unless the object gives `seconds` or `reps` itself.

## Repairs

The service fixes or drops what does not fit, instead of refusing the artifact, and answers with the list of what it did in `repairs`, one sentence per repair, for people. An empty list means nothing was changed. These are repaired:

- No `step_kind`: the kind most measured steps use. A tie goes to the first measured step. No measured steps: `unmeasured`.
- A step measured the other way from the artifact, such as a `reps` step in a timed artifact: dropped.
- A step with no amount in a timed or counted artifact: gets 45 seconds or 15 reps.
- Amounts in an unmeasured artifact: dropped, the text kept.
- An amount that is not a positive number: ignored. A fraction: rounded. Over the limit: cut to it.
- A step that is not text or an object, has no text, or is only an amount (`"45 seconds"`): dropped. A blank step is dropped without a note.
- Text that is too long: cut to the limit. Line breaks and runs of spaces become one space. Periods and spaces at the end of a step's text are dropped, without a note.
- Unknown fields of a step object: ignored.
- An answer that is not text: ignored. An empty answer: no answer, without a note.
- Steps, voice commands, phrases or placeholders over their limit: the rest dropped.
- A voice command phrase that is too long, taken by the player, or used by an earlier command: dropped. A command left with no phrase, or with an empty reply: dropped.
- Blank or repeated remake placeholders: dropped.
- `shuffle` with `random`: `shuffle` turned off. No note.

Two problems cannot be repaired, and answer `422`:

- `artifact_title_invalid`: the title is empty.
- `artifact_no_steps`: no step is usable. Adds `repairs`, saying what was dropped.

Example: this content

```json
{
  "title": "Workout",
  "steps": ["1. Squats 20 reps", "Rest. 30 seconds", "Push-ups", "45 seconds"]
}
```

is saved as

```json
{
  "schema_version": 1,
  "title": "Workout",
  "description": "",
  "step_kind": "counted",
  "steps": [
    {"text": "Squats", "reps": 20},
    {"text": "Push-ups", "reps": 15}
  ],
  "playlist": {"shuffle": false, "random": false, "repeat": false},
  "voice_commands": [],
  "remake_placeholders": [],
  "ai_can_read": true
}
```

with these repairs:

```json
[
  "step 4: '45 seconds' has no text; dropped",
  "step 'Rest' is not counted like the artifact; dropped",
  "step 'Push-ups' had no reps; 15 given"
]
```

## More examples

Twister, random order, never ending:

```json
{
  "schema_version": 1,
  "title": "Twister",
  "description": "Every player does each move.",
  "step_kind": "unmeasured",
  "steps": [
    {"text": "Left hand, red"},
    {"text": "Left hand, blue"},
    {"text": "Left hand, yellow"},
    {"text": "Left hand, green"},
    {"text": "Right hand, red"},
    {"text": "Right hand, blue"},
    {"text": "Right hand, yellow"},
    {"text": "Right hand, green"},
    {"text": "Left foot, red"},
    {"text": "Left foot, blue"},
    {"text": "Left foot, yellow"},
    {"text": "Left foot, green"},
    {"text": "Right foot, red"},
    {"text": "Right foot, blue"},
    {"text": "Right foot, yellow"},
    {"text": "Right foot, green"},
    {"text": "Head on red"},
    {"text": "Head on blue"},
    {"text": "Head on yellow"},
    {"text": "Head on green"},
    {"text": "Take a shot"}
  ],
  "playlist": {"shuffle": false, "random": true, "repeat": true},
  "voice_commands": [
    {"phrases": ["who fell", "game over"], "reply": "Great game! Shake hands and start again."}
  ],
  "remake_placeholders": ["Add more fun moves", "Only hands, no feet"],
  "ai_can_read": true
}
```

An exercise routine, counted:

```json
{
  "schema_version": 1,
  "title": "Quick strength",
  "description": "No equipment.",
  "step_kind": "counted",
  "steps": [
    {"text": "Squats", "reps": 20},
    {"text": "Push-ups", "reps": 10},
    {"text": "Lunges, each leg", "reps": 12}
  ],
  "playlist": {"shuffle": false, "random": false, "repeat": true},
  "voice_commands": [],
  "remake_placeholders": ["Make it easier for a beginner", "Add a plank"],
  "ai_can_read": false
}
```

Trigonometry questions, shuffled, with answers and a hint command:

```json
{
  "schema_version": 1,
  "title": "Trigonometry drill",
  "description": "Common angles and identities.",
  "step_kind": "timed",
  "steps": [
    {"text": "What is the sine of 30 degrees?", "seconds": 20, "answer": "One half."},
    {"text": "What is the cosine of 60 degrees?", "seconds": 20, "answer": "One half."},
    {"text": "What is the tangent of 45 degrees?", "seconds": 20, "answer": "One."}
  ],
  "playlist": {"shuffle": true, "random": false, "repeat": false},
  "voice_commands": [
    {"phrases": ["hint", "give me a hint"], "reply": "Think of the unit circle, or SOH CAH TOA."}
  ],
  "remake_placeholders": ["Add questions in radians", "Give me more time per question"],
  "ai_can_read": true
}
```

Language practice, with the translation as the answer:

```json
{
  "schema_version": 1,
  "title": "Everyday Spanish",
  "description": "Say each phrase in Spanish before the coach does.",
  "step_kind": "timed",
  "steps": [
    {"text": "Say in Spanish: Where is the train station?", "seconds": 10, "answer": "Donde esta la estacion de tren?"},
    {"text": "Say in Spanish: I would like a coffee, please", "seconds": 10, "answer": "Quisiera un cafe, por favor."},
    {"text": "Say in Spanish: How much does it cost?", "seconds": 8, "answer": "Cuanto cuesta?"}
  ],
  "playlist": {"shuffle": true, "random": false, "repeat": false},
  "voice_commands": [
    {"phrases": ["slower", "say it slower"], "reply": "Take your time. Say each word on its own first."}
  ],
  "remake_placeholders": ["Add phrases for ordering food", "Give me less time to answer"],
  "ai_can_read": true
}
```
