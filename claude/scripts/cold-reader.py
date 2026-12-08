#!/usr/bin/env python3
"""Stop hook: check the final reply against a reader who only saw the chat.

The writer (Claude) has context the reader lacks: tool output, files it read,
its own reasoning. Replies leak that context as undefined terms, coined labels
("the dispatcher path"), and references to history the reader never saw ("the
earlier renames"). The fix rules live in READER.md; this hook enforces them.

How:
  1. Rebuild what the user actually saw from transcript_path: their prompts
     plus assistant text blocks. Tool results and thinking are excluded.
  2. Hand that and this turn's reply to a separate `claude -p` with no tools
     and no access to the session. It plays the reader and lists what it
     can't resolve.
  3. If it lists anything, block the stop with the list as the reason, so
     Claude posts a correction before the turn ends.

Limits: the reply has already been shown by the time Stop fires, so a fix
arrives as a follow-up, not an edit. Fails open on any error.

Env:
  COLD_READER=0              disable
  COLD_READER_MIN_WORDS=120  skip shorter replies
  COLD_READER_MODEL=sonnet   model for the reader
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

SEEN_CHAR_BUDGET = 40000
REPLY_CHAR_BUDGET = 20000
MAX_ISSUES = 5
# wants_more_detail is logged for tuning but never interrupts.
BLOCKING_KINDS = {
    "unresolved_term",
    "vague_referent",
    "unseen_history",
    "abstract_phrase",
    "unanswered_question",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "issues": {
            "type": "array",
            "maxItems": MAX_ISSUES,
            "items": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": [
                            "unresolved_term",
                            "vague_referent",
                            "unseen_history",
                            "abstract_phrase",
                            "unanswered_question",
                            "wants_more_detail",
                        ],
                    },
                    "quote": {
                        "type": "string",
                        "description": "Exact phrase from the reply, short",
                    },
                    "question": {
                        "type": "string",
                        "description": "The question this reader would have to ask",
                    },
                },
                "required": ["kind", "quote", "question"],
            },
        }
    },
    "required": ["issues"],
}

PROMPT = """You are reviewing a reply for one specific reader.

The reader is a software developer. They have seen ONLY the conversation
below: their own messages and the assistant's visible replies. They have the
repository open, but have not read the files the assistant read, and have not
seen any tool output or the assistant's reasoning.

List the places in the REPLY where this reader would get stuck and have to
ask a follow-up question. Only these kinds count:
- a term, label or name the reader can't resolve: not defined in the reply,
  not used earlier in the conversation, not standard programming vocabulary,
  and not a literal identifier given with its file or location
- a vague referent: "some of these", "several places", "the issue" when it is
  unclear which ones
- a reference to history or context the reader never saw ("the earlier
  rename", "the old approach", "as before")
- an abstract phrase whose concrete meaning the reader can't work out
  (e.g. "preserves the invariant" without saying which property)
- the reply does not answer what the user's last message asked
  (kind unanswered_question; quote the closest sentence)

If a point is really a wish for more detail, mark it wants_more_detail.

The bar is "cannot tell what this refers to or means", not "would like
more detail". Wanting to know how, why, or what else is NOT being stuck.
Anything the reader can resolve by opening a file, function or commit the
reply names is fine. Do not report style, tone, grammar, length, missing
detail, or code inside code blocks. A clear reply has no issues; an empty list
is the normal and expected answer. At most {max_issues} issues, most blocking
first.

<conversation>
{seen}
</conversation>

<reply>
{reply}
</reply>"""

REASON = """A reader who has seen only this conversation would get stuck on these parts of your last reply:

{items}

Post a short follow-up that resolves each one: define it, name the concrete
thing (identifier + location, commit, count and list), or say plainly that it
was unclear. Correct only the affected lines; don't repeat the whole reply.
Don't mention this check. If an item is actually clear from the conversation,
skip it."""


def config_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def log(record):
    try:
        record["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(os.path.join(config_dir(), "cold-reader.log"), "a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def user_text(content):
    """Text the user typed. None for tool results and injected wrappers."""
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        if any(isinstance(i, dict) and i.get("type") == "tool_result" for i in content):
            return None
        parts = [
            i.get("text", "")
            for i in content
            if isinstance(i, dict) and i.get("type") == "text"
        ]
    else:
        return None
    # <command-name>, <system-reminder>, <local-command-stdout> etc. are not
    # things the user wrote.
    parts = [p for p in parts if p.strip() and not p.lstrip().startswith("<")]
    return "\n".join(parts) if parts else None


def assistant_text(content):
    if not isinstance(content, list):
        return None
    parts = [
        i.get("text", "")
        for i in content
        if isinstance(i, dict) and i.get("type") == "text" and i.get("text", "").strip()
    ]
    return "\n".join(parts) if parts else None


def read_turns(path):
    """[(role, text)] of what the user saw, in order."""
    turns = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
                continue
            content = (e.get("message") or {}).get("content")
            if e.get("type") == "user":
                text = user_text(content)
                if text:
                    turns.append(("user", text))
            elif e.get("type") == "assistant":
                text = assistant_text(content)
                if text:
                    turns.append(("assistant", text))
    return turns


def split_reply(turns):
    """(seen_before_reply, reply). Reply = assistant text since last prompt."""
    last_user = max((i for i, (r, _) in enumerate(turns) if r == "user"), default=-1)
    if last_user < 0:
        return None, None
    reply = "\n\n".join(t for r, t in turns[last_user + 1:] if r == "assistant")
    return turns[: last_user + 1], reply


def load(path):
    # Stop can fire before the final assistant entry is flushed to disk.
    for attempt in range(4):
        seen, reply = split_reply(read_turns(path))
        if reply:
            return seen, reply
        time.sleep(0.5 * (attempt + 1))
    return seen, reply


def render(turns):
    out = "\n\n".join(f"[{r.upper()}]\n{t}" for r, t in turns)
    return out[-SEEN_CHAR_BUDGET:]


def strip_code(text):
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    return text


def ask_reader(seen, reply, model):
    prompt = PROMPT.format(
        max_issues=MAX_ISSUES,
        seen=render(seen),
        reply=reply[:REPLY_CHAR_BUDGET],
    )
    proc = subprocess.run(
        [
            "claude", "-p", prompt,
            "--safe-mode",
            "--tools", "",
            "--no-session-persistence",
            "--model", model,
            "--effort", "low",
            "--output-format", "json",
            "--json-schema", json.dumps(SCHEMA),
        ],
        capture_output=True, text=True, timeout=75,
        # The child is a full Claude Code session and fires its own Stop hook,
        # which would run this script again. See the guard in main().
        env={**os.environ, "CLAUDE_ENV_NESTED": "1"},
    )
    if proc.returncode != 0:
        raise RuntimeError(f"reader exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    out = json.loads(proc.stdout).get("structured_output") or {}
    issues = []
    for i in out.get("issues") or []:
        quote = str(i.get("quote", "")).strip()
        question = str(i.get("question", "")).strip()
        # Drop anything the model invented rather than quoted.
        if quote and question and quote.lower() in reply.lower():
            issues.append({"kind": i.get("kind", ""), "quote": quote, "question": question})
    return issues[:MAX_ISSUES]


def main():
    if os.environ.get("CLAUDE_ENV_NESTED") or os.environ.get("COLD_READER") == "0":
        return
    event = json.load(sys.stdin)
    # Already continuing because a Stop hook blocked: let the correction end
    # the turn instead of checking the check.
    if event.get("stop_hook_active"):
        return
    path = event.get("transcript_path")
    if not path or not os.path.exists(path):
        return

    seen, reply = load(path)
    if not reply:
        return
    min_words = int(os.environ.get("COLD_READER_MIN_WORDS", "120"))
    words = len(strip_code(reply).split())
    if words < min_words:
        return

    model = os.environ.get("COLD_READER_MODEL", "sonnet")
    started = time.monotonic()
    issues = ask_reader(seen, reply, model)
    log({
        "session": event.get("session_id"),
        "words": words,
        "issues": issues,
        "seconds": round(time.monotonic() - started, 1),
    })
    issues = [i for i in issues if i["kind"] in BLOCKING_KINDS]
    if not issues:
        return

    items = "\n".join(f'- "{i["quote"]}": {i["question"]}' for i in issues)
    json.dump({"decision": "block", "reason": REASON.format(items=items)}, sys.stdout)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never trap a session in a turn because the checker broke.
        sys.stderr.write(f"cold-reader: {exc}\n")
        log({"error": str(exc)[:300]})
    sys.exit(0)
