"""Board-lane verdict gate — the port of the PR lane's independent-review rule.

The PR lane (``scripts/assurance/premerge_check.py``) refuses to merge on the
author's word: it wants a verdict from a different principal at the live head.
The board lane had no equivalent — ``kanban_complete`` was believed as soon as
a worker called it. This module supplies that rule for *change* cards:

    A card that changed something may not reach ``done`` on the author's word
    alone. It needs a verdict from a profile that is not the author AND a
    model family that is not the author's.

CHANGE CLASSIFICATION RULE (deterministic, no self-declared class):

A completion is change-class when any of these is true at completion time —

1. the handoff declares commits (``metadata["commits"]``, ``commit``,
   ``commit_sha``, ``head`` non-empty) or ``changed_files`` /
   ``files_changed``;
2. the workspace is a git work tree whose ``git status --porcelain`` is
   non-empty (declared artifacts excluded), or whose HEAD commit was written
   at/after the run started;
3. the workspace (non-git) holds a file whose mtime is at/after the run
   started, excluding declared artifacts and VCS/dependency noise dirs.

A read-only probe leaves every mtime older than the run, so it is not a
change. A report is delivered as a declared artifact (``artifacts=[...]`` /
``metadata["artifacts"]``) and is excluded by the same rule; a report that was
never declared counts as a workspace write, which errs toward review.

NEVER STALL: when no eligible reviewer exists (no second profile, or no
profile with a provably different model family), the card completes and the
run is stamped ``verdict: UNREVIEWED``. A gate that can freeze the board is
worse than the problem it fixes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

CLOCK_SKEW_SECONDS = 2
MAX_WALK_FILES = 4000
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache"}
COMMIT_KEYS = ("commits", "commit", "commit_sha", "head")
CHANGED_KEYS = ("changed_files", "files_changed")
VERDICT_EVENT = "verdict"
VERDICT_REQUIRED_EVENT = "verdict_required"

# Leading token of a model name -> the family two models must NOT share to
# count as independent. A family is the lineage, not the provider: gpt-6-luna
# and gpt-6-mini are both openai; deepseek-v4-flash and deepseek-v4.1-flash are
# both deepseek.
_FAMILY_PREFIXES: tuple = (
    ("claude", "claude"), ("sonnet", "claude"), ("opus", "claude"), ("haiku", "claude"),
    ("gpt", "openai"), ("chatgpt", "openai"), ("o1", "openai"), ("o3", "openai"), ("o4", "openai"),
    ("gemini", "gemini"), ("gemma", "gemini"),
    ("deepseek", "deepseek"), ("qwen", "qwen"), ("qwq", "qwen"),
    ("llama", "llama"), ("mistral", "mistral"), ("mixtral", "mistral"),
    ("kimi", "kimi"), ("glm", "glm"), ("mimo", "mimo"),
    ("grok", "grok"), ("phi", "phi"), ("command", "cohere"), ("yi", "yi"),
)


class VerdictRefusedError(RuntimeError):
    """A verdict attempt from an ineligible reviewer (same profile/family).

    Requirement 5: same-profile and same-family verdicts are refused, not
    warned about. The card stays where it is, so nothing is lost.
    """

    def __init__(self, task_id: str, reason: str):
        self.task_id = task_id
        self.reason = reason
        super().__init__(f"verdict refused for {task_id}: {reason}")


@dataclass
class Actor:
    profile: Optional[str]
    model: Optional[str] = None
    family: Optional[str] = None

    def as_dict(self) -> dict:
        return {"profile": self.profile, "model": self.model, "model_family": self.family}


@dataclass
class Decision:
    """``action``: pass (no gate / valid verdict / override), review, unreviewed."""

    action: str
    payload: dict = field(default_factory=dict)


def model_family(model: Optional[str]) -> Optional[str]:
    """``ollama-cloud/deepseek-v4.1-flash:1017`` -> deepseek; ``gpt-6-luna`` -> openai."""
    if not model or not str(model).strip():
        return None
    name = str(model).strip().lower().rsplit("/", 1)[-1]
    name = re.split(r"[:@\[\s]", name)[0]
    for prefix, family in _FAMILY_PREFIXES:
        if name.startswith(prefix):
            return family
    return None


def _profiles_root() -> Path:
    """Directory holding per-profile config dirs (HERMES_HOME is the current one)."""
    home = os.environ.get("HERMES_HOME")
    if home:
        p = Path(home)
        return p if p.name in (".hermes", "hermes") else p.parent
    return Path.home() / ".hermes" / "profiles"


def profile_model(profile: Optional[str]) -> Optional[str]:
    """Model a profile is configured with (``model.default`` in config.yaml)."""
    if not profile:
        return None
    root = _profiles_root()
    candidates = [root / profile / "config.yaml"]
    if profile == "default":
        candidates.append(root / "config.yaml")
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            import yaml
            with candidate.open("r", encoding="utf-8") as fh:
                cfg = yaml.safe_load(fh) or {}
        except Exception:
            continue
        block = cfg.get("model") if isinstance(cfg, dict) else None
        if isinstance(block, dict):
            model = block.get("default") or block.get("model")
            if isinstance(model, str) and model.strip():
                return model.strip()
    return None


def known_profiles() -> list:
    """Profiles with a config.yaml on disk (the pool a reviewer can come from)."""
    root = _profiles_root()
    try:
        return sorted(
            p.name for p in root.iterdir()
            if p.is_dir() and (p / "config.yaml").exists() and not p.name.startswith("_")
        )
    except OSError:
        return []


def _json_dict(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def run_identity(conn: sqlite3.Connection, run_id: Optional[int]) -> Optional[Actor]:
    """Profile / model / family that a run belongs to, from board data."""
    if run_id is None:
        return None
    row = conn.execute("SELECT profile, metadata FROM task_runs WHERE id = ?", (int(run_id),)).fetchone()
    if row is None:
        return None
    meta = _json_dict(row["metadata"])
    model = None
    usage = meta.get("usage")
    if isinstance(usage, dict) and isinstance(usage.get("model"), str):
        model = usage["model"]
    if not model and isinstance(meta.get("model"), str):
        model = meta["model"]
    if not model:
        model = profile_model(row["profile"])
    return Actor(profile=row["profile"], model=model, family=model_family(model))


def run_started_at(conn: sqlite3.Connection, run_id: Optional[int]) -> Optional[int]:
    if run_id is None:
        return None
    row = conn.execute("SELECT started_at FROM task_runs WHERE id = ?", (int(run_id),)).fetchone()
    return int(row["started_at"]) if row and row["started_at"] is not None else None


def _declared_artifacts(metadata: Any) -> set:
    out = set()
    if not isinstance(metadata, dict):
        return out
    raw = metadata.get("artifacts")
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.add(os.path.normcase(os.path.abspath(item.strip())))
    return out


def _is_declared(path: str, declared: set) -> bool:
    if not declared:
        return False
    norm = os.path.normcase(os.path.abspath(path))
    return any(norm == d or norm.startswith(d + os.sep) for d in declared)


def _git(workspace: str, *args: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", workspace, *args], capture_output=True,
                             text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _git_is_worktree(workspace: str) -> bool:
    return bool((_git(workspace, "rev-parse", "--is-inside-work-tree") or "").strip()) == "true"


def classify_change(conn: sqlite3.Connection, task_row: Any, *, metadata: Any,
                    run_id: Optional[int]) -> tuple:
    """``(is_change, evidence)`` — the module-docstring rule, in code."""
    evidence = {}
    meta = _json_dict(metadata)
    for key in COMMIT_KEYS:
        value = meta.get(key)
        if value:
            evidence["commits"] = value if isinstance(value, list) else [value]
            break
    for key in CHANGED_KEYS:
        value = meta.get(key)
        if isinstance(value, (list, tuple)) and value:
            evidence["changed_files"] = [str(v) for v in value]
            break

    keys = task_row.keys() if hasattr(task_row, "keys") else []
    workspace = task_row["workspace_path"] if "workspace_path" in keys else None
    started = run_started_at(conn, run_id)
    if started is None and "started_at" in keys:
        started = task_row["started_at"]
    cutoff = (int(started) - CLOCK_SKEW_SECONDS) if started is not None else None
    declared = _declared_artifacts(meta)

    if workspace and os.path.isdir(workspace):
        if _git_is_worktree(workspace):
            status = _git(workspace, "status", "--porcelain", "--untracked-files=all") or ""
            touched = []
            for line in status.splitlines():
                rel = line[3:].strip() if len(line) > 3 else ""
                if not rel:
                    continue
                if _is_declared(os.path.join(workspace, rel), declared):
                    continue
                touched.append(rel)
            if touched:
                evidence["workspace_dirty"] = touched[:50]
            head_ts = (_git(workspace, "log", "-1", "--format=%ct") or "").strip()
            if head_ts.isdigit() and cutoff is not None and int(head_ts) >= cutoff:
                evidence["head_commit"] = (_git(workspace, "rev-parse", "HEAD") or "").strip() or None
        elif cutoff is not None:
            touched = []
            seen = 0
            for dirpath, dirnames, filenames in os.walk(workspace):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for fname in filenames:
                    seen += 1
                    if seen > MAX_WALK_FILES:
                        break
                    abs_path = os.path.join(dirpath, fname)
                    if _is_declared(abs_path, declared):
                        continue
                    try:
                        if os.path.getmtime(abs_path) >= cutoff:
                            touched.append(os.path.relpath(abs_path, workspace).replace(os.sep, "/"))
                    except OSError:
                        continue
                if seen > MAX_WALK_FILES:
                    break
            if touched:
                evidence["workspace_writes"] = sorted(touched)[:50]

    return bool(evidence), evidence


def subject_hash(task_row: Any, run_id: Optional[int] = None) -> Optional[str]:
    """The exact head/artifact a verdict would judge.

    Git work tree -> ``git:<commit sha>``; otherwise a stable digest over the
    workspace's (relative path, size, content) set, artifacts excluded.
    """
    keys = task_row.keys() if hasattr(task_row, "keys") else []
    workspace = task_row["workspace_path"] if "workspace_path" in keys else None
    if not workspace or not os.path.isdir(workspace):
        return None
    if _git_is_worktree(workspace):
        head = (_git(workspace, "rev-parse", "HEAD") or "").strip()
        if head:
            return f"git:{head}"
    digest = hashlib.sha256()
    count = 0
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fname in sorted(filenames):
            path = os.path.join(dirpath, fname)
            try:
                size = os.path.getsize(path)
                digest.update(f"{os.path.relpath(path, workspace).replace(os.sep, '/')}\0{size}\0".encode("utf-8"))
                if size <= 4_000_000:
                    with open(path, "rb") as fh:
                        digest.update(hashlib.sha256(fh.read()).digest())
            except OSError:
                continue
            count += 1
            if count >= MAX_WALK_FILES:
                break
        if count >= MAX_WALK_FILES:
            break
    return f"tree:{digest.hexdigest()}" if count else None


def eligible_reviewers(author_profile: Optional[str], author_family: Optional[str],
                       *, pool: Optional[Iterable] = None) -> list:
    """Profiles that may judge this author: different profile AND different family.

    A candidate whose family cannot be determined is not eligible — "unknown"
    is not evidence of a different family.
    """
    candidates = []
    if pool is None:
        candidates = [(p, profile_model(p)) for p in known_profiles()]
    else:
        for item in pool:
            if isinstance(item, dict):
                candidates.append((str(item.get("profile")), item.get("model")))
            elif isinstance(item, (tuple, list)) and item:
                candidates.append((str(item[0]), item[1] if len(item) > 1 else None))
            else:
                candidates.append((str(item), profile_model(str(item))))
    out = []
    for profile, model in candidates:
        if not profile or profile == author_profile:
            continue
        family = model_family(model)
        if family is None or family == author_family:
            continue
        out.append({"profile": profile, "model": model, "model_family": family})
    return out


def _append_payload(conn: sqlite3.Connection, task_id: str, kind: str, payload: dict,
                    run_id: Optional[int]) -> None:
    from hermes_cli.kanban_db import _append_event  # local: avoid an import cycle
    _append_event(conn, task_id, kind, payload, run_id=run_id)


def _prior_provenance(conn: sqlite3.Connection, task_id: str) -> dict:
    """Author provenance recorded when the card was sent to review."""
    for kind in (VERDICT_REQUIRED_EVENT, "review_requested"):
        row = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (task_id, kind),
        ).fetchone()
        if row is not None:
            payload = _json_dict(row["payload"])
            if payload:
                return payload
    return {}


def _verdict_record(*, reviewer: Actor, author_profile: Optional[str],
                    author_family: Optional[str], verdict: str, subject: Optional[str],
                    requested_subject: Optional[str] = None,
                    reason: Optional[str] = None) -> dict:
    return {
        "verdict": verdict,
        "reviewer_profile": reviewer.profile,
        "model": reviewer.model,
        "model_family": reviewer.family,
        "author_profile": author_profile,
        "author_family": author_family,
        "subject": subject,
        "requested_subject": requested_subject,
        "subject_match": (None if subject is None or requested_subject is None
                          else subject == requested_subject),
        "reason": reason,
        "recorded_at": int(time.time()),
    }


def evaluate(conn: sqlite3.Connection, task_id: str, *, expected_run_id: Optional[int] = None,
             metadata: Any = None, force: bool = False,
             reviewer_pool: Optional[Iterable] = None) -> Decision:
    """Read-only decision for one completion attempt; writes happen in the caller's txn."""
    row = conn.execute(
        "SELECT id, status, assignee, workspace_path, started_at, current_run_id, model_override "
        "FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    if row is None:
        return Decision("pass", {})
    run_id = int(expected_run_id) if expected_run_id is not None else (
        int(row["current_run_id"]) if row["current_run_id"] is not None else None)
    actor = run_identity(conn, run_id)

    if row["status"] == "review":
        return _evaluate_verdict(conn, task_id, row, actor, run_id=run_id, force=force)

    if force:
        # Explicit operator override — not the author's word, which is exactly
        # what the gate exists to stop.
        return Decision("pass", {})

    is_change, evidence = classify_change(conn, row, metadata=metadata, run_id=run_id)
    if not is_change:
        return Decision("pass", {})

    author = actor or Actor(profile=row["assignee"],
                            model=row["model_override"] or profile_model(row["assignee"]))
    author.family = author.family or model_family(author.model)
    subject = subject_hash(row, run_id)
    base = {"author": author.as_dict(), "subject": subject, "change_evidence": evidence}
    candidates = eligible_reviewers(author.profile, author.family, pool=reviewer_pool)
    if not candidates:
        base["reason"] = (
            "no eligible reviewer: no profile with a model family different from "
            f"{author.family or 'unknown'} is configured")
        return Decision("unreviewed", base)
    base["reviewer"] = candidates[0]
    return Decision("review", base)


def _evaluate_verdict(conn: sqlite3.Connection, task_id: str, row: Any,
                      actor: Optional[Actor], *, run_id: Optional[int], force: bool) -> Decision:
    """A completion out of ``review``: accept it as a verdict only if eligible."""
    provenance = _prior_provenance(conn, task_id)
    author_profile = provenance.get("implementer") or provenance.get("author_profile")
    author_family = provenance.get("author_family")
    if not author_family and isinstance(provenance.get("author"), dict):
        author_family = provenance["author"].get("model_family")
    requested_subject = provenance.get("subject")
    subject = subject_hash(row, run_id)

    if force:
        return Decision("pass", {"record": _verdict_record(
            reviewer=actor or Actor(profile=None), author_profile=author_profile,
            author_family=author_family, verdict="OVERRIDE", subject=subject,
            requested_subject=requested_subject,
            reason="approved with force=True (operator override, not an independent verdict)")})
    if actor is None or not actor.profile:
        # No run identity: a human approval on the CLI, not an author's word.
        return Decision("pass", {"record": _verdict_record(
            reviewer=Actor(profile=None), author_profile=author_profile,
            author_family=author_family, verdict="HUMAN", subject=subject,
            requested_subject=requested_subject,
            reason="approved without a reviewer run (human/CLI)")})
    if author_profile and actor.profile == author_profile:
        raise VerdictRefusedError(
            task_id,
            f"reviewer profile {actor.profile!r} is the author — a card cannot be "
            "approved by the profile that wrote it")
    if author_family and actor.family and actor.family == author_family:
        raise VerdictRefusedError(
            task_id,
            f"reviewer model {actor.model!r} is in the same family ({actor.family}) as "
            "the author — a verdict must come from a different model family")
    if not actor.family or not author_family:
        # Cannot prove independence either way: complete (never stall) but the
        # record says so, and the completion counts as unreviewed.
        return Decision("pass", {"record": _verdict_record(
            reviewer=actor, author_profile=author_profile, author_family=author_family,
            verdict="UNVERIFIED", subject=subject, requested_subject=requested_subject,
            reason="author or reviewer model family could not be determined; "
                   "independence is unproven")})
    return Decision("pass", {"record": _verdict_record(
        reviewer=actor, author_profile=author_profile, author_family=author_family,
        verdict="PASS", subject=subject, requested_subject=requested_subject)})


def record(conn: sqlite3.Connection, task_id: str, record_payload: dict,
           run_id: Optional[int]) -> None:
    """Append the durable ``verdict`` event for one completion."""
    _append_payload(conn, task_id, VERDICT_EVENT, record_payload, run_id)


def record_review_required(conn: sqlite3.Connection, task_id: str, decision: Decision,
                           run_id: Optional[int], summary: Optional[str] = None) -> None:
    """Record why a change card was redirected, and what a verdict must judge."""
    payload = dict(decision.payload)
    payload["summary"] = (summary or "")[:400] or None
    # Top-level author fields: `_evaluate_verdict` and any later reader look for
    # ``implementer`` / ``author_family`` here, and a same-profile verdict is
    # only refusable if the author's profile is actually written down.
    author = payload.get("author") if isinstance(payload.get("author"), dict) else {}
    payload.setdefault("implementer", author.get("profile"))
    payload.setdefault("author_profile", author.get("profile"))
    payload.setdefault("author_family", author.get("model_family"))
    # One event, one meaning: the ordinary ``review_requested`` handoff (with
    # its artifact staging and implementer/reviewer provenance) is emitted by
    # request_review(); this event only carries what the *verdict* must judge.
    _append_payload(conn, task_id, VERDICT_REQUIRED_EVENT, payload, run_id)


def unreviewed_completions(conn: sqlite3.Connection) -> dict:
    """``done`` cards that never received an independent PASS verdict.

    Cards completed before the gate existed have no verdict event at all, so
    history is counted honestly (unreviewed) instead of assumed clean.
    """
    rows = conn.execute(
        """
        SELECT t.id, t.title, t.assignee, t.completed_at
          FROM tasks t
         WHERE t.status = 'done'
           AND NOT EXISTS (
                 SELECT 1 FROM task_events e
                  WHERE e.task_id = t.id
                    AND e.kind = 'verdict'
                    AND json_extract(e.payload, '$.verdict') = 'PASS'
               )
         ORDER BY t.completed_at DESC, t.id
        """
    ).fetchall()
    total = conn.execute("SELECT COUNT(*) AS n FROM tasks WHERE status = 'done'").fetchone()
    total_done = int(total["n"]) if total is not None else 0
    return {
        "unreviewed": len(rows),
        "total_done": total_done,
        "reviewed": max(total_done - len(rows), 0),
        "ratio": (len(rows) / total_done) if total_done else 0.0,
        "tasks": [{"id": r["id"], "title": r["title"], "assignee": r["assignee"],
                   "completed_at": r["completed_at"]} for r in rows],
    }


def unreviewed_count(conn: sqlite3.Connection) -> int:
    return int(unreviewed_completions(conn)["unreviewed"])
