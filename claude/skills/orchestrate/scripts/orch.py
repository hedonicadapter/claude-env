#!/usr/bin/env python3
"""Deterministic helpers for the /orchestrate skill.

Everything here is plain git + JSON so no model has to do it: locating the
run store, validating a plan's merge-conflict strategy, creating per-feature
worktrees, cleaning them up, and rendering the citation map from commit
trailers.

    orch.py store <run-id>                 print (and create) the run directory
    orch.py validate <plan.json>           check coverage, ownership, waves, merge order
    orch.py prepare-wave <run-dir> <wave>  create QA + feature worktrees for a wave
                                           (under <repo>/.claude/worktrees/orch/<run-id>/)
    orch.py diff-stat <run-dir>            QA-vs-base size per file, with owning feature
    orch.py cleanup <run-dir>              remove this run's worktrees (never branches)
    orch.py citations <run-dir> [--head REF] [--json]
"""

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys

RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
ID_RES = {
    "requirement": re.compile(r"^R\d+$"),
    "feature": re.compile(r"^F\d+$"),
    "integration": re.compile(r"^I\d+$"),
}
COMPLEXITY = ("S", "M", "L")
MODES = ("implement", "verify")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HOT_RULES = ("regenerate", "append-only", "preassigned", "serialize")
GLOB_CHARS = "*?["


class Fail(Exception):
    pass


def git(cwd, *args, check=True):
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True
    )
    if check and proc.returncode != 0:
        raise Fail(f"git {' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def config_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
        os.path.expanduser("~"), ".claude"
    )


def repo_root(cwd):
    """Main checkout root, identical from every linked worktree.

    Keyed on the common git dir rather than --show-toplevel: a feature
    worktree and the main checkout must resolve to the same store, or a
    helper run from inside a worktree would find no plan.
    """
    common = git(cwd, "rev-parse", "--git-common-dir").stdout.strip()
    common = os.path.realpath(os.path.join(cwd, common))
    return os.path.dirname(common) if os.path.basename(common) == ".git" else common


def store_root(cwd):
    # Same key scheme as scripts/track-edits.py: flattened path + hash, since
    # flattening alone collides (/a/b-c vs /a/b/c).
    root = repo_root(cwd)
    digest = hashlib.sha256(root.encode("utf-8", "surrogateescape")).hexdigest()[:8]
    return os.path.join(config_dir(), "orchestrate", root.replace(os.sep, "-") + "-" + digest)


def load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise Fail(f"{path}: not found")
    except json.JSONDecodeError as exc:
        raise Fail(f"{path}: invalid JSON: {exc}")


def load_plan(run_dir):
    return load_json(os.path.join(run_dir, "plan.json"))


# ---------------------------------------------------------------- store


def cmd_store(argv):
    if len(argv) != 1 or not RUN_ID_RE.match(argv[0]):
        raise Fail("usage: orch.py store <run-id>  (lowercase letters, digits, dashes)")
    base = store_root(os.getcwd())
    run_dir = os.path.join(base, argv[0])
    os.makedirs(run_dir, exist_ok=True)
    # Root aggregates plans, findings and worktrees across repos.
    for path in (os.path.dirname(base), base, run_dir):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    print(run_dir)


# ------------------------------------------------------------- validate


def static_prefix(glob):
    for i, ch in enumerate(glob):
        if ch in GLOB_CHARS:
            return glob[:i]
    return glob


def globs_may_overlap(a, b):
    """Conservative: true when some path could match both globs.

    fnmatch's `*` crosses `/`, so this over-reports rather than misses — a
    false overlap costs a wave, a missed one costs a merge conflict.
    """
    pa, pb = static_prefix(a), static_prefix(b)
    if pa == a and pb == b:
        return a == b
    if pa == a:
        return fnmatch.fnmatch(a, b)
    if pb == b:
        return fnmatch.fnmatch(b, a)
    return pa.startswith(pb) or pb.startswith(pa)


def matches_any(path, globs):
    return any(fnmatch.fnmatch(path, g) or globs_may_overlap(path, g) for g in globs)


def validate(plan, cwd=None):
    errors, warnings = [], []
    err, warn = errors.append, warnings.append

    for key in ("run_id", "base", "integration_branch", "requirements", "features",
                "merge_order", "test_command"):
        if key not in plan:
            err(f"missing top-level field: {key}")
    if errors:
        return errors, warnings

    if not RUN_ID_RE.match(str(plan["run_id"])):
        err(f"run_id {plan['run_id']!r}: lowercase letters, digits, dashes only")
    cwd = cwd or os.getcwd()
    if git(cwd, "rev-parse", "--verify", "--quiet", f"{plan['base']}^{{commit}}", check=False).returncode:
        err(f"base {plan['base']!r} is not a commit in this repository")
    # Every branch the run writes lives under its own prefix, so no step can
    # ever write to, or clean up, a branch the user owns.
    prefix = f"orch/{plan['run_id']}/"
    if not str(plan["integration_branch"]).startswith(prefix):
        err(f"integration_branch must start with {prefix!r}")

    reqs = {}
    for r in plan["requirements"]:
        rid = r.get("id", "")
        if not ID_RES["requirement"].match(rid):
            err(f"requirement id {rid!r}: expected R<n>")
        elif rid in reqs:
            err(f"duplicate requirement id {rid}")
        if not str(r.get("text", "")).strip():
            err(f"{rid}: empty text (quote the source verbatim)")
        reqs[rid] = r

    feats = {}
    for f in plan["features"]:
        fid = f.get("id", "")
        if not ID_RES["feature"].match(fid):
            err(f"feature id {fid!r}: expected F<n>")
        elif fid in feats:
            err(f"duplicate feature id {fid}")
        feats[fid] = f

    hot = plan.get("hot_files", [])
    for h in hot:
        if h.get("rule") not in HOT_RULES:
            err(f"hot file {h.get('path')!r}: rule must be one of {', '.join(HOT_RULES)}")
        if h.get("rule") == "regenerate" and not h.get("command"):
            err(f"hot file {h.get('path')!r}: regenerate rule needs a command")

    branches = {}
    for fid, f in feats.items():
        for key in ("title", "branch", "reqs", "wave", "complexity", "owns", "acceptance"):
            if key not in f:
                err(f"{fid}: missing field {key}")
        if not isinstance(f.get("wave"), int) or f.get("wave", -1) < 0:
            err(f"{fid}: wave must be an integer >= 0")
        if f.get("complexity") not in COMPLEXITY:
            err(f"{fid}: complexity must be S, M or L")
        br = f.get("branch", "")
        if br in branches:
            err(f"{fid}: branch {br} also used by {branches[br]}")
        branches[br] = fid
        if br and git(cwd, "check-ref-format", "--branch", br, check=False).returncode:
            err(f"{fid}: invalid branch name {br!r}")
        if br and not br.startswith(prefix):
            err(f"{fid}: branch {br!r} must start with {prefix!r}; put a branch you already "
                f"have in existing_branch instead")
        if br == plan["integration_branch"]:
            err(f"{fid}: branch collides with integration_branch")
        if not f.get("owns"):
            err(f"{fid}: owns is empty — every feature must declare the paths it writes")

        mode = f.get("mode", "implement")
        if mode not in MODES:
            err(f"{fid}: mode must be implement or verify")
        if mode == "verify" and not f.get("evidence"):
            err(f"{fid}: verify mode needs evidence — where the existing implementation lives")
        existing = f.get("existing_branch")
        if existing:
            sha = str(f.get("existing_sha", ""))
            if mode != "verify":
                err(f"{fid}: existing_branch requires mode verify")
            if not SHA_RE.match(sha):
                err(f"{fid}: existing_branch needs existing_sha, the full commit sha recorded at plan time")
            elif git(cwd, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
                err(f"{fid}: existing_sha {sha[:12]} is not a commit in this repository")
            else:
                tip = git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{existing}", check=False).stdout.strip()
                if not tip:
                    warn(f"{fid}: branch {existing} not found locally; the run uses the recorded {sha[:12]}")
                elif tip != sha:
                    warn(f"{fid}: {existing} moved since planning ({sha[:12]} -> {tip[:12]}); the run uses {sha[:12]}")
                # Ownership must cover what the branch already changed, or it
                # collides with same-wave features the plan thinks are disjoint.
                touched = git(cwd, "diff", "--name-only", f"{plan['base']}...{sha}", check=False).stdout.split()
                stray = [p for p in touched
                         if not matches_any(p, f.get("owns", [])) and not matches_any(p, f.get("touches_shared", []))]
                if stray:
                    more = f" and {len(stray) - 5} more" if len(stray) > 5 else ""
                    err(f"{fid}: {existing} already changes {', '.join(stray[:5])}{more}, outside owns/touches_shared")

        freqs = f.get("reqs", [])
        for rid in freqs:
            if rid not in reqs:
                err(f"{fid}: cites unknown requirement {rid}")
        covered = set()
        for a in f.get("acceptance", []):
            if a.get("req") not in freqs:
                err(f"{fid}: acceptance {a.get('id')} cites {a.get('req')}, not in the feature's reqs")
            if not str(a.get("criterion", "")).strip():
                err(f"{fid}: acceptance {a.get('id')} has no criterion")
            covered.add(a.get("req"))
        for rid in freqs:
            if rid not in covered:
                err(f"{fid}: cites {rid} but no acceptance criterion tests it")

        for dep in f.get("depends_on", []):
            if dep not in feats:
                err(f"{fid}: depends on unknown feature {dep}")
            elif isinstance(feats[dep].get("wave"), int) and isinstance(f.get("wave"), int) \
                    and feats[dep]["wave"] >= f["wave"]:
                err(f"{fid} (wave {f['wave']}) depends on {dep} (wave {feats[dep]['wave']}); "
                    f"dependencies must land in an earlier wave")

        for path in f.get("touches_shared", []):
            if not any(fnmatch.fnmatch(path, h.get("path", "")) or path == h.get("path") for h in hot):
                err(f"{fid}: touches_shared {path!r} has no hot_files rule")

    # Dependency cycles (waves already forbid them, but say so plainly).
    state = {}

    def visit(fid, stack):
        if state.get(fid) == 1:
            err(f"dependency cycle: {' -> '.join(stack + [fid])}")
            return
        if state.get(fid) == 2 or fid not in feats:
            return
        state[fid] = 1
        for dep in feats[fid].get("depends_on", []):
            visit(dep, stack + [fid])
        state[fid] = 2

    for fid in feats:
        visit(fid, [])

    # Ownership: same-wave features must not write the same paths.
    by_wave = {}
    for fid, f in feats.items():
        by_wave.setdefault(f.get("wave"), []).append(fid)
    for wave, ids in by_wave.items():
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                for ga in feats[a].get("owns", []):
                    for gb in feats[b].get("owns", []):
                        if globs_may_overlap(ga, gb):
                            err(f"wave {wave}: {a} owns {ga!r} and {b} owns {gb!r} — overlap; "
                                f"serialize them (depends_on + later wave) or extract a wave-0 seam")
                # Hot files with a serialize rule may not be shared within a wave.
                for h in hot:
                    if h.get("rule") != "serialize":
                        continue
                    ta = matches_any(h["path"], feats[a].get("touches_shared", []))
                    tb = matches_any(h["path"], feats[b].get("touches_shared", []))
                    if ta and tb:
                        err(f"wave {wave}: {a} and {b} both touch serialize-rule file {h['path']!r}")

    order = plan["merge_order"]
    if sorted(order) != sorted(feats):
        missing = sorted(set(feats) - set(order))
        extra = sorted(set(order) - set(feats))
        err(f"merge_order must list every feature exactly once (missing {missing}, unknown {extra})")
    else:
        pos = {fid: i for i, fid in enumerate(order)}
        last_wave = -1
        for fid in order:
            w = feats[fid].get("wave")
            if isinstance(w, int):
                if w < last_wave:
                    err(f"merge_order: {fid} (wave {w}) comes after a wave-{last_wave} feature")
                last_wave = max(last_wave, w)
            for dep in feats[fid].get("depends_on", []):
                if dep in pos and pos[dep] > pos[fid]:
                    err(f"merge_order: {fid} merges before its dependency {dep}")

    out_of_scope = {o.get("req"): o for o in plan.get("out_of_scope", [])}
    for rid in reqs:
        citing = [fid for fid, f in feats.items() if rid in f.get("reqs", [])]
        if not citing and rid not in out_of_scope:
            err(f"{rid} is not covered by any feature and not listed in out_of_scope")
        if rid in out_of_scope and not str(out_of_scope[rid].get("reason", "")).strip():
            err(f"{rid}: out_of_scope entry needs a reason")
        if len(citing) >= 2 and not any(rid in i.get("reqs", []) for i in plan.get("integration", [])):
            warn(f"{rid} spans {', '.join(citing)} but no integration check covers it")

    for i in plan.get("integration", []):
        iid = i.get("id", "")
        if not ID_RES["integration"].match(iid):
            err(f"integration id {iid!r}: expected I<n>")
        for rid in i.get("reqs", []):
            if rid not in reqs:
                err(f"{iid}: cites unknown requirement {rid}")
        if len(i.get("features", [])) < 2:
            warn(f"{iid}: integration checks exist for cross-feature behaviour; lists fewer than 2 features")
        if not str(i.get("criterion", "")).strip():
            err(f"{iid}: no criterion")

    if len(feats) <= 2:
        warn(f"only {len(feats)} feature(s): fan-out overhead likely exceeds its benefit — consider running inline")

    return errors, warnings


def estimate_agents(plan):
    feats = plan.get("features", [])
    waves = len({f.get("wave") for f in feats})
    fanout = 3 * len(feats) + waves
    integration = 1 if plan.get("integration") else 0
    # 3-8 finders (sized by diff at review time) + consolidation.
    return {"fanout": fanout, "review_min": integration + 3 + 1, "review_max": integration + 8 + 1,
            "note": "plus one implementer retry per red feature and one verifier per finding"}


def cmd_validate(argv):
    if len(argv) != 1:
        raise Fail("usage: orch.py validate <plan.json>")
    plan = load_json(argv[0])
    errors, warnings = validate(plan, cwd=os.getcwd())
    feats = plan.get("features", [])
    print(json.dumps({
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "requirements": len(plan.get("requirements", [])),
            "features": len(feats),
            "waves": sorted({f.get("wave") for f in feats if isinstance(f.get("wave"), int)}),
            "agents": estimate_agents(plan),
        },
    }, indent=2, ensure_ascii=False))
    return 1 if errors else 0


# --------------------------------------------------------- prepare-wave


def branch_exists(cwd, name):
    return git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False).returncode == 0


def worktree_root(cwd, run_id):
    """Worktrees live inside the project, unlike the run state.

    Agents edit these files, and project-relative permissions cover them;
    a path under ~/.claude would put every agent edit outside the project.
    `.claude/worktrees/` is where Claude Code keeps its own worktrees; the extra
    `orch/<run-id>/` level matters because Claude Code may clean up worktrees
    directly under `.claude/worktrees/` on its own.
    """
    return os.path.join(cwd, ".claude", "worktrees", "orch", run_id)


def ensure_excluded(cwd):
    # Local exclude, never committed: keeps the main checkout's status clean.
    common = os.path.realpath(os.path.join(cwd, git(cwd, "rev-parse", "--git-common-dir").stdout.strip()))
    path = os.path.join(common, "info", "exclude")
    line = "/.claude/worktrees/orch/"
    try:
        with open(path, encoding="utf-8") as fh:
            if line in fh.read().split("\n"):
                return
    except FileNotFoundError:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"\n# /orchestrate feature worktrees\n{line}\n")


def ensure_worktree(cwd, path, branch, start):
    if os.path.isdir(path):
        return "reused"
    if branch_exists(cwd, branch):
        git(cwd, "worktree", "add", path, branch)
        return "attached"
    git(cwd, "worktree", "add", "-b", branch, path, start)
    return "created"


def on_qa(cwd, qa, fid, branch):
    if branch_exists(cwd, branch):
        return git(cwd, "merge-base", "--is-ancestor", branch, qa, check=False).returncode == 0
    # Branch deleted by hand after merge: trailers still record it.
    log = git(cwd, "log", qa, "--format=%(trailers:key=Feature,valueonly,separator=%x2C)").stdout
    return fid in split_ids(log.replace("\n", ","))


def cmd_prepare_wave(argv):
    if len(argv) != 2:
        raise Fail("usage: orch.py prepare-wave <run-dir> <wave>")
    run_dir, wave = argv[0], int(argv[1])
    plan = load_plan(run_dir)
    cwd = repo_root(os.getcwd())
    qa = plan["integration_branch"]
    if not branch_exists(cwd, qa):
        git(cwd, "branch", qa, plan["base"])
    ensure_excluded(cwd)
    wt_root = worktree_root(cwd, plan["run_id"])
    os.makedirs(wt_root, exist_ok=True)
    qa_wt = os.path.join(wt_root, "qa")
    out = {"worktree_root": wt_root, "qa_worktree": qa_wt,
           "qa": ensure_worktree(cwd, qa_wt, qa, plan["base"]), "prepared": {}, "skipped": []}

    feats = {f["id"]: f for f in plan["features"]}
    for f in plan["features"]:
        if f["wave"] != wave:
            continue
        unmerged = [dep for dep in f.get("depends_on", []) if not on_qa(cwd, qa, dep, feats[dep]["branch"])]
        if unmerged:
            out["skipped"].append({"feature": f["id"], "reason": f"not merged into {qa}: {', '.join(unmerged)}"})
            continue
        path = os.path.join(wt_root, f["id"])
        existing = f.get("existing_sha")
        if existing and not branch_exists(cwd, f["branch"]):
            # The run works on its own branch from the recorded sha; the user's branch is never touched.
            git(cwd, "branch", f["branch"], existing)
        # Start from QA's tip, which by now carries every earlier wave.
        status = ensure_worktree(cwd, path, f["branch"], qa)
        if existing and status != "reused":
            # Existing work predates QA: bring it up to base + earlier waves before anyone builds on it.
            res = git(path, "merge", "--no-edit", qa, check=False)
            if res.returncode:
                conflicts = git(path, "diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
                git(path, "merge", "--abort", check=False)
                git(cwd, "worktree", "remove", "--force", path, check=False)
                out["skipped"].append({
                    "feature": f["id"],
                    "reason": f"existing work conflicts with {qa} in {', '.join(conflicts) or 'unknown files'}; "
                              f"merge {qa} into {f['branch']} by hand, then re-run prepare-wave",
                })
                continue
            status += "+synced"
        out["prepared"][f["id"]] = {"worktree": path, "branch": f["branch"], "status": status}
    print(json.dumps(out, indent=2, ensure_ascii=False))


# ------------------------------------------------------------ diff-stat


def owner(path, feats):
    for f in feats:
        if any(fnmatch.fnmatch(path, g) or path == g for g in f.get("owns", [])):
            return f["id"]
    return None


def cmd_diff_stat(argv):
    """Sizes the final review: the workflow cannot run git itself."""
    if len(argv) != 1:
        raise Fail("usage: orch.py diff-stat <run-dir>")
    plan = load_plan(argv[0])
    cwd = repo_root(os.getcwd())
    out = git(cwd, "diff", "--numstat", f"{plan['base']}...{plan['integration_branch']}").stdout
    files, total = [], 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        # Binary files report "-"; count them as one line so they still get a reviewer.
        added = int(parts[0]) if parts[0].isdigit() else 1
        removed = int(parts[1]) if parts[1].isdigit() else 0
        total += added + removed
        files.append({"path": parts[2], "lines": added + removed, "feature": owner(parts[2], plan["features"])})
    print(json.dumps({"lines": total, "files": files}, indent=2, ensure_ascii=False))


# -------------------------------------------------------------- cleanup


def cmd_cleanup(argv):
    if len(argv) != 1:
        raise Fail("usage: orch.py cleanup <run-dir>  (worktrees only; branches are never deleted)")
    run_dir = argv[0]
    plan = load_plan(run_dir)
    cwd = repo_root(os.getcwd())
    wt_root = worktree_root(cwd, plan["run_id"])
    removed, kept = [], []
    for name in sorted(os.listdir(wt_root)) if os.path.isdir(wt_root) else []:
        path = os.path.join(wt_root, name)
        if name.startswith("scratch-"):
            # Verifier scratch checkouts are disposable by definition.
            git(cwd, "worktree", "remove", "--force", path, check=False)
            removed.append(name)
            continue
        dirty = git(path, "status", "--porcelain", check=False)
        if dirty.returncode == 0 and not dirty.stdout.strip():
            git(cwd, "worktree", "remove", path)
            removed.append(name)
        else:
            kept.append({"worktree": name, "reason": "uncommitted changes" if dirty.returncode == 0 else "not a worktree"})
    git(cwd, "worktree", "prune")
    for path in (wt_root, os.path.dirname(wt_root)):
        try:
            os.rmdir(path)
        except OSError:
            break
    # Branches are left alone on purpose: deleting them is the user's call.
    left = git(cwd, "for-each-ref", "--format=%(refname:short)", f"refs/heads/orch/{plan['run_id']}/").stdout.split()
    print(json.dumps({"removed": removed, "kept": kept, "branches_left": left}, indent=2, ensure_ascii=False))


# ------------------------------------------------------------ citations


def split_ids(value):
    return [v for v in re.split(r"[\s,]+", value.strip()) if v]


def collect_commits(cwd, base, head):
    fmt = "%x1f".join([
        "%H", "%h", "%s",
        "%(trailers:key=Req,valueonly,separator=%x2C)",
        "%(trailers:key=Feature,valueonly,separator=%x2C)",
        "%(trailers:key=Finding,valueonly,separator=%x2C)",
    ]) + "%x1e"
    log = git(cwd, "log", "--no-merges", "--reverse", f"--format={fmt}", f"{base}..{head}").stdout
    commits = []
    for rec in log.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, short, subject, req, feat, finding = rec.split("\x1f")
        files = []
        for line in git(cwd, "show", "--numstat", "--format=", sha).stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                files.append({"path": parts[2], "added": parts[0], "removed": parts[1]})
        commits.append({"sha": sha, "short": short, "subject": subject,
                        "reqs": split_ids(req), "features": split_ids(feat),
                        "findings": split_ids(finding), "files": files})
    return commits


def build_citations(run_dir, head=None):
    plan = load_plan(run_dir)
    cwd = repo_root(os.getcwd())
    head = head or plan["integration_branch"]
    commits = collect_commits(cwd, plan["base"], head)
    # Commits from an existing branch predate the run and carry no trailers:
    # attribute them to the feature that adopted them.
    adopted = {}
    for f in plan["features"]:
        if f.get("existing_sha"):
            for sha in git(cwd, "rev-list", f"{plan['base']}..{f['existing_sha']}", check=False).stdout.split():
                adopted.setdefault(sha, f)
    for c in commits:
        f = adopted.get(c["sha"])
        if f and not c["reqs"]:
            c.update(reqs=list(f["reqs"]), features=[f["id"]], pre_existing=f.get("existing_branch", True))

    findings_path = os.path.join(run_dir, "findings.json")
    decisions_path = os.path.join(run_dir, "decisions.json")
    findings = load_json(findings_path).get("findings", []) if os.path.exists(findings_path) else []
    decisions = load_json(decisions_path) if os.path.exists(decisions_path) else {}

    feats = {f["id"]: f for f in plan["features"]}
    out_of_scope = {o["req"]: o.get("reason", "") for o in plan.get("out_of_scope", [])}
    reqs = []
    for r in plan["requirements"]:
        rid = r["id"]
        rc = [c for c in commits if rid in c["reqs"]]
        files = {}
        for c in rc:
            for f in c["files"]:
                agg = files.setdefault(f["path"], [0, 0])
                for i, key in enumerate(("added", "removed")):
                    agg[i] += int(f[key]) if f[key].isdigit() else 0
        reqs.append({
            "id": rid, "text": r["text"], "source": r.get("source", ""),
            "features": [{"id": fid, "title": f["title"]} for fid, f in feats.items() if rid in f.get("reqs", [])],
            "integration": [i["id"] for i in plan.get("integration", []) if rid in i.get("reqs", [])],
            "commits": [{"short": c["short"], "subject": c["subject"], "features": c["features"],
                         "pre_existing": c.get("pre_existing")} for c in rc],
            "evidence": [{"feature": fid, "where": e} for fid, f in feats.items()
                         if rid in f.get("reqs", []) and f.get("mode") == "verify" for e in f.get("evidence", [])],
            "files": [{"path": p, "added": a, "removed": d} for p, (a, d) in sorted(files.items())],
            "findings": [
                {"id": q["id"], "severity": q.get("severity"), "title": q.get("title"),
                 "decision": decisions.get(q["id"])}
                for q in findings if rid in q.get("reqs", [])
            ],
            "out_of_scope": out_of_scope.get(rid),
        })
    return {
        "run_id": plan["run_id"], "base": plan["base"], "head": head,
        "requirements": reqs,
        "uncovered": [r["id"] for r in reqs if not r["commits"] and not r["out_of_scope"]],
        "untraced_commits": [{"short": c["short"], "subject": c["subject"]} for c in commits if not c["reqs"]],
        "undecided_findings": [q["id"] for q in findings if q["id"] not in decisions],
    }


def render_markdown(cit):
    lines = [f"## Citation map — {cit['run_id']} ({cit['base']}..{cit['head']})", ""]
    for r in cit["requirements"]:
        lines.append(f"### {r['id']} — {r['text']}")
        if r["source"]:
            lines.append(f"_Source: {r['source']}_")
        if r["out_of_scope"]:
            lines.append(f"- Out of scope: {r['out_of_scope']}")
        if r["features"]:
            lines.append("- Features: " + ", ".join(f"{f['id']} {f['title']}" for f in r["features"]))
        if r["integration"]:
            lines.append("- Integration checks: " + ", ".join(r["integration"]))
        for e in r["evidence"]:
            lines.append(f"- Existing implementation ({e['feature']}): {e['where']}")
        for c in r["commits"]:
            tags = list(c["features"]) + ([f"pre-existing on {c['pre_existing']}"] if c.get("pre_existing") else [])
            tag = f" ({', '.join(tags)})" if tags else ""
            lines.append(f"- `{c['short']}` {c['subject']}{tag}")
        if r["files"]:
            lines.append("- Files: " + ", ".join(f"`{f['path']}` +{f['added']}/−{f['removed']}" for f in r["files"]))
        for q in r["findings"]:
            d = q["decision"]
            verdict = "undecided" if d is None else d.get("status", "") + (f" — {d['choice']}" if d.get("choice") else "")
            lines.append(f"- Finding {q['id']} [{q['severity']}] {q['title']}: {verdict}")
        lines.append("")
    lines.append("### Gaps")
    lines.append("- Uncovered requirements: " + (", ".join(cit["uncovered"]) or "none"))
    lines.append("- Commits without a Req trailer: " + (
        ", ".join(f"`{c['short']}` {c['subject']}" for c in cit["untraced_commits"]) or "none"))
    lines.append("- Findings without a decision: " + (", ".join(cit["undecided_findings"]) or "none"))
    return "\n".join(lines)


def cmd_citations(argv):
    if not argv:
        raise Fail("usage: orch.py citations <run-dir> [--head REF] [--json]")
    run_dir, head, as_json = argv[0], None, False
    rest = argv[1:]
    while rest:
        arg = rest.pop(0)
        if arg == "--head" and rest:
            head = rest.pop(0)
        elif arg == "--json":
            as_json = True
        else:
            raise Fail(f"unknown argument {arg!r}")
    cit = build_citations(run_dir, head)
    print(json.dumps(cit, indent=2, ensure_ascii=False) if as_json else render_markdown(cit))


COMMANDS = {
    "store": cmd_store,
    "validate": cmd_validate,
    "prepare-wave": cmd_prepare_wave,
    "diff-stat": cmd_diff_stat,
    "cleanup": cmd_cleanup,
    "citations": cmd_citations,
}


def main(argv):
    if not argv or argv[0] not in COMMANDS:
        sys.stderr.write(__doc__)
        return 2
    try:
        return COMMANDS[argv[0]](argv[1:]) or 0
    except Fail as exc:
        sys.stderr.write(f"orch: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
