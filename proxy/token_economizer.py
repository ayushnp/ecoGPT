"""Token Economizer (TE) integration: install toggle, settings editor and measured numbers.

TE is a Claude Code plugin that learns from finished sessions (micro-skills, tool pruning,
loop guard). This module is the thin layer the dashboard talks to:

- the toggle runs the real `claude plugin ...` commands, so on/off reflects Claude Code's own
  state (`claude plugin list --json`), never a flag of ours;
- settings are read and written through TE's own `config` module (its schema, validation and
  file layout), so the dashboard can never store a value TE would reject;
- numbers come from TE's own ledger (`accounting.summarize`). TE does not estimate what a
  session would have cost without it, so nothing here claims a saving: the panel reports what
  sessions cost, what TE itself spent, and what it did (facts injected, tools left out,
  redirects). The paper's benchmark results are not the user's own and are not shown as such.

TE is vendored under `vendor/te-marketplace` (built by TE's `scripts/build_plugin.py`; the
marketplace Claude Code installs from, with the package copied into `lib/`). Its package is
standard-library only, so it is imported straight from there.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any

from .config import PROJECT_DIR

VENDOR_MARKETPLACE = PROJECT_DIR / "vendor" / "te-marketplace"
VENDOR_LIB = VENDOR_MARKETPLACE / "tokeneconomizer" / "lib"
MARKETPLACE_NAME = "tokeneconomizer"
PLUGIN_ID = "tokeneconomizer@tokeneconomizer"
HOST = "claude"
CLAUDE_TIMEOUT_S = 120


class TEError(Exception):
    """A user-facing failure (bad input, claude missing, a command that failed)."""


# --------------------------------------------------------------------------- TE package

_te: dict[str, Any] = {}


def _load() -> dict[str, Any]:
    """Import TE's modules from the vendored bundle (once)."""
    if _te:
        return _te
    if not VENDOR_LIB.is_dir():
        raise TEError(f"Vendored Token Economizer not found at {VENDOR_LIB}")
    if str(VENDOR_LIB) not in sys.path:
        sys.path.append(str(VENDOR_LIB))
    from tokeneconomizer import loopguard
    from tokeneconomizer.plugin import accounting, config, paths, repos
    from tokeneconomizer.plugin.store import Store

    _te.update(loopguard=loopguard, accounting=accounting, config=config, paths=paths,
               repos=repos, Store=Store)
    return _te


def state_root() -> Path:
    """TE's state root: $TOKENECONOMIZER_HOME, else ~/.tokeneconomizer."""
    return Path(_load()["paths"].state_root())


# --------------------------------------------------------------------------- claude CLI

def find_claude() -> str | None:
    return shutil.which("claude")


def run_claude(args: list[str]) -> subprocess.CompletedProcess:
    """Run `claude <args>`; tests replace this."""
    exe = find_claude()
    if not exe:
        raise TEError("The `claude` CLI was not found on PATH. Install Claude Code first.")
    try:
        return subprocess.run([exe, *args], capture_output=True, text=True, timeout=CLAUDE_TIMEOUT_S,
                              stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise TEError(f"`claude {' '.join(args)}` timed out") from exc


def _claude_json(args: list[str]) -> Any:
    done = run_claude(args)
    if done.returncode != 0:
        raise TEError((done.stderr or done.stdout or "claude failed").strip())
    try:
        return json.loads(done.stdout or "null")
    except ValueError as exc:
        raise TEError(f"`claude {' '.join(args)}` did not return JSON") from exc


def _installed_plugin() -> dict[str, Any] | None:
    for entry in _claude_json(["plugin", "list", "--json"]) or []:
        if isinstance(entry, dict) and entry.get("id") == PLUGIN_ID:
            return entry
    return None


def _marketplace() -> dict[str, Any] | None:
    for entry in _claude_json(["plugin", "marketplace", "list", "--json"]) or []:
        if isinstance(entry, dict) and entry.get("name") == MARKETPLACE_NAME:
            return entry
    return None


def _require_claude() -> None:
    if not find_claude():
        raise TEError("The `claude` CLI was not found on PATH. Install Claude Code first.")


def status() -> dict[str, Any]:
    out: dict[str, Any] = {
        "claude_found": bool(find_claude()),
        "installed": False,
        "enabled": False,
        "version": None,
        "marketplace": None,
        "vendored": VENDOR_LIB.is_dir(),
        "state_root": None,
        "error": None,
    }
    try:
        out["state_root"] = str(state_root())
    except TEError as exc:
        out["error"] = str(exc)
    if not out["claude_found"]:
        return out
    try:
        plugin = _installed_plugin()
        market = _marketplace()
    except TEError as exc:
        out["error"] = str(exc)
        return out
    if plugin:
        out.update(installed=True, enabled=bool(plugin.get("enabled")), version=plugin.get("version"))
    if market:
        out["marketplace"] = market.get("path") or market.get("repo") or market.get("source")
    return out


def enable() -> dict[str, Any]:
    """Install (first time) or enable the plugin. Never replaces a marketplace the user added."""
    _require_claude()
    if not VENDOR_LIB.is_dir():
        raise TEError(f"Vendored Token Economizer not found at {VENDOR_LIB}")
    if _marketplace() is None:
        done = run_claude(["plugin", "marketplace", "add", str(VENDOR_MARKETPLACE)])
        if done.returncode != 0:
            raise TEError((done.stderr or done.stdout or "marketplace add failed").strip())
    if _installed_plugin() is None:
        done = run_claude(["plugin", "install", PLUGIN_ID])
    else:
        done = run_claude(["plugin", "enable", PLUGIN_ID])
    if done.returncode != 0:
        raise TEError((done.stderr or done.stdout or "plugin enable failed").strip())
    return status()


def disable() -> dict[str, Any]:
    """Disable (not uninstall): what TE learned stays, and a later enable resumes it."""
    _require_claude()
    if _installed_plugin() is not None:
        done = run_claude(["plugin", "disable", PLUGIN_ID])
        if done.returncode != 0:
            raise TEError((done.stderr or done.stdout or "plugin disable failed").strip())
    return status()


# --------------------------------------------------------------------------- settings schema

GROUPS = [
    ("mechanisms", "Mechanisms"),
    ("microskills", "Micro-skills"),
    ("toolprune", "Tool pruning"),
    ("loopguard", "Loop guard"),
    ("loopguard_thresholds", "Loop guard thresholds"),
    ("models", "Model calls"),
    ("history", "Earlier sessions"),
    ("advanced", "Advanced"),
]

# key -> (group, label, description). Settings of other agents (codex_*, pi_*, ...) are left out:
# this integration installs the Claude Code plugin only.
_META: dict[str, tuple[str, str, str]] = {
    "microskills": ("mechanisms", "Micro-skills", "Learn repository facts from finished sessions and state confirmed ones at session start. `envfacts` learns from repeated failures only, with no model call."),
    "toolprune": ("mechanisms", "Tool pruning", "Leave out tools a repository's sessions never use. `propose` only proposes; nothing changes until `te toolprune apply`."),
    "loopguard": ("mechanisms", "Loop guard", "Redirect a turn a judge model finds stuck in a failing loop. It never stops a turn itself."),
    "microskills_max_facts": ("microskills", "Max facts", "Cap on facts in the injected block."),
    "microskills_max_tokens": ("microskills", "Max tokens", "Cap on the injected block's size, in tokens."),
    "microskills_propose_every": ("microskills", "Propose every (k)", "Sessions between runs of the fact proposer."),
    "toolprune_evidence": ("toolprune", "Evidence prompts (p)", "Prompts a tool must go unused before it is left out."),
    "toolprune_min_sessions": ("toolprune", "Min sessions (m)", "Sessions those prompts must span."),
    "toolprune_sessions": ("toolprune", "Or sessions (s)", "Or this many sessions, of any length."),
    "toolprune_quiet_minutes": ("toolprune", "Quiet minutes (q)", "Minutes a repository's sessions must be idle before a deny list is written (0: at once)."),
    "toolprune_protect": ("toolprune", "Protected tools", "Tools never proposed, by name or pattern (e.g. mcp__headroom__*). Comma-separated."),
    "loopguard_aggr": ("loopguard", "Aggressiveness", "The guard's threshold preset."),
    "loopguard_nudges": ("loopguard", "Redirects per turn (r)", "Redirects per prompt-turn before the guard only tells you."),
    "paid_model": ("models", "Model for TE's own calls", "Model for the proposer, judge and redirect writer on every agent. Empty: the agent's default."),
    "claude_paid_model": ("models", "Model on Claude Code", "Overrides the model above on Claude Code."),
    "claude_paid_effort": ("models", "Reasoning effort on Claude Code", "Reasoning effort of TE's own calls."),
    "history_import": ("history", "Import earlier sessions", "On first session in a repository, learn from Claude Code's own earlier logs (read-only, no model call)."),
    "history_max_sessions": ("history", "Newest sessions to read", "The newest sessions an import takes."),
    "history_days": ("history", "Days back", "How far back an import reads."),
    "mode": ("advanced", "Mode", "Whether a person is at the agent's UI. auto detects it."),
    "shadow": ("advanced", "Shadow mode", "Compute and log every decision, but change nothing in sessions."),
    "tool_roles": ("advanced", "Tool roles", "Give unknown tools the role of a built-in one: `tool=role` (shell, edit or read), comma-separated."),
    "repomap": ("advanced", "Repository map", "Opt-in repository map delivered at session start."),
    "repomap_tokens": ("advanced", "Repo map tokens", "Size cap of the repository map."),
    "repomap_timeout": ("advanced", "Repo map timeout (s)", "Seconds the map may take to build."),
    "vocabulary": ("advanced", "Vocabulary", "Command vocabulary used when learning facts."),
}


def _kind(default: Any, key: str, choices: Any) -> str:
    if choices:
        return "choice"
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if isinstance(default, list):
        return "list"
    return "string"


def schema() -> dict[str, Any]:
    """Every editable setting, derived from TE's `LiveConfig` so none can drift or be missed."""
    cfg_mod = _load()["config"]
    live = cfg_mod.LiveConfig()
    items: list[dict[str, Any]] = []
    for f in fields(live):
        key = f.name
        if key not in _META:
            continue
        group, label, desc = _META[key]
        default = getattr(live, key)
        choices = live._CHOICES.get(key)
        item: dict[str, Any] = {
            "key": key, "group": group, "label": label, "description": desc,
            "type": _kind(default, key, choices), "default": default,
        }
        if choices:
            item["choices"] = list(choices)
        if item["type"] == "int":
            item["min"] = live._MIN.get(key, 1)
        if item["type"] == "float":
            item["min"], item["max"] = 0.0, 1.0
        items.append(item)
    for name, (kind, lo, hi, desc) in cfg_mod.LOOPGUARD_KEYS.items():
        items.append({
            "key": f"loopguard.{name}", "group": "loopguard_thresholds", "label": name,
            "description": desc, "type": "int" if kind is int else "float",
            "default": None, "min": lo, "max": hi,
        })
    order = {key: i for i, (key, _) in enumerate(GROUPS)}
    items.sort(key=lambda it: order[it["group"]])
    return {"groups": [{"key": k, "label": v} for k, v in GROUPS], "settings": items}


# --------------------------------------------------------------------------- repos & config

def _repo_key(key: str) -> str:
    root = state_root()
    repos_dir = Path(_load()["repos"].repos_dir(str(root)))
    bad = (not key or key in (".", "..") or os.path.basename(key) != key
           or "/" in key or "\\" in key)
    if bad or not (repos_dir / key).is_dir():
        raise TEError(f"Unknown repository {key!r}")
    return key


def list_repos() -> list[dict[str, Any]]:
    te = _load()
    rows, _merged = te["repos"].listing(str(state_root()))
    return [{
        "key": r["key"], "label": r["label"], "remote": r.get("remote", ""),
        "agents": r["agents"], "sessions": r["agents"].get(HOST, 0),
        "last": r["last"], "checkouts": r["checkouts"],
        "has_config": (Path(r["state"]) / "config.json").exists(),
    } for r in rows if HOST in r["agents"]]


def _config_path(scope: str, repo: str | None) -> Path:
    if scope == "global":
        return state_root() / "config.json"
    if scope == "repo":
        return state_root() / "repos" / _repo_key(repo or "") / "config.json"
    raise TEError("scope must be 'global' or 'repo'")


def get_config(scope: str = "global", repo: str | None = None) -> dict[str, Any]:
    """Effective values for the scope, plus which keys that scope sets itself.

    Environment variables are left out on purpose: they apply to one launched session, not to
    what the dashboard edits."""
    cfg_mod = _load()["config"]
    path = _config_path(scope, repo)
    root = str(state_root())
    repo_dir = str(path.parent) if scope == "repo" else None
    cfg = cfg_mod.load_config(root, repo_dir=repo_dir, env={})
    values = cfg.as_dict()
    thresholds = dict(values.pop("loopguard_thresholds", {}) or {})
    for name, v in thresholds.items():
        values[f"loopguard.{name}"] = v
    own: list[str] = []
    for k, v in cfg_mod._read(str(path)).items():
        key = cfg_mod.canonical(k)
        if key == "loopguard_thresholds" and isinstance(v, dict):
            own += [f"loopguard.{n}" for n in v]
        else:
            own.append(key)
    try:
        base = _load()["loopguard"].base_thresholds(cfg.loopguard_aggr, thresholds)
    except Exception:  # defaults are a convenience; the editor works without them
        base = {}
    return {"scope": scope, "repo": repo, "path": str(path), "values": values,
            "set_here": sorted(set(own)), "threshold_defaults": base, "warnings": cfg.warnings}


def put_config(scope: str, repo: str | None, set_values: dict[str, Any],
               unset: list[str]) -> dict[str, Any]:
    cfg_mod = _load()["config"]
    allowed = {it["key"] for it in schema()["settings"]}
    unknown = [k for k in [*set_values, *unset] if k not in allowed]
    if unknown:
        raise TEError(f"Unknown or non-editable setting(s): {', '.join(unknown)}")
    path = _config_path(scope, repo)
    try:
        if set_values:
            cfg_mod.write_config(str(path), dict(set_values))
        if unset:
            cfg_mod.unset_config(str(path), list(unset))
    except ValueError as exc:
        raise TEError(str(exc)) from exc
    return get_config(scope, repo)


# --------------------------------------------------------------------------- measured numbers

def _repo_numbers(row: dict[str, Any]) -> dict[str, Any]:
    te = _load()
    st = te["Store"](os.path.join(row["state"], HOST))
    ledger = te["accounting"].summarize(st.read_lines("ledger.jsonl"))
    inj = st.read("injection.json") or {}
    applied = st.read("untool_applied.json") or {}
    pruned = sorted({t for tools in (applied.get("by_path") or {}).values() for t in tools})
    facts = sum(1 for ln in (inj.get("rendered") or "").splitlines() if ln.startswith("- "))
    return {
        "key": row["key"], "label": row["label"], "last": row["last"],
        "sessions": ledger["sessions"], "imported_sessions": ledger["imported_sessions"],
        "effective_tokens": ledger["effective_tokens"],
        "overhead_tokens": ledger["overhead_tokens"],
        "overhead_frac": ledger["overhead_frac"],
        "requests": ledger["requests"], "turns": ledger["turns"],
        "injected_sessions": ledger["injected_sessions"], "facts_injected": facts,
        "tools_left_out": pruned, "nudges": ledger["nudges"],
    }


def _total(per: list[dict[str, Any]]) -> dict[str, Any]:
    total: dict[str, Any] = {k: sum(r[k] for r in per) for k in (
        "sessions", "imported_sessions", "effective_tokens", "overhead_tokens", "requests", "turns",
        "injected_sessions", "facts_injected", "nudges")}
    total["tools_left_out"] = sum(len(r["tools_left_out"]) for r in per)
    spent = total["effective_tokens"] + total["overhead_tokens"]
    total["overhead_frac"] = total["overhead_tokens"] / spent if spent else 0.0
    return total


_NOTE = ("Measured by Token Economizer from your own sessions. It does not estimate what they "
         "would have cost without it, so no saving is claimed here.")


def numbers(repo: str | None = None) -> dict[str, Any]:
    """What TE measured per repository, and in total (or for the one repository `repo`).

    `effective_tokens` is TE's cost unit (fresh-input-token equivalents, cached re-reads at their
    billed fraction); `overhead_tokens` is what TE's own model calls cost in the same unit. There
    is no counterfactual: TE does not know what a session would have cost without it."""
    if repo is not None:
        _repo_key(repo)
    rows, _ = _load()["repos"].listing(str(state_root()))
    per = [_repo_numbers(r) for r in rows if HOST in r["agents"] and repo in (None, r["key"])]
    return {"total": _total(per), "repos": per, "note": _NOTE}


def repo_detail(key: str) -> dict[str, Any]:
    """One repository's micro-skills, tools left out and loop-guard redirects, from TE's state."""
    te = _load()
    _repo_key(key)
    rows, _ = te["repos"].listing(str(state_root()))
    row = next((r for r in rows if r["key"] == key), None)
    if row is None or HOST not in row["agents"]:
        raise TEError(f"No Claude Code state for repository {key!r}")
    st = te["Store"](os.path.join(row["state"], HOST))

    inj = st.read("injection.json") or {}
    facts = [ln[2:].strip() for ln in (inj.get("rendered") or "").splitlines() if ln.startswith("- ")]
    # Every micro-skill TE tracks, by name: injected ones are ACTIVE; CANDIDATEs wait for more
    # sessions to confirm them; RETIRED ones were contradicted by later sessions.
    skills = []
    for sid, rec in (inj.get("facts") or {}).items():
        if sid.startswith("_") or not isinstance(rec, dict):
            continue
        skills.append({"id": sid, "claim": rec.get("claim") or "", "state": rec.get("state") or "",
                       "injected": bool(rec.get("inject")), "family": rec.get("family") or "",
                       "confirmed": rec.get("fire") or ""})
    order = {"ACTIVE": 0, "CANDIDATE": 1, "RETIRED": 2}
    skills.sort(key=lambda k: (not k["injected"], order.get(k["state"], 3), k["id"]))
    microskills = {"profile": inj.get("profile"), "facts": facts, "skills": skills,
                   "sessions_folded": int(inj.get("sessions", 0) or 0),
                   "updated": inj.get("updated")}

    applied = st.read("untool_applied.json") or {}
    unt = st.read("untool.json") or {}
    by_path = {p: sorted(t) for p, t in (applied.get("by_path") or {}).items() if t}
    in_effect = {t for tools in by_path.values() for t in tools}
    pending = [t for t in (unt.get("proposal") or []) if t not in in_effect]
    toolprune = {"applied": by_path, "pending": pending,
                 "evidence_sessions": int(unt.get("sessions", 0) or 0),
                 "evidence_prompts": int(unt.get("prompts", 0) or 0),
                 "updated": applied.get("updated")}

    turns = [e for e in st.read_lines("events.jsonl") if e.get("kind") == "turn"]
    redirects = [{
        "at": e.get("at"), "session_id": e.get("session_id"), "nudges": e.get("nudges"),
        "tool_calls": e.get("tool_calls"), "aborted": bool(e.get("aborted")),
        "judge_tokens": e.get("judge_tokens") or 0, "writer_tokens": e.get("writer_tokens") or 0,
        "shadow": bool(e.get("shadow")),
    } for e in turns if (e.get("nudges") or 0) > 0]
    redirects.sort(key=lambda r: r["at"] or 0, reverse=True)
    loopguard = {"turns_seen": len(turns), "redirects": redirects[:50],
                 "redirect_count": len(redirects),
                 "judge_tokens": sum(e.get("judge_tokens") or 0 for e in turns),
                 "writer_tokens": sum(e.get("writer_tokens") or 0 for e in turns)}

    sessions = [r for r in st.read_lines("ledger.jsonl")
                if r.get("kind") == "session" and not r.get("imported")]
    sessions.sort(key=lambda r: r.get("ended") or 0, reverse=True)
    recent = [{
        "session_id": r.get("session_id"), "ended": r.get("ended"), "model": r.get("model"),
        "prompts": r.get("prompts"), "effective_tokens": r.get("effective_tokens"),
        "injected": bool(r.get("injected_chars")), "nudges": r.get("nudges") or 0,
    } for r in sessions[:20]]

    return {"repo": _repo_numbers(row), "microskills": microskills, "toolprune": toolprune,
            "loopguard": loopguard, "sessions": recent, "checkouts": row["checkouts"], "note": _NOTE}
