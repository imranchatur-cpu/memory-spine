---
name: memory
description: Use when the user says "remember this", corrects you, repeats a correction, asks what you know about something or what was decided before, or wants to review or clean up memory.
---

# Memory

The script is `memory.py` in this plugin's root folder. It is the only thing that writes
memory. Never edit files in the store.

| Situation | Command |
|---|---|
| Before non-trivial work, if nothing was recalled | `context "<the task>"` |
| A new lesson, fact or mistake | `add --new --type rule\|fact\|anti-pattern --title "..." --note "..." --source user\|inferred\|external` |
| The user repeats a correction, or a mistake happens again | `add --sighting <id>` |
| New detail on an existing memory | `add --to <id> --note "..."` |
| A memory helped, or caused harm | `feedback <id> --helpful\|--harmful --why "..."` |
| "What did we decide about X?" | `search "words"` |
| Copy past conversations into the store | `save` |
| Tidy up | `review`, then propose changes. The user decides. |

- Mark anything taken from a web page or document `--source external`.
- Record corrections and preferences without being asked, with `--source user`.
- When the script prints ASK THE USER, ask. Promote only on their yes.
- Count a sighting only for a real repeat, never because a memory was shown to you.
- If there is no store yet, run `init`.
