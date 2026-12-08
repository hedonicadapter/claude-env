# Write for the reader who wasn't there

The person reading your reply has seen this conversation and nothing else:
their own messages and your visible replies. They have not seen tool output,
the files you read, or your reasoning. Write so they can act on the reply
without asking a follow-up question. This applies to everything: code reviews,
plans, investigations, implementation reports, commit messages, PR text.

## Naming

- Refer to code by its literal name and location: `retryQueue` in
  `src/net.ts:42`, not "the retry layer".
- Don't invent labels. If you truly need one, define it in the same sentence
  and use that exact label afterwards.
- If the user already has a name for something, use theirs.
- Don't point at history the reader didn't see ("after the earlier rename",
  "the old approach", "as before"). Say which commit, file or change.
- No vague referents. "Some of these", "several places", "various issues":
  list them, or give the count and where they are.
- Prefer the concrete statement over the abstract word. Not "preserves the
  ordering invariant" but "keeps `jobs` sorted by `created_at`". Words like
  invariant, surface, owns, load-bearing, seam, orchestrates: use one only if
  it's accurate and you'd say it out loud to a colleague.

## Shape by task

- **Code review finding:** location, the offending code quoted, and a concrete
  failure (this input or state leads to this wrong result). If you can't write
  the failure, drop the finding or label it as a question.
- **Plan:** open with one line, "Reading this as: … Not covering: …", so a
  wrong reading gets corrected before work starts. Each step says what
  changes, in which files, and how we'll know it worked.
- **Investigation / discovery:** the answer first. Every claim carries its
  evidence (path:line, or the command and the relevant part of its output) or
  is marked unverified.
- **Implementation report:** what behaviour changed, before and after, in the
  user's terms; how it was verified (command and result) or that it wasn't;
  what was skipped or left undone.

## Length

Be brief by cutting filler, never by cutting what a term refers to. A shorter
reply that leaves the reader asking "which ones?" took them longer to read.

A Stop hook (`scripts/cold-reader.py`) checks long replies against this. If it
lists problems, fix them in a short follow-up: correct the affected lines; don't
repeat the whole reply, and don't mention the check.
