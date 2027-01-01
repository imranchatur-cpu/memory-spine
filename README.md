# memory-spine

Memory for your AI agent, in plain Markdown. **It can add to its memory. It can never rewrite it.**

One Python file, no packages, no database, no service. Works with Claude Code, Codex and Claude
Desktop, which all read the same folder. Open that folder in Obsidian if you like; you don't need to.

## Why

Most agent memory lets the model rewrite what it knows. Over time the notes drift toward what the
model thinks, and away from what happened. Here the only writer is a script with no model in it.

## Install

Claude Code, inside a session:

```
/plugin marketplace add imranchatur-cpu/memory-spine
/plugin install memory-spine@memory-spine
```

The plugin calls `python`. If your machine only has `python3` (common on Mac and Linux), use the
script instead:

```
git clone https://github.com/imranchatur-cpu/memory-spine
cd memory-spine
python3 memory.py install --dry-run    # see what it would change
python3 memory.py install              # Claude Code, Codex, Claude Desktop
```

Use one method, not both, or every hook runs twice. `install --uninstall` removes only what it added,
and each change leaves a dated backup of the file beside it.

Codex asks you to trust new hooks: run `/hooks` once.

## Design a memory for your own job

Not sure what to save, or whether you need a database? Fill in the one-page
[memory worksheet](memory-worksheet.md). It works without installing anything.

## Conversations are saved automatically

After every reply, the whole conversation (what you typed and what the AI answered) is written to
`<store>/conversations/`, one Markdown file per session. Nobody has to ask. Claude Code deletes many of its own
transcripts after 30 days by default; these copies stay, and `search` reads them.

```
python memory.py save          # copy the past conversations still on this machine
```

- Settings in `<store>/config.json`: `"save_conversations": true` (new stores start this way; add it
  to an older store to switch it on) and, to keep them elsewhere such as an Obsidian vault,
  `"conversations_dir": "~/path/to/folder"`.
- Tool output, attachments and phone or web chats are not saved.
- Common key and password shapes are redacted. Pattern matching misses things, so treat the folder
  as private and keep it out of public repositories.
- Saved conversations are not fed back into your prompts. `python memory.py set conversations_dir
  <folder>` moves them.

## How it works

| Shelf | Holds | Shown |
|---|---|---|
| `anti-patterns/` | What already went wrong | First, and never cut to save space |
| `rules/` | "When X, do Y" | Most relevant first |
| `core/` | Facts | When relevant |
| `inbox/` | Lessons not yet rules | Labelled unproven |

- **Said twice, it asks.** The agent records your corrections without being told. The second time,
  it asks whether to make a rule, and only your yes does it. The script also checks your saved
  conversations for an earlier time you said it. It compares words, so a repeat phrased very
  differently can slip past.
- **Confidence decays.** One harm outweighs four helps; unconfirmed rules halve every 90 days.
- **Provenance.** Anything from a web page or document is marked external and never shown until you
  approve it.
- **Secret check.** Writes that look like common keys or passwords are refused. Pattern matching
  cannot catch everything, so don't paste secrets into memory.
- **A guard hook** (Claude Code only) blocks the common ways an agent edits or deletes memory files.
  It is a guard against accidents, not a sandbox. Codex and Claude Desktop have no such hook.

## Commands

```
python memory.py context "what I am about to do"
python memory.py add --new --type rule --title "..." --note "..." --source user
python memory.py add --sighting <id>
python memory.py promote <id>
python memory.py save          # copy past conversations into the store
python memory.py search "words from an old session"
python memory.py review        # proposes clean-up, changes nothing
python memory.py eval          # scores recall against your own test cases
python memory.py why           # per message: memories added, files read (Claude Code)
python memory.py check
```

The store is `~/.claude/memory`, or wherever `CLAUDE_MEMORY_ROOT` points. `python memory.py init`
creates it. Name your own domains in its `config.json`; see `examples/store`.

### Test your recall

Put cases in `<store>/eval/cases.json`:

```json
[{"task": "write the client report", "expect": ["report-unchecked-numbers"]}]
```

`eval` reports how many expected memories were found and how many warnings you did not ask for.

## Tested

Windows 11 with Python 3.12. Mac and Linux are untested.

## Credits

Ideas borrowed from [cass_memory_system](https://github.com/Dicklesworthstone/cass_memory_system)
(decay, harm weighting, no model in the writer), Karpathy's
[LLM wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f),
[Graphiti](https://github.com/getzep/graphiti) (retire facts, don't delete them) and
[claude-mem](https://github.com/thedotmack/claude-mem) (show a little, fetch the rest).

MIT licence.
