#!/usr/bin/env python3
"""memory-spine: plain-Markdown memory for AI agents, with one writer.

One store, three shelves (fact / rule / anti-pattern), an inbox for lessons that
have not yet earned a place, and this script, which is the only thing that
writes. No model runs inside it: an AI that rewrites its own memory drifts. The
model may propose, append and score.

Standard library only, Python 3.8+. No services.

  memory.py init                     create an empty store
  memory.py context "<task>"         what to remember before doing a task
  memory.py add --new ...            capture a lesson in the inbox
  memory.py add --sighting ID        the same thing happened again
  memory.py add --to ID --note ...   append a dated note
  memory.py promote ID               inbox -> shelf (needs 2 sightings)
  memory.py set KEY VALUE            change a setting about saved conversations
  memory.py feedback ID --helpful    record an outcome
  memory.py save                     copy every past conversation into the store
  memory.py search "<words>"         search past sessions on this machine
  memory.py review                   report clean-up work (changes nothing)
  memory.py eval                     score recall against your test cases
  memory.py index | check | harvest
  memory.py hook <event> | mcp       agent entry points

The store is $CLAUDE_MEMORY_ROOT, else ~/.claude/memory.
"""

import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

# ── tuning ───────────────────────────────────────────────────────────────────
# Decay and weighting follow cass_memory_system: one mistake outweighs several
# wins, and a rule nobody has re-confirmed in three months loses weight.
HALF_LIFE_DAYS = 90
HARMFUL_MULTIPLIER = 4
EVIDENCE_GATE = 2          # said twice: ask whether it should be a rule
PROVEN_GATE = 3            # sightings and helps before a rule counts as proven
FACT_STALE_DAYS = 180
MAX_BODY_LINES = 100
MAX_CONTEXT_CHARS = 9500   # Claude Code truncates hook context at 10,000

TYPES = ("fact", "rule", "anti-pattern")
STATUSES = ("candidate", "established", "proven", "retired")
SOURCES = ("user", "inferred", "external")
SHELF = {"fact": "core", "rule": "rules", "anti-pattern": "anti-patterns"}
HEADINGS = {"fact": "Fact", "rule": "Rule", "anti-pattern": "Never"}

REQUIRED = ("id", "title", "type", "domain", "status", "as_of", "last_validated")
INT_KEYS = ("evidence", "helpful", "harmful")
LIST_KEYS = ("triggers", "links")
DATE_KEYS = ("as_of", "last_validated")

LOG_HEADING = "## Log"

STOPWORDS = {
    "the", "a", "an", "and", "or", "for", "to", "of", "in", "on", "is", "it",
    "with", "how", "what", "why", "do", "does", "my", "me", "i", "we", "this",
    "that", "be", "are", "can", "should", "when", "at", "from", "by", "as",
    "you", "your", "all", "have", "has", "will", "not", "but", "was", "its", "out",
    "new", "get", "one", "also", "just", "like", "here", "there", "then", "than",
    "into", "about", "them", "they", "their", "would", "could",
}


def root() -> Path:
    env = os.environ.get("CLAUDE_MEMORY_ROOT")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".claude" / "memory"


def today() -> dt.date:
    return dt.date.today()


def config() -> dict:
    """Personal settings, kept with the store and never in this file."""
    path = Path(os.environ.get("CLAUDE_MEMORY_CONFIG") or root() / "config.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def domain_table() -> dict:
    table = config().get("domains")
    if not isinstance(table, dict) or not table:
        return {"general": set()}
    return {str(name): {stem(w) for w in words if isinstance(w, str)} if isinstance(words, list) else set()
            for name, words in table.items()}


def domains() -> tuple:
    return tuple(domain_table())


# ── safe writing ─────────────────────────────────────────────────────────────

def write_atomic(path: Path, text: str) -> None:
    """All or nothing: a crash or a second writer never leaves half a file."""
    path = Path(os.path.realpath(str(path)))
    fd, temp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if path.exists():
            os.chmod(temp, path.stat().st_mode)
        for attempt in range(50):
            try:
                os.replace(temp, path)
                return
            except PermissionError:          # Windows: a reader has it open
                time.sleep(0.05)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.remove(temp)


@contextlib.contextmanager
def store_lock(timeout: float = 30.0):
    """One writer at a time across processes."""
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    lock, start = base / ".lock", time.monotonic()
    while True:
        try:
            os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except (FileExistsError, PermissionError):
            with contextlib.suppress(OSError):
                if time.time() - lock.stat().st_mtime > 60:    # left by a crash
                    lock.unlink()
            if time.monotonic() - start > timeout:
                raise TimeoutError(f"memory is locked: {lock}")
            time.sleep(0.02)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


def locked(func):
    def run(args):
        with store_lock():
            return func(args)
    return run


def split_front(text: str):
    """(frontmatter, body). Only a line that is exactly --- ends the frontmatter."""
    parts = re.split(r"(?m)^---[ \t]*$", text, maxsplit=2)
    if len(parts) != 3 or parts[0].strip():
        raise ValueError("no frontmatter")
    return parts[1], parts[2]


# ── frontmatter ──────────────────────────────────────────────────────────────
# Flat `key: value`, no nesting, so it parses on a machine with no pip.

def parse(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig")
    fm, body = split_front(text)
    meta = {"_path": path, "_body": body.lstrip("\n"), "_errors": []}
    for line in fm.strip().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            meta["_errors"].append(f"unparseable frontmatter line: {line!r}")
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip().strip('"')
        if key in LIST_KEYS:
            meta[key] = [t.strip() for t in val.split(",") if t.strip()]
        elif key in INT_KEYS:
            try:
                meta[key] = int(val or 0)
            except ValueError:
                meta[key] = 0
                meta["_errors"].append(f"{key} is not a number: {val!r}")
        elif key in DATE_KEYS:
            try:
                meta[key] = dt.date.fromisoformat(val)
            except ValueError:
                meta["_errors"].append(f"{key} is not YYYY-MM-DD: {val!r}")
        else:
            meta[key] = val
    for k in INT_KEYS:
        meta.setdefault(k, 0)
    for k in LIST_KEYS:
        meta.setdefault(k, [])
    return meta


def load_all(include_inbox: bool = False) -> list:
    out = []
    shelves = list(SHELF.values()) + (["inbox"] if include_inbox else [])
    for shelf in shelves:
        d = root() / shelf
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            if p.name.upper() in ("README.MD", "INDEX.MD"):
                continue
            try:
                m = parse(p)
            except (ValueError, OSError) as e:
                m = {"_path": p, "_errors": [str(e)], "id": p.stem, "_body": "",
                     "triggers": [], "links": []}
            m["_shelf"] = shelf
            out.append(m)
    return out


def find(mid: str, include_inbox: bool = True):
    for m in load_all(include_inbox=include_inbox):
        if m.get("id") == mid:
            return m
    return None


# ── secrets ──────────────────────────────────────────────────────────────────

SECRET_PATTERNS = (
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("API key", r"\bsk-[A-Za-z0-9_\-]{16,}"),
    ("GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    ("Supabase token", r"\bsbp_[A-Za-z0-9]{20,}"),
    ("AWS key", r"\bAKIA[0-9A-Z]{16}\b"),
    ("Slack token", r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    ("web token", r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    ("Stripe key", r"\b[srp]k_(?:live|test)_[A-Za-z0-9]{10,}"),
    ("Google key", r"\bAIza[0-9A-Za-z_\-]{30,}"),
    ("bearer token", r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{16,}"),
    ("password in a URL", r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s/:@]+:[^\s/@]{3,}@"),
    ("password", r"(?i)(?:password|passwd|pwd|api[_\-]?key|secret|token)['\"]?\s*[:=]\s*['\"]?[^\s'\"<>]{8,}"),
)


def find_secret(text: str):
    for name, pattern in SECRET_PATTERNS:
        if re.search(pattern, text or ""):
            return name
    return None


def redact(text: str) -> str:
    for _, pattern in SECRET_PATTERNS:
        text = re.sub(pattern, "[redacted]", text)
    return text


# ── scoring ──────────────────────────────────────────────────────────────────

def decay(value: float, days: int) -> float:
    return value * (0.5 ** (max(days, 0) / HALF_LIFE_DAYS))


def confidence(m: dict, ref: dt.date = None) -> float:
    ref = ref or today()
    lv = m.get("last_validated") or m.get("as_of") or ref
    age = (ref - lv).days
    return decay(m.get("helpful", 0), age) - HARMFUL_MULTIPLIER * decay(m.get("harmful", 0), age)


def maturity(m: dict) -> str:
    """Computed from the counters, never typed by hand."""
    if m.get("status") == "retired":
        return "retired"
    ev, helpful, harmful = m.get("evidence", 0), m.get("helpful", 0), m.get("harmful", 0)
    if ev >= PROVEN_GATE and helpful >= PROVEN_GATE and harmful == 0:
        return "proven"
    if ev >= EVIDENCE_GATE:
        return "established"
    return "candidate"


def stem(word: str) -> str:
    """Plurals match singulars: "reports" finds "report"."""
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def tokens(text: str) -> set:
    return {stem(t) for t in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(t) > 2 and t not in STOPWORDS}


def words(text: str) -> list:
    """Like `tokens`, but keeps repeats so ranking can count them."""
    return [stem(t) for t in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(t) > 2 and t not in STOPWORDS]


def headline(m: dict) -> set:
    """The words a memory is filed under: its title and triggers."""
    return tokens(m.get("title", "") + " " + " ".join(m.get("triggers", [])))


def document(m: dict) -> list:
    """What BM25 ranks: title and triggers count three times, then the body."""
    head = words(m.get("title", "") + " " + " ".join(m.get("triggers", [])))
    return head * 3 + words(m.get("_body", "").split(LOG_HEADING, 1)[0])


def bm25(docs: list, query: set, k1: float = 1.5, b: float = 0.75) -> list:
    """One score per document. A word found in few memories counts for more."""
    if not docs:
        return []
    average = sum(len(d) for d in docs) / len(docs) or 1
    counts = [Counter(d) for d in docs]
    seen_in = {t: sum(1 for c in counts if t in c) for t in query}
    scores = []
    for doc, count in zip(docs, counts):
        score = 0.0
        for t in query:
            tf = count.get(t, 0)
            if tf:
                idf = math.log(1 + (len(docs) - seen_in[t] + 0.5) / (seen_in[t] + 0.5))
                score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(doc) / average))
        scores.append(score)
    return scores


def infer_domain(task_tokens: set) -> str:
    best, best_n = None, 0
    for dom, keywords in domain_table().items():
        n = len(task_tokens & keywords)
        if n > best_n:
            best, best_n = dom, n
    return best


# ── recall ───────────────────────────────────────────────────────────────────

def first_section(body: str, max_chars: int = 240) -> str:
    """The claim itself: prose from the first section, no tables or code."""
    out, started, fenced = [], False, False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if line.startswith("## "):
            if started:
                break
            started = True
            continue
        if not started or not stripped or stripped.startswith("|"):
            continue
        out.append(stripped)
        if sum(len(x) + 1 for x in out) > max_chars:
            break
    text = " ".join(out)
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0] + "..."
    return text


def recent_journal(domain: str, n: int) -> list:
    d = root() / "journal"
    if not d.is_dir():
        return []
    lines = []
    for p in sorted(d.glob("*.md"), reverse=True)[:2]:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("- ") and (not domain or f"[{domain}]" in line):
                lines.append(line[2:].strip())
    return lines[-n:][::-1]


def as_entry(m: dict, rel: float) -> dict:
    return {
        "id": m.get("id"), "title": m.get("title"), "type": m.get("type"),
        "domain": m.get("domain"), "status": maturity(m),
        "confidence": round(confidence(m), 2), "relevance": rel,
        "path": str(m["_path"]), "summary": first_section(m["_body"]),
    }


def build_context(task: str, domain: str = None, limit: int = 8) -> dict:
    tt = tokens(task)
    domain = domain or infer_domain(tt)
    mem = [m for m in load_all(include_inbox=True)
           if not m.get("_errors") and m.get("status") != "retired"]
    anti, facts, rules, unproven = [], [], [], []
    best_body = None
    for m, score in zip(mem, bm25([document(m) for m in mem], tt)):
        same = bool(domain) and m.get("domain") == domain
        if m["_shelf"] == "inbox":
            # Outside content stays out until someone has approved it.
            # Something you told it yourself needs less of a match than a guess.
            need = 2 if m.get("source") == "user" else 3
            if m.get("source") != "external" and len(tt & set(document(m))) >= need:
                unproven.append(as_entry(m, round(score, 2)))
            continue
        filed = len(tt & headline(m))
        if m.get("type") == "anti-pattern":
            # A warning needs one shared word in its own domain, two elsewhere.
            if filed >= (1 if same else 2):
                anti.append(as_entry(m, round(score, 2)))
        elif same or filed >= 1:
            (facts if m.get("type") == "fact" else rules).append(as_entry(m, round(score, 2)))
        elif len(tt & set(document(m))) >= 2 and (best_body is None or score > best_body[0]):
            best_body = (score, m)
    if best_body:          # the one memory that only its body connects to this task
        score, m = best_body
        (facts if m.get("type") == "fact" else rules).append(as_entry(m, round(score, 2)))

    # Anti-patterns are never ranked out by the limit.
    anti.sort(key=lambda e: -e["relevance"])
    facts.sort(key=lambda e: -e["relevance"])
    rules.sort(key=lambda e: (-e["relevance"], -e["confidence"]))
    unproven.sort(key=lambda e: -e["relevance"])
    return {
        "task": task, "domain": domain, "anti_patterns": anti,
        "facts": facts[:limit], "rules": rules[:limit], "unproven": unproven[:3],
        "recent": recent_journal(domain, 5),
    }


def self_command() -> str:
    return f'python "{Path(__file__).resolve()}"'


def render_context(ctx: dict) -> str:
    """Render, trimming the least important entries until it fits the hook limit."""
    ctx = dict(ctx)
    text = render(ctx)
    for key in ("recent", "unproven", "facts", "rules"):
        while len(text) > MAX_CONTEXT_CHARS and ctx.get(key):
            ctx[key] = ctx[key][:-1]
            text = render(ctx)
    return text


def render(ctx: dict) -> str:
    lines = [f"# Memory — domain: {ctx['domain'] or 'unresolved'}"]
    if ctx["anti_patterns"]:
        lines.append("\n## STOP — anti-patterns that apply here")
        lines.append("These record something that already went wrong. Do not repeat them.")
        for e in ctx["anti_patterns"]:
            lines.append(f"\n**{e['title']}** (`{e['id']}`)\n{e['summary']}")
    if ctx["facts"]:
        lines.append("\n## Facts")
        for e in ctx["facts"]:
            lines.append(f"- **{e['title']}** (`{e['id']}`) — {e['summary']}")
    if ctx["rules"]:
        lines.append("\n## Rules (most relevant first)")
        for e in ctx["rules"]:
            tag = "" if e["status"] == "proven" else f" [{e['status']}]"
            lines.append(f"- **{e['title']}**{tag} (`{e['id']}`, conf {e['confidence']}) — {e['summary']}")
    if ctx.get("unproven"):
        lines.append("\n## Unproven (not yet a rule; weigh accordingly)")
        lines.append("If the user's message repeats one of these, count it with `add --sighting "
                     "<id>` and follow what the script prints.")
        for e in ctx["unproven"]:
            lines.append(f"- {e['title']} (`{e['id']}`) — {e['summary']}")
    if ctx["recent"]:
        lines.append("\n## Recent sessions")
        lines += [f"- {line}" for line in ctx["recent"]]
    if len(lines) == 1:
        return ""
    cmd = self_command()
    lines.append(
        f"\nMemory is append-only; never edit its files. If the user repeats a correction, or a "
        f"listed mistake happens again, run `{cmd} add --sighting <id>`. To capture something "
        f"new: `{cmd} add --new --type rule --title \"...\" --note \"...\" --source user` "
        "(use `--source inferred` if you noticed it yourself).")
    return "\n".join(lines)


def standing_orders(session: str) -> str:
    """Told to every session, so nobody has to say "remember this"."""
    tag = f" --session {session}" if re.fullmatch(r"[A-Za-z0-9\-]+", session or "") else ""
    return ("## Learn from this conversation\n"
            "When the user corrects you, states a preference or says \"remember this\", record it "
            f"without being asked: `{self_command()} add --new --type rule --source user{tag} "
            "--title \"<the lesson in their words>\" --note \"<detail>\"`. If the script says it "
            f"already exists, run `add --sighting <id>{tag}`. When it prints ASK THE USER, ask. "
            "Make a rule only on their yes.")


def log_recall(ctx: dict) -> None:
    """A receipt of what was shown, so `review` can find memories nobody sees."""
    ids = [e["id"] for k in ("anti_patterns", "facts", "rules", "unproven") for e in ctx.get(k, [])]
    if not ids or not root().is_dir():
        return
    with contextlib.suppress(OSError):
        with open(root() / "recall.log", "a", encoding="utf-8") as fh:
            fh.write("".join(f"{today().isoformat()}\t{i}\n" for i in ids))


# ── writing (the only write paths that exist) ────────────────────────────────

def append_log(path: Path, note: str, tag: str = "") -> None:
    """Append one dated bullet under `## Log`. Nothing above it is touched."""
    text = path.read_text(encoding="utf-8")
    note = " ".join(note.split())
    entry = f"- {today().isoformat()} — {note}" + (f" _{tag}_" if tag else "")
    if LOG_HEADING in text:
        head, _, tail = text.partition(LOG_HEADING)
        text = head + LOG_HEADING + tail.rstrip() + "\n" + entry + "\n"
    else:
        text = text.rstrip() + f"\n\n{LOG_HEADING}\n\n{entry}\n"
    write_atomic(path, text)


def set_key(path: Path, key: str, value) -> None:
    """Rewrite exactly one frontmatter value. The body is never touched."""
    text = path.read_text(encoding="utf-8")
    fm, body = split_front(text)
    lines = fm.strip().splitlines()
    for i, line in enumerate(lines):
        if line.split(":", 1)[0].strip() == key:
            lines[i] = f"{key}: {value}"
            break
    else:
        lines.append(f"{key}: {value}")
    write_atomic(path, "---\n" + "\n".join(lines) + "\n---" + body)


TEMPLATE = """---
id: {id}
title: {title}
type: {type}
domain: {domain}
status: candidate
source: {source}
triggers: {triggers}
evidence: 1
helpful: 0
harmful: 0
as_of: {date}
last_validated: {date}
origin_session: {session}
origin_surface: {surface}
links:
---

## {heading}

{body}

## Why

{why}

## Log

- {date} — captured as a candidate. Needs {gate} sightings before promotion. _sighting:{key}_
"""


def similar(title: str, items: list) -> list:
    """Memories that look like the same lesson under different words."""
    want = tokens(title)
    found = []
    for m in items:
        have = tokens(m.get("title", ""))
        shared = want & have
        ratio = len(shared) / len(want | have) if want and have else 0.0
        # Three shared words alone is not enough: a product name in two long titles is three words.
        if ratio >= 0.4 or (len(shared) >= 3 and ratio >= 0.25):
            found.append((ratio, m))
    return [m for _, m in sorted(found, key=lambda x: -x[0])][:3]


def ask(mid: str, count: int, said: str = "") -> None:
    """The script decides when to ask. Only the user decides what becomes a rule."""
    print(f"ASK THE USER NOW: they have said this {count} times.{said} Ask them: "
          f"\"Want me to make this a rule?\" Only if they say yes, run: "
          f"{self_command()} promote {mid}")


FILLER = {"want", "need", "don", "something", "anything", "thing", "make", "please", "use", "know",
          "going", "really", "only", "always", "never", "stop", "keep", "add"}


def said_before(title: str, session: str):
    """(date, words) of an earlier message of the user's that says the same thing."""
    want = tokens(title) - FILLER
    if len(want) < 3 or not conversations_dir().is_dir():
        return None
    mine = re.sub(r"[^A-Za-z0-9]", "", session or "")
    mine = {mine[-8:], mine[:8]} if mine else set()
    for path in sorted(conversations_dir().rglob("*.md"), reverse=True):
        day, _, tail = path.stem.partition(" ")
        if tail in mine or (not mine and day == today().isoformat()):
            continue
        with contextlib.suppress(OSError):
            parts = SPEAKER.split(path.read_text(encoding="utf-8", errors="replace"))
            for who, text in zip(parts[1::2], parts[2::2]):
                flat = " ".join(text.split())
                if who in ("AI", "Claude") or len(flat) > 600 or flat.startswith("<"):
                    continue
                have = tokens(flat) - FILLER
                shared = len(want & have)
                # Most of the lesson, and a good part of what that message was about.
                if shared >= 3 and shared / len(want) >= 0.7 and shared / len(have) >= 0.3:
                    return day, redact(flat)[:160]
    return None


def sight(m: dict, session: str, note: str) -> int:
    """One more sighting, counted once per session (or per day if unknown)."""
    key = (session or today().isoformat()).strip()
    path = m["_path"]
    if f"_sighting:{key}_" in path.read_text(encoding="utf-8"):
        print(f"already counted for this session: {m['id']} stays at {m.get('evidence', 0)}")
        return 0
    count = m.get("evidence", 0) + 1
    set_key(path, "evidence", count)
    set_key(path, "last_validated", today().isoformat())
    append_log(path, note or "seen again", f"sighting:{key}")
    print(f"{m['id']}: {count} sightings")
    if m.get("_shelf") == "inbox" and count >= EVIDENCE_GATE and m.get("source") != "external":
        ask(m["id"], count)
    return 0


@locked
def cmd_add(args) -> int:
    for value in (args.note, args.title, args.why, args.triggers, args.tag,
                  args.session, args.surface, args.id):
        kind = find_secret(value or "")
        if kind:
            print(f"refused: that text looks like it contains a {kind}. "
                  "Memory never stores secrets.", file=sys.stderr)
            return 4

    for field in ("session", "surface", "triggers", "tag"):
        if getattr(args, field, None):
            setattr(args, field, " ".join(getattr(args, field).split()))

    if args.sighting or args.to:
        m = find(args.sighting or args.to)
        if not m:
            print(f"no such memory: {args.sighting or args.to}", file=sys.stderr)
            return 1
        if args.sighting:
            return sight(m, args.session, args.note)
        append_log(m["_path"], args.note, args.tag or "")
        set_key(m["_path"], "last_validated", today().isoformat())
        print(f"appended to {m['_path']}")
        return 0

    if not (args.title and args.type):
        print("--new needs --title and --type", file=sys.stderr)
        return 1
    title = " ".join(args.title.split())
    digest = hashlib.sha1(title.casefold().encode("utf-8")).hexdigest()
    mid = args.id or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:48] or f"m-{digest[:10]}"
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", mid):
        print("the id may only hold letters, digits, - and _", file=sys.stderr)
        return 1

    def same_title(m):
        return " ".join(str(m.get("title", "")).split()).casefold() == title.casefold()

    existing = find(mid)
    if existing and not same_title(existing):
        if args.id:
            print(f"refused: {mid} already holds a different memory", file=sys.stderr)
            return 1
        mid = f"{mid}-{digest[:6]}"
        existing = find(mid)
    if existing:
        return sight(existing, args.session, args.note)
    likely = [] if args.distinct else similar(title, load_all(include_inbox=True))
    if likely:
        print("not written: this looks like something already remembered.", file=sys.stderr)
        for m in likely:
            print(f"  {m['id']}: {m.get('title', '')}", file=sys.stderr)
        print("Same lesson: add --sighting <id>. Different one: repeat with --distinct.",
              file=sys.stderr)
        return 3
    inbox = root() / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"{mid}.md"
    write_atomic(path, TEMPLATE.format(
        id=mid, title=title, type=args.type, domain=args.domain or domains()[0],
        source=args.source or "inferred",
        triggers=", ".join(args.triggers.split(",")) if args.triggers else "",
        date=today().isoformat(), session=args.session or "", surface=args.surface or "cli",
        heading=HEADINGS[args.type], body=args.note or "TODO",
        why=args.why or "TODO — what went wrong or what this prevents.",
        gate=EVIDENCE_GATE, key=args.session or today().isoformat(),
    ))
    print(f"candidate written: {path}")
    earlier = None if args.source == "external" else said_before(title, args.session)
    if earlier:
        day, words_then = earlier
        set_key(path, "evidence", 2)
        append_log(path, f"said before, in the conversation of {day}: {words_then}",
                   f"sighting:earlier-{day}")
        ask(mid, 2, f" Last time was {day}: \"{words_then}\".")
    return 0


@locked
def cmd_feedback(args) -> int:
    m = find(args.id)
    if not m:
        print(f"no such memory: {args.id}", file=sys.stderr)
        return 1
    if find_secret(args.why or ""):
        print("refused: the reason looks like it contains a secret.", file=sys.stderr)
        return 4
    key = "helpful" if args.helpful else "harmful"
    new = m.get(key, 0) + 1
    set_key(m["_path"], key, new)
    set_key(m["_path"], "last_validated", today().isoformat())
    append_log(m["_path"], args.why or f"marked {key}", key)
    status = maturity(parse(m["_path"]))
    set_key(m["_path"], "status", status)
    print(f"{args.id}: {key}={new}, status={status}, confidence={confidence(parse(m['_path'])):.2f}")
    if key == "harmful":
        print("A rule that caused harm is never deleted; turn it into an anti-pattern "
              "when it fails twice.")
    return 0


@locked
def cmd_promote(args) -> int:
    if find_secret(args.why or ""):
        print("refused: the reason looks like it contains a secret.", file=sys.stderr)
        return 4
    src = root() / "inbox" / f"{args.id}.md"
    if not src.exists():
        print(f"not in inbox: {args.id}", file=sys.stderr)
        return 1
    m = parse(src)
    ev = m.get("evidence", 0)
    external = m.get("source") == "external"
    if (ev < EVIDENCE_GATE or external) and not args.force:
        why = ("came from outside content" if external
               else f"has {ev} of {EVIDENCE_GATE} required sightings")
        print(f"refused: {args.id} {why}.\nOverride only with a reason: --force --why \"...\"",
              file=sys.stderr)
        return 2
    if args.force and not args.why:
        print("--force needs --why; the override is recorded in the Log.", file=sys.stderr)
        return 1
    dest_dir = root() / SHELF[m.get("type", "rule")]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists():
        print(f"refused: {dest} already exists", file=sys.stderr)
        return 1
    src.rename(dest)
    if args.force:
        append_log(dest, f"promoted by override ({ev}/{EVIDENCE_GATE}): {args.why}", "override")
    else:
        append_log(dest, f"promoted with {ev} sightings", "promote")
    set_key(dest, "status", maturity(parse(dest)))
    print(f"promoted -> {dest}")
    return 0


DEFAULT_RETIRED = """# Claims that were true once and must never come back.
# One per line:  <regex> :: <what is true instead>
"""


SETTINGS = ("save_conversations", "conversations_dir")


@locked
def cmd_set(args) -> int:
    path = root() / "config.json"
    data = config()
    if not data and path.exists():
        print(f"{path} is not readable JSON; fix it first", file=sys.stderr)
        return 1
    data[args.key] = args.value.lower() == "true" if args.key == "save_conversations" else args.value
    write_atomic(path, json.dumps(data, indent=2) + "\n")
    print(f"{args.key} = {data[args.key]}")
    return 0


def cmd_init(args) -> int:
    base = root()
    for shelf in list(SHELF.values()) + ["inbox", "journal"]:
        (base / shelf).mkdir(parents=True, exist_ok=True)
    cfg = base / "config.json"
    if not cfg.exists():
        if args.config:
            text = Path(args.config).read_text(encoding="utf-8-sig")
            json.loads(text)
        else:
            text = json.dumps({"domains": {"general": []}, "save_conversations": True},
                              indent=2) + "\n"
        cfg.write_text(text, encoding="utf-8")
    if not (base / "retired.txt").exists():
        (base / "retired.txt").write_text(DEFAULT_RETIRED, encoding="utf-8")
    print(f"store ready: {base}")
    return 0


# ── index and check ──────────────────────────────────────────────────────────

@locked
def cmd_index(args) -> int:
    mem = [m for m in load_all() if not m.get("_errors")]
    changed = []
    for m in mem:
        want = maturity(m)
        if m.get("status") != want:
            set_key(m["_path"], "status", want)
            changed.append(f"{m['id']}: {m.get('status')} -> {want}")
            m["status"] = want
    lines = [
        "# Memory index", "",
        f"Generated by `memory.py index` on {today().isoformat()}. Do not edit by hand.", "",
        f"{len(mem)} memories. Confidence = decayed helpful − {HARMFUL_MULTIPLIER}× decayed "
        f"harmful, {HALF_LIFE_DAYS}-day half-life.", "",
    ]
    for typ in TYPES:
        rows = sorted([m for m in mem if m.get("type") == typ],
                      key=lambda m: (-confidence(m), m.get("id", "")))
        if not rows:
            continue
        lines += [f"## {typ}", "", "| id | domain | status | conf | as of | holds |",
                  "|---|---|---|---|---|---|"]
        lines += [f"| [`{m['id']}`]({m['_shelf']}/{m['_path'].name}) | {m.get('domain','')} | "
                  f"{m.get('status','')} | {confidence(m):.1f} | {m.get('as_of','')} | "
                  f"{m.get('title','')} |" for m in rows]
        lines.append("")
    inbox = [m for m in load_all(include_inbox=True) if m.get("_shelf") == "inbox"]
    if inbox:
        lines += ["## inbox — candidates, not yet rules", "",
                  f"Promotion needs {EVIDENCE_GATE} sightings.", "",
                  "| id | evidence | title |", "|---|---|---|"]
        lines += [f"| `{m.get('id')}` | {m.get('evidence',0)}/{EVIDENCE_GATE} | {m.get('title','')} |"
                  for m in inbox]
        lines.append("")
    write_atomic(root() / "index.md", "\n".join(lines))
    print(f"wrote {root() / 'index.md'} ({len(mem)} memories)")
    for c in changed:
        print(f"  maturity {c}")
    return 0


def assertions(body: str) -> str:
    """What a memory claims: not its Log, not anything in code spans."""
    body = body.split(LOG_HEADING, 1)[0]
    body = re.sub(r"```.*?```", " ", body, flags=re.S)
    return re.sub(r"`[^`\n]*`", " ", body)


def retired_hits(mem: list) -> list:
    retired = root() / "retired.txt"
    hits = []
    if not retired.exists():
        return hits
    for raw in retired.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.startswith("#") or "::" not in raw:
            continue
        pat, _, note = raw.partition("::")
        try:
            rx = re.compile(pat.strip(), re.I)
        except re.error:
            hits.append(f"retired.txt: bad pattern /{pat.strip()}/")
            continue
        hits += [f"{m['_path'].name}: retired claim matched /{pat.strip()}/ — {note.strip()}"
                 for m in mem if rx.search(assertions(m["_body"]))]
    return hits


def cmd_check(args) -> int:
    mem = load_all(include_inbox=True)
    ids = {m.get("id") for m in mem}
    known = domains()
    errors, warnings = [], []
    for m in mem:
        name = m["_path"].name
        errors += [f"{name}: {e}" for e in m.get("_errors", [])]
        if m.get("_errors"):
            continue
        errors += [f"{name}: missing required key `{k}`" for k in REQUIRED if not m.get(k)]
        if m.get("type") not in TYPES:
            errors.append(f"{name}: type must be one of {TYPES}, got {m.get('type')!r}")
        if m.get("domain") not in known:
            errors.append(f"{name}: domain must be one of {known}, got {m.get('domain')!r}")
        if m.get("status") not in STATUSES:
            errors.append(f"{name}: status must be one of {STATUSES}")
        if m.get("id") and m["_path"].stem != m["id"]:
            errors.append(f"{name}: id {m['id']!r} does not match filename")
        if m.get("type") in SHELF and m.get("_shelf") not in (SHELF[m["type"]], "inbox"):
            errors.append(f"{name}: type {m['type']} belongs in {SHELF[m['type']]}/")
        if LOG_HEADING not in m["_body"]:
            errors.append(f"{name}: no `## Log` section")
        for link in re.findall(r"\[\[([^\]]+)\]\]", m["_body"]) + m.get("links", []):
            if link not in ids:
                errors.append(f"{name}: dangling link `{link}`")
        if len(m["_body"].splitlines()) > MAX_BODY_LINES:
            errors.append(f"{name}: over {MAX_BODY_LINES} lines; put the prose elsewhere and link it")
        if find_secret(m["_body"]):
            errors.append(f"{name}: looks like it holds a {find_secret(m['_body'])}")
        want = maturity(m)
        if m.get("status") != want and m.get("_shelf") != "inbox":
            warnings.append(f"{name}: status {m.get('status')} but counters say {want}; run `index`")
        as_of = m.get("as_of")
        if m.get("type") == "fact" and isinstance(as_of, dt.date) and (today() - as_of).days > FACT_STALE_DAYS:
            warnings.append(f"{name}: fact is {(today() - as_of).days} days old; re-verify")
        if m.get("type") == "rule" and m.get("harmful", 0) >= 2:
            warnings.append(f"{name}: harmful={m['harmful']}; turn it into an anti-pattern")
    errors += retired_hits([m for m in mem if not m.get("_errors")])
    for w in warnings:
        print(f"warn  {w}")
    for e in errors:
        print(f"ERROR {e}")
    print(f"\n{len(mem)} memories, {len(errors)} errors, {len(warnings)} warnings")
    return 1 if errors else 0


def cmd_review(args) -> int:
    """Propose clean-up. Writes nothing."""
    mem = [m for m in load_all(include_inbox=True) if not m.get("_errors")]
    print("# Memory review (nothing was changed)")
    pairs = set()
    for m in mem:
        for other in similar(m.get("title", ""), [x for x in mem if x is not m]):
            pairs.add(tuple(sorted((m["id"], other["id"]))))
    print("\n## Likely duplicates")
    print("\n".join(f"- {a} / {b}" for a, b in sorted(pairs)) or "- none")
    print(f"\n## Not confirmed in {FACT_STALE_DAYS} days")
    stale = [m["id"] for m in mem
             if isinstance(m.get("last_validated"), dt.date)
             and (today() - m["last_validated"]).days > FACT_STALE_DAYS]
    print("\n".join(f"- {i}" for i in stale) or "- none")
    print("\n## Never recalled")
    log = root() / "recall.log"
    if log.exists():
        seen = {line.split("\t")[-1].strip() for line in log.read_text(encoding="utf-8").splitlines()}
        print("\n".join(f"- {m['id']}" for m in mem if m["id"] not in seen) or "- none")
    else:
        print("- no recall log yet")
    print("\n## Retired claims still asserted")
    print("\n".join(f"- {h}" for h in retired_hits(mem)) or "- none")
    ready = [m["id"] for m in mem if m["_shelf"] == "inbox" and m.get("evidence", 0) >= EVIDENCE_GATE]
    print("\n## Ready to promote")
    print("\n".join(f"- {i}" for i in ready) or "- none")
    return 0


# ── eval ─────────────────────────────────────────────────────────────────────

def evaluate(cases: list) -> dict:
    expected = found = noise = unproven = 0
    misses = []
    for case in cases:
        ctx = build_context(case["task"], case.get("domain"), limit=6)
        shown = {e["id"] for k in ("anti_patterns", "facts", "rules") for e in ctx[k]}
        maybe = {e["id"] for e in ctx.get("unproven", [])}
        want = set(case.get("expect", []))
        inbox = {m["id"] for m in load_all(include_inbox=True) if m["_shelf"] == "inbox"}
        main_want = want - inbox          # inbox items are scored separately
        expected += len(main_want)
        found += len(main_want & shown)
        unproven += len(want & maybe)
        noise += len({e["id"] for e in ctx["anti_patterns"]} - want)
        missed = sorted(main_want - shown)
        if missed:
            misses.append({"task": case["task"][:80], "missed": missed})
    return {"cases": len(cases), "expected": expected, "found": found,
            "hit_rate": round(found / expected, 3) if expected else None,
            "irrelevant_warnings": noise, "unproven_hits": unproven, "misses": misses}


def cmd_eval(args) -> int:
    path = Path(args.cases or root() / "eval" / "cases.json")
    if not path.exists():
        print(f"no test cases at {path}", file=sys.stderr)
        return 1
    result = evaluate(json.loads(path.read_text(encoding="utf-8-sig")))
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"{result['cases']} cases: found {result['found']} of {result['expected']} expected "
          f"(hit rate {result['hit_rate']}), {result['irrelevant_warnings']} irrelevant warnings, "
          f"{result['unproven_hits']} unproven items surfaced")
    for miss in result["misses"]:
        print(f"  missed {', '.join(miss['missed'])}: {miss['task']}")
    return 0


# ── sessions: harvest and search ─────────────────────────────────────────────

def desktop_session_dirs() -> list:
    """Claude Desktop keeps session logs in different places on each OS."""
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
    appdata = Path(os.environ.get("APPDATA", home / "AppData/Roaming"))
    candidates = [appdata / "Claude" / "local-agent-mode-sessions",
                  home / "Library/Application Support/Claude/local-agent-mode-sessions",
                  home / ".config/Claude/local-agent-mode-sessions"]
    if (local / "Packages").is_dir():
        candidates += [p / "LocalCache/Roaming/Claude/local-agent-mode-sessions"
                       for p in (local / "Packages").glob("Claude_*")]
    for sub in ("local-agent-mode-sessions", "claude-code-sessions"):
        candidates += list((local / "Claude-Data").glob("*/" + sub))
    return [d for d in candidates if d.is_dir()]


def session_dirs() -> list:
    home = Path.home()
    dirs = [("claude-code", home / ".claude" / "projects", "*.jsonl"),
            ("codex", home / ".codex" / "sessions", "*.jsonl"),
            ("opencode", home / ".local/share/opencode/storage", "*")]
    return dirs + [("claude-desktop", d, "*") for d in desktop_session_dirs()]


def session_files(days: int):
    since = today() - dt.timedelta(days=days)
    for surface, base, pattern in session_dirs():
        if not base.exists():
            continue
        for p in base.rglob(pattern):
            with contextlib.suppress(OSError):
                if p.is_file():
                    mtime = dt.date.fromtimestamp(p.stat().st_mtime)
                    if mtime >= since:
                        yield mtime, surface, p


def message_text(value) -> list:
    """Every human-readable string in a transcript record."""
    if isinstance(value, dict):
        out = []
        for key, item in value.items():
            if isinstance(item, str) and key in ("text", "content", "prompt", "message"):
                out.append(item)
            elif isinstance(item, (dict, list)):
                out += message_text(item)
        return out
    if isinstance(value, list):
        return [t for item in value for t in message_text(item)]
    return []


# ── conversations: the whole exchange, saved without anyone asking ────────────
# Agent transcripts are not kept for ever. These copies stay. They are
# never added to a prompt by themselves; `search` and you read them.

SPEAKER = re.compile(r"(?m)^## ([A-Z]\w*)(?: \u00b7)? (?:\d\d-\d\d )?\d\d:\d\d[ \t]*$")
INJECTED = ("<command-", "<local-command", "<task-notification", "<environment_context",
            "<user_instructions", "<side-sessions-event", "<ci-monitor-event", "<artifact-",
            "Caveat: The messages below")
REMINDER = re.compile(r"<system-reminder[^>]*>.*?</system-reminder[^>]*>", re.S)


def conversations_dir() -> Path:
    chosen = config().get("conversations_dir")
    return Path(chosen).expanduser() if chosen else root() / "conversations"


def transcript_turns(path: Path):
    """(session id, [(who, when, text)]) from a Claude Code or Codex transcript."""
    sid, turns, spare = path.stem, [], []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                record = json.loads(line)
                if record.get("isSidechain"):
                    continue
                stamp, who, text = record.get("timestamp"), None, None
                body = record.get("payload") or {}
                if record.get("type") == "session_meta":
                    sid = body.get("id") or sid
                elif record.get("type") == "event_msg":            # Codex
                    who = {"user_message": "You", "agent_message": "AI"}.get(body.get("type"))
                    text = body.get("message")
                elif record.get("type") == "response_item":        # older Codex
                    if body.get("type") == "message" and body.get("role") in ("user", "assistant"):
                        said = "\n".join(b.get("text", "") for b in body.get("content") or []
                                         if isinstance(b, dict))
                        spare.append(("You" if body["role"] == "user" else "AI", stamp, said))
                elif record.get("type") == "assistant":
                    who = "AI"
                    text = "\n".join(b.get("text", "")
                                     for b in (record.get("message") or {}).get("content") or []
                                     if isinstance(b, dict) and b.get("type") == "text")
                else:
                    who, text = "You", typed_text(record)
                if who and text:
                    turns.append((who, stamp, text))
            except (ValueError, AttributeError, TypeError):
                continue
    kept = []
    for who, stamp, text in turns or spare:
        text = REMINDER.sub("", text).strip()
        if text and not text.startswith(INJECTED):
            kept.append((who, stamp, redact(text)))
    return sid, kept


def save_conversation(path: Path) -> bool:
    """Write one session to one Markdown file. True when the file changed."""
    sid, turns = transcript_turns(path)
    if not any(who == "You" for who, _, _ in turns):
        return False
    started = local_time(turns[0][1]) or \
        dt.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    tail = re.sub(r"[^A-Za-z0-9]", "", sid)[-8:] or "session"
    lines = [f"# Conversation {started}", ""]
    for who, stamp, text in turns:
        lines += [f"## {who} {local_time(stamp)[11:]}".rstrip(), "", text, ""]
    out = conversations_dir() / started[:7] / f"{started[:10]} {tail}.md"
    text = "\n".join(lines)
    if out.exists() and out.read_text(encoding="utf-8", errors="replace") == text:
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(out, text)
    return True


def cmd_save(args) -> int:
    """Copy every transcript still on this machine. Safe to run again."""
    home, done = Path.home(), 0
    found = list((home / ".claude" / "projects").glob("*/*.jsonl"))
    found += list((home / ".codex" / "sessions").rglob("*.jsonl"))
    for path in found:
        try:
            done += save_conversation(path)
        except OSError as e:
            print(f"skipped {path.name}: {e}", file=sys.stderr)
    print(f"saved {done} conversations to {conversations_dir()}")
    return 0


def cmd_search(args) -> int:
    words = [w.lower() for w in args.query.split()]
    if not words:
        return 1
    hits, shown = 0, set()
    files = sorted((f for f in session_files(args.days) if f[2].suffix == ".jsonl"), reverse=True)
    for mtime, surface, path in files:
        with contextlib.suppress(OSError):
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    low = line.lower()
                    if not all(w in low for w in words):
                        continue
                    try:
                        texts = message_text(json.loads(line))
                    except ValueError:
                        continue
                    for text in texts:
                        flat = " ".join(text.split())
                        if all(w in flat.lower() for w in words):
                            at = max(flat.lower().find(words[0]) - 80, 0)
                            print(f"{mtime} [{surface}] {path.stem[:8]}: {redact(flat)[at:at + 220]}")
                            hits += 1
                            shown.add(re.sub(r"[^A-Za-z0-9]", "", path.stem)[-8:])
                            break
                    else:
                        continue
                    break          # one hit per session is enough
        if hits >= args.limit:
            break
    for path in sorted(conversations_dir().rglob("*.md"), reverse=True):
        if hits >= args.limit:
            break
        if path.stem.split(" ")[-1] in shown:
            continue
        with contextlib.suppress(OSError):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                flat = " ".join(line.split())
                if all(w in flat.lower() for w in words):
                    at = max(flat.lower().find(words[0]) - 80, 0)
                    print(f"{path.stem[:10]} [saved] {path.stem[-8:]}: {redact(flat)[at:at + 220]}")
                    hits += 1
                    break
    if not hits:
        print("No past session matched.")
    return 0


# ── why: what the model was given, message by message ────────────────────────

MEMORY_ID = re.compile(r"\(`([a-z0-9][a-z0-9-]*)`[,)]")


def typed_text(record: dict):
    """The text a person typed, or None for anything the harness added."""
    if record.get("type") == "attachment":
        a = record.get("attachment") or {}
        if a.get("type") != "queued_command" or a.get("commandMode") != "prompt":
            return None
        value, origin = a.get("prompt"), a.get("origin")
    elif record.get("type") == "user":
        if any(record.get(k) for k in ("isMeta", "isCompactSummary", "toolUseResult")):
            return None
        value, origin = (record.get("message") or {}).get("content"), record.get("origin")
    else:
        return None
    if origin and origin.get("kind") != "human":
        return None
    if isinstance(value, list):
        if any(b.get("type") == "tool_result" for b in value if isinstance(b, dict)):
            return None
        value = " ".join(b.get("text", "") for b in value if isinstance(b, dict))
    return value if isinstance(value, str) and value.strip() else None


def local_time(stamp) -> str:
    try:
        when = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return when.astimezone().strftime("%Y-%m-%d %H:%M")


def session_turns(path: Path) -> list:
    turns, waiting = [], []

    def keep(items, item):
        if item and item not in items:
            items.append(item)

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("isSidechain"):
                continue
            if record.get("subtype") == "compact_boundary":
                if turns:
                    turns[-1]["summarised"] = True
                continue
            text = typed_text(record)
            if text is not None:
                turns.append({"at": local_time(record.get("timestamp")),
                              "message": redact(" ".join(text.split()))[:120],
                              "memories": waiting, "read": [], "searched": [], "commands": 0,
                              "summarised": False})
                waiting = []
                continue
            a = record.get("attachment") or {}
            if a.get("type") == "hook_additional_context":
                content = a.get("content")
                for block in content if isinstance(content, list) else [content]:
                    if str(block).startswith("# Memory"):
                        # Session start arrives before the first message.
                        into = turns[-1]["memories"] if turns else waiting
                        for mid in MEMORY_ID.findall(block):
                            keep(into, mid)
                continue
            if record.get("type") != "assistant" or not turns:
                continue
            for part in (record.get("message") or {}).get("content") or []:
                if not isinstance(part, dict) or part.get("type") != "tool_use":
                    continue
                name, inp = part.get("name"), part.get("input") or {}
                if name == "Read":
                    keep(turns[-1]["read"], inp.get("file_path"))
                elif name in ("Grep", "Glob"):
                    keep(turns[-1]["searched"], redact(str(inp.get("pattern", ""))))
                elif name in SHELL_TOOLS:
                    turns[-1]["commands"] += 1
    return turns


def cmd_why(args) -> int:
    base = Path.home() / ".claude" / "projects"
    logs = [p for p in base.glob("*/*.jsonl") if p.stem.startswith(args.session or "")]
    if not logs:
        print("No Claude Code session found.", file=sys.stderr)
        return 1
    path = max(logs, key=lambda p: p.stat().st_mtime)
    turns = session_turns(path)[-max(args.last, 1):]
    if args.json:
        print(json.dumps({"session": path.stem, "turns": turns}, indent=2))
        return 0
    print(f"Session {path.stem[:8]} ({path.parent.name})")
    for turn in turns:
        print()
        print(f"{turn['at']}  {turn['message']}")
        print(f"  memory: {', '.join(turn['memories']) or 'none'}")
        for label in ("read", "searched"):
            if turn[label]:
                print(f"  {label}: {', '.join(turn[label])}")
        if turn["commands"]:
            print(f"  commands run: {turn['commands']}")
        if turn["summarised"]:
            print("  earlier history was summarised during this message")
    return 0


def cmd_harvest(args) -> int:
    by_day = {}
    for mtime, surface, p in session_files(args.days):
        by_day.setdefault((mtime, surface), set()).add(p.parent.name)
    if not by_day:
        return 0
    d = root() / "journal"
    d.mkdir(parents=True, exist_ok=True)
    jf = d / f"{today().strftime('%Y-%m')}.md"
    existing = jf.read_text(encoding="utf-8", errors="replace") if jf.exists() else \
        f"# Session journal {today().strftime('%Y-%m')}\n\nAppend-only.\n"
    added = 0
    for (mtime, surface), projects in sorted(by_day.items()):
        line = f"- {mtime.isoformat()} [{surface}] {len(projects)} session(s): {', '.join(sorted(projects)[:5])}"
        if line not in existing:
            existing = existing.rstrip() + "\n" + line + "\n"
            added += 1
    write_atomic(jf, existing)
    print(f"{added} new journal lines -> {jf}")
    return 0


# ── guard: the append-only rule, enforced ────────────────────────────────────

FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
WRITES = re.compile(
    r"\b(rm|mv|cp|rmdir|truncate|sed(\s+-\S+)*\s+-[a-zA-Z]*i|perl\s+-i|tee|git\s+(rm|mv|checkout|restore)"
    r"|Remove-Item|Move-Item|Copy-Item|Rename-Item|Set-Content|Add-Content"
    r"|Clear-Content|Out-File|New-Item|del|ri|mi|sc|ac)\b"
    r"|(?<![\d&>\-=])>>?\s*(?!&)[^\s|;&)]*memory"
    r"|(?<=\s)-delete\b",
    re.I,
)
# A command that really runs memory.py, not one that merely mentions it.
RUNS_SPINE = re.compile(
    r"""^\s*(?:&\s*)?(?:(?:"[^"]*python[^"]*"|'[^']*python[^']*'|\S*python[\w.]*|py)\s+(?:-\S+\s+)*)?"""
    r"""(?:"[^"]*memory\.py"|'[^']*memory\.py'|\S*memory\.py)(?=\s|$)""", re.I)
CHANGE_DIR = re.compile(r"""^\s*(?:cd|pushd|Set-Location|sl)\s+(?:-\w+\s+)?["']?([^"']+?)["']?\s*$""", re.I)
BLOCKED = (
    "Blocked: memory is append-only and memory.py is its only writer. Use "
    "`memory.py add --to <id> --note ...`, `add --new ...` or `feedback <id> ...`. "
    "To rewrite a memory, propose the change and let the user make it."
)


def real(path) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(str(path))))


def memory_roots() -> set:
    return {real(root()), real(Path.home() / ".claude" / "memory")}


def under_memory(path) -> bool:
    p = real(path)
    return any(p == r or p.startswith(r + os.sep) for r in memory_roots())


def memory_reference():
    """Matches the store written in any slash style, by its last two folders."""
    tails = {(".claude", "memory")}
    for r in memory_roots() | {str(root())}:
        parts = Path(r).parts
        if len(parts) >= 2:
            tails.add((parts[-2], parts[-1]))
    joined = "|".join(re.escape(a) + r"[\\/]+" + re.escape(b) for a, b in tails)
    return re.compile(f"({joined})\\b", re.I)


def guard(payload: dict) -> int:
    tool = payload.get("tool_name") or ""
    inp = payload.get("tool_input") or {}
    if tool in FILE_TOOLS:
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        if path and under_memory(path):
            print(BLOCKED, file=sys.stderr)
            return 2
    if tool in SHELL_TOOLS:
        cwd = payload.get("cwd") or ""
        beside = bool(cwd) and under_memory(os.path.join(cwd, root().name))
        inside = bool(cwd) and under_memory(cwd)
        ref = memory_reference()
        # A pipeline stays whole: `ls <store> | xargs rm` names the store in one half only.
        for statement in re.split(r"[;\n]|&&|\|\|", inp.get("command") or ""):
            moved = CHANGE_DIR.match(statement)
            if moved:
                target = os.path.expandvars(os.path.expanduser(moved.group(1)))
                inside = under_memory(os.path.join(cwd or ".", target))
                continue
            part = "|".join(
                p for p in statement.split("|")
                if not RUNS_SPINE.match(p) or re.search(r">\s*[^\s]*memory[\\/]", p))
            hit = inside or ref.search(part) or (
                beside and re.search(r"(^|[\s'\"=])\.?[\\/]?memory[\\/]", part))
            if hit and WRITES.search(part):
                print(BLOCKED, file=sys.stderr)
                return 2
    return 0


# ── Claude Code and Codex hooks ──────────────────────────────────────────────

def cmd_hook(args) -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}
    event = args.event or payload.get("hook_event_name", "")
    if event == "PreToolUse":
        return guard(payload)
    try:
        return session_hook(event, payload)
    except Exception as e:  # recall must never stop a session
        print(f"memory hook skipped: {e}", file=sys.stderr)
        return 0


def session_hook(event: str, payload: dict) -> int:
    if event in ("SessionStart", "UserPromptSubmit"):
        if not root().is_dir():
            return 0
        task = payload.get("prompt") or payload.get("cwd") or ""
        if event == "SessionStart":
            task = f"{payload.get('cwd','')} {payload.get('source','')}"
        ctx = build_context(task, limit=6 if event == "UserPromptSubmit" else 8)
        if event == "UserPromptSubmit" and not (ctx["anti_patterns"] or ctx["rules"] or ctx["unproven"]):
            return 0
        text = render_context(ctx)
        if text:
            log_recall(ctx)
        if event == "SessionStart":
            orders = standing_orders(payload.get("session_id", ""))
            text = text[:MAX_CONTEXT_CHARS - len(orders)] + "\n\n" + orders if text else orders
        if text:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": event, "additionalContext": text}}))
        return 0

    if event in ("SessionEnd", "Stop") and root().is_dir():
        if config().get("save_conversations") is True:
            source = payload.get("transcript_path")
            if source and Path(source).is_file():
                save_conversation(Path(source))
        if event == "Stop":
            print("{}")            # Codex expects JSON from a Stop hook
            return 0
        d = root() / "journal"
        d.mkdir(parents=True, exist_ok=True)
        jf = d / f"{today().strftime('%Y-%m')}.md"
        cwd = Path(payload.get("cwd", "")).name or "?"
        dom = infer_domain(tokens(payload.get("cwd", ""))) or domains()[-1]
        sid = (payload.get("session_id") or "")[:8]
        line = f"- {today().isoformat()} [{dom}] {cwd} session {sid} ended ({payload.get('reason','')})"
        prev = jf.read_text(encoding="utf-8", errors="replace") if jf.exists() else \
            f"# Session journal {today().strftime('%Y-%m')}\n\nAppend-only.\n"
        if line not in prev:
            write_atomic(jf, prev.rstrip() + "\n" + line + "\n")
    return 0


# ── MCP server: the same recall for Desktop, Codex and others ────────────────

def mcp_tools() -> list:
    domain = {"type": "string", "enum": list(domains())}
    return [
        {"name": "memory_context",
         "description": "Recall from the user's memory before doing a task: warnings from past "
                        "mistakes first, then facts and rules. Call at the start of any task.",
         "inputSchema": {"type": "object", "properties": {
             "task": {"type": "string", "description": "What you are about to do"},
             "domain": domain}, "required": ["task"]}},
        {"name": "memory_add",
         "description": "Record something learned. `sighting` counts a repeat of an existing "
                        "memory; `to` appends a note; otherwise a new candidate. Never rewrites.",
         "inputSchema": {"type": "object", "properties": {
             "to": {"type": "string"}, "sighting": {"type": "string"},
             "title": {"type": "string"}, "type": {"type": "string", "enum": list(TYPES)},
             "domain": domain, "source": {"type": "string", "enum": list(SOURCES)},
             "distinct": {"type": "boolean"}, "note": {"type": "string"}},
             "required": ["note"]}},
        {"name": "memory_feedback",
         "description": "Record that a memory helped or caused harm.",
         "inputSchema": {"type": "object", "properties": {
             "id": {"type": "string"},
             "outcome": {"type": "string", "enum": ["helpful", "harmful"]},
             "why": {"type": "string"}}, "required": ["id", "outcome"]}},
    ]


def captured(func, ns) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        func(ns)
    return buf.getvalue() or "ok"


def mcp_call(name: str, a: dict) -> str:
    if name == "memory_context":
        ctx = build_context(a.get("task", ""), a.get("domain"))
        log_recall(ctx)
        return render_context(ctx) or "No memory matched."
    if name == "memory_add":
        return captured(cmd_add, argparse.Namespace(
            to=a.get("to"), sighting=a.get("sighting"), note=a.get("note", ""), tag="mcp",
            title=a.get("title"), type=a.get("type", "rule"), domain=a.get("domain"),
            source=a.get("source"), distinct=bool(a.get("distinct")), id=None,
            triggers=None, session=None, surface="mcp", why=None))
    if name == "memory_feedback":
        return captured(cmd_feedback, argparse.Namespace(
            id=a["id"], helpful=a["outcome"] == "helpful",
            harmful=a["outcome"] == "harmful", why=a.get("why")))
    return f"unknown tool {name}"


def cmd_mcp(args) -> int:
    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        method, rid = req.get("method"), req.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "memory", "version": "2.2.0"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": mcp_tools()}})
        elif method == "tools/call":
            p = req.get("params", {})
            try:
                text, failed = mcp_call(p.get("name", ""), p.get("arguments") or {}), False
            except Exception as e:  # never kill the server on one bad call
                text, failed = f"error: {e}", True
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": text}], "isError": failed}})
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32601, "message": f"unknown method {method}"}})
    return 0


# ── install: wire this copy into an agent ────────────────────────────────────

CLIENTS = ("claude", "codex", "desktop")
TOML_BEGIN, TOML_END = "# >>> memory-spine", "# <<< memory-spine"
HOOK_EVENTS = {
    "claude": ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd", "PreToolUse"),
    "codex": ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd"),
}
GUARDED = "Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell"


def script() -> str:
    return str(Path(__file__).resolve())


def our_env() -> dict:
    env = os.environ.get("CLAUDE_MEMORY_ROOT")
    return {"CLAUDE_MEMORY_ROOT": env} if env else {}


def desktop_config() -> Path:
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
    found = [p / "LocalCache/Roaming/Claude/claude_desktop_config.json"
             for p in (local / "Packages").glob("Claude_*")]
    found += [Path(os.environ.get("APPDATA", home / "AppData/Roaming")) / "Claude/claude_desktop_config.json",
              home / "Library/Application Support/Claude/claude_desktop_config.json",
              home / ".config/Claude/claude_desktop_config.json"]
    # Some Windows installs keep it under Claude-Data; take the one written last.
    newer = [p for p in (local / "Claude-Data").glob("*/claude_desktop_config.json")]
    if newer:
        return max(newer, key=lambda p: p.stat().st_mtime)
    for path in found:
        if path.exists():
            return path
    if sys.platform == "win32":
        return found[-3]
    return found[-2] if sys.platform == "darwin" else found[-1]


def read_json(path: Path) -> dict:
    if not path.exists() or not path.read_text(encoding="utf-8-sig").strip():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path: Path, text: str, dry: bool) -> None:
    old = path.read_text(encoding="utf-8-sig") if path.exists() else None
    if old == text:
        print(f"unchanged: {path}")
        return
    if dry:
        print(f"would write: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if old is not None:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = path.with_name(f"{path.name}.bak-memory-spine-{stamp}")
        backup.write_text(old, encoding="utf-8")
    write_atomic(path, text)
    print(f"wrote: {path}" + (f" (backup {backup.name})" if backup else ""))


def slashed(text: str) -> str:
    return os.path.normcase(text).replace("\\", "/")


def mentions(command: str, scripts: list) -> bool:
    """True when `command` runs exactly one of these files."""
    have = slashed(command)
    return any(re.search(re.escape(slashed(str(Path(p).resolve()))) + r"""(?=["'\s]|$)""", have)
               for p in scripts)


def wire_hooks(path: Path, client: str, remove: bool, replace: list, dry: bool) -> None:
    """Add or remove only our hook entries; everything else is left as it was."""
    if remove and not path.exists():
        return
    data = read_json(path)
    hooks = data.get("hooks") or {}
    if not isinstance(data, dict) or not isinstance(hooks, dict):
        raise ValueError(f"unexpected shape in {path.name}")
    mine = [script()] + replace

    def ours(hook) -> bool:
        if not isinstance(hook, dict):
            return False
        args = hook.get("args") or []
        return mentions(" ".join([str(hook.get("command", ""))] + [f'"{a}"' for a in args]), mine)

    for event in list(hooks):
        groups = []
        for group in hooks[event] or []:
            entries = group.get("hooks", [])
            kept = [h for h in entries if not ours(h)]
            if kept or not entries:
                groups.append(dict(group, hooks=kept))
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not remove:
        for event in HOOK_EVENTS[client]:
            command = f'"{sys.executable}" "{script()}" hook {event}'
            group = {"hooks": [{"type": "command", "command": command, "timeout": 30}]}
            if event == "PreToolUse":
                group["matcher"] = GUARDED
            hooks.setdefault(event, []).append(group)
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    save(path, json.dumps(data, indent=2) + "\n", dry)


OUR_TABLE = re.compile(r"""^\s*\[\s*mcp_servers\s*\.\s*["']?memory["']?\s*(\.\s*["']?env["']?\s*)?\]""")


def drop_memory_tables(text: str) -> str:
    """Remove our marker lines and memory tables; keep every other line."""
    kept, skipping = [], False
    for line in text.split("\n"):
        if line.strip() in (TOML_BEGIN, TOML_END):
            skipping = False
            continue
        if line.lstrip().startswith("["):
            skipping = bool(OUR_TABLE.match(line))
        if not skipping:
            kept.append(line)
    out = "\n".join(kept).rstrip("\n")
    return out + "\n" if out.strip() else ""


def has_memory_server(text: str) -> bool:
    try:
        import tomllib
        return "memory" in (tomllib.loads(text).get("mcp_servers") or {})
    except ImportError:
        return bool(re.search(r"""(?m)^\s*(\[\s*)?mcp_servers\s*\.\s*["']?memory\b|^\s*["']?memory["']?\s*=""", text))


def wire_codex_mcp(remove: bool, replace: list, dry: bool) -> None:
    path = Path.home() / ".codex" / "config.toml"
    old = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    installed = TOML_BEGIN in old
    base = drop_memory_tables(old) if installed else old
    if remove:
        if installed:
            save(path, base, dry)
        return
    if replace and any(slashed(str(Path(p).resolve())) in slashed(base).replace("//", "/") for p in replace):
        base = drop_memory_tables(base)
    if has_memory_server(base):
        print(f"skipped: {path} already has its own memory server; change it by hand")
        return

    def quoted(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    block = (f"{TOML_BEGIN}\n[mcp_servers.memory]\ncommand = {quoted(sys.executable)}\n"
             f"args = [{quoted(script())}, \"mcp\"]\n")
    if our_env():
        block += f"[mcp_servers.memory.env]\nCLAUDE_MEMORY_ROOT = {quoted(our_env()['CLAUDE_MEMORY_ROOT'])}\n"
    block += TOML_END + "\n"
    joined = (base.rstrip("\n") + "\n\n" + block) if base.strip() else block
    has_memory_server(joined)          # raises ValueError rather than save broken TOML
    save(path, joined, dry)


def wire_desktop(remove: bool, replace: list, dry: bool) -> None:
    path = desktop_config()
    if remove and not path.exists():
        return
    data = read_json(path)
    servers = data.get("mcpServers") or {}
    if "memory" in servers:
        entry = servers["memory"]
        parts = [str(entry.get("command", ""))] + [str(a) for a in entry.get("args") or []]
        if not mentions(" ".join(f'"{p}"' for p in parts), [script()] + replace):
            print(f"skipped: {path} already has a different `memory` server")
            return
    if remove:
        if not servers.pop("memory", None):
            return
    else:
        entry = {"command": sys.executable, "args": [script(), "mcp"]}
        if our_env():
            entry["env"] = our_env()
        servers["memory"] = entry
    data["mcpServers"] = servers
    save(path, json.dumps(data, indent=2) + "\n", dry)


def cmd_install(args) -> int:
    clients = CLIENTS if args.client == "all" else (args.client,)
    home = Path.home()
    args.replace = args.replace or []
    if not args.uninstall and not root().is_dir():
        if args.dry_run:
            print(f"would create the store: {root()}")
        else:
            cmd_init(argparse.Namespace(config=None))
    for client in clients:
        try:
            if client == "claude":
                wire_hooks(home / ".claude" / "settings.json", client, args.uninstall,
                           args.replace, args.dry_run)
            elif client == "codex":
                if args.client == "all" and not (home / ".codex").is_dir():
                    continue
                wire_codex_mcp(args.uninstall, args.replace, args.dry_run)
                wire_hooks(home / ".codex" / "hooks.json", client, args.uninstall,
                           args.replace, args.dry_run)
                if not args.uninstall:
                    print("Codex: run /hooks once to review and trust the new hooks.")
            else:
                wire_desktop(args.uninstall, args.replace, args.dry_run)
        except (ValueError, TypeError, AttributeError, OSError) as e:
            print(f"skipped {client}: could not safely read its config ({e})", file=sys.stderr)
            return 1
    return 0


# ── cli ──────────────────────────────────────────────────────────────────────

def cmd_context(args) -> int:
    ctx = build_context(args.task, args.domain, args.limit)
    log_recall(ctx)
    if args.json:
        print(json.dumps(ctx, indent=2, default=str))
    else:
        print(render_context(ctx) or "No memory matched.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="memory.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def command(name, func, help_text):
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(func=func)
        return p

    p = command("init", cmd_init, "create an empty store")
    p.add_argument("--config", help="start from this config.json")

    p = command("install", cmd_install, "wire this copy into your agents")
    p.add_argument("--client", choices=CLIENTS + ("all",), default="all")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--replace", metavar="OLD_SCRIPT", action="append",
                   help="also remove entries that run this older script (repeatable)")

    p = command("context", cmd_context, "recall for a task")
    p.add_argument("task")
    p.add_argument("--domain", choices=domains())
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--json", action="store_true")

    p = command("add", cmd_add, "capture, count or annotate a memory")
    p.add_argument("--to", help="append a note to this id")
    p.add_argument("--sighting", help="count a repeat of this id")
    p.add_argument("--new", action="store_true")
    p.add_argument("--distinct", action="store_true", help="write it even if it looks like another")
    p.add_argument("--source", choices=SOURCES)
    p.add_argument("--id")
    p.add_argument("--title")
    p.add_argument("--type", choices=TYPES)
    p.add_argument("--domain", choices=domains())
    p.add_argument("--triggers", help="comma separated")
    p.add_argument("--note", default="")
    p.add_argument("--why")
    p.add_argument("--tag")
    p.add_argument("--session")
    p.add_argument("--surface")

    p = command("feedback", cmd_feedback, "record an outcome")
    p.add_argument("id")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--helpful", action="store_true")
    g.add_argument("--harmful", action="store_true")
    p.add_argument("--why")

    p = command("promote", cmd_promote, "inbox -> shelf")
    p.add_argument("id")
    p.add_argument("--force", action="store_true")
    p.add_argument("--why")

    command("index", cmd_index, "rebuild index.md")
    command("check", cmd_check, "validate the store")
    command("review", cmd_review, "report clean-up work")

    p = command("eval", cmd_eval, "score recall against test cases")
    p.add_argument("--cases")
    p.add_argument("--json", action="store_true")

    command("save", cmd_save, "copy past conversations into the store")

    p = command("set", cmd_set, "change a setting about saved conversations")
    p.add_argument("key", choices=SETTINGS)
    p.add_argument("value")

    p = command("search", cmd_search, "search past sessions")
    p.add_argument("query")
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--limit", type=int, default=10)

    p = command("why", cmd_why, "what a Claude Code session was given, per message")
    p.add_argument("--session", help="start of a session id (default: the latest)")
    p.add_argument("--last", type=int, default=5, help="how many messages")
    p.add_argument("--json", action="store_true")

    p = command("harvest", cmd_harvest, "journal recent sessions")
    p.add_argument("--days", type=int, default=7)

    p = command("hook", cmd_hook, "agent hook entry point")
    p.add_argument("event", nargs="?")

    command("mcp", cmd_mcp, "stdio MCP server")
    return ap


def main(argv=None) -> int:
    # Windows consoles default to cp1252; agents send and expect UTF-8.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
