#!/usr/bin/env python3
"""Compute lifetime AI token spend from local agent logs (Claude Code, Codex, jcode, Grok CLI,
claude-mem, and the omp stats db on the agent server).

Keeps a ledger in ~/Library/Application Support/token-spend/ledger.json that
only ever grows, and publishes aggregate totals (no log content) to
data/tokens.json. `--install` registers a launchd job that uploads every 6h;
`--uninstall` removes it. `--write PATH` writes the JSON locally instead.
The job runs a copy of this file, so rerun `--install` after editing it.
"""

import argparse
import base64
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

REPO = "ptlnextdoor/ptlnextdoor"
BRANCH = "main"
REMOTE_PATH = "data/tokens.json"
ENDPOINT = f"repos/{REPO}/contents/{REMOTE_PATH}"
LABEL = "com.ptlnextdoor.token-spend"
GH_FALLBACKS = ["/opt/homebrew/bin/gh", "/usr/local/bin/gh"]
SYSTEM_PYTHON = "/usr/bin/python3"
LEDGER_VERSION = 1
CODEX_FIELDS = ("total_tokens", "cached_input_tokens")
DAY_SOURCES = ("claude", "jcode", "omp", "grok", "claude_mem")
RATE_DAYS = 30


def support_dir(home):
    return os.path.join(home, "Library", "Application Support", "token-spend")


def read_json_lines(path, needle):
    """Yield parsed objects from the lines of path that contain needle."""
    with open(path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if needle not in line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue


def scan_claude(home):
    """Per UTC day {all, fresh} from Claude Code transcripts, deduped on (message id, requestId)."""
    days = {}
    seen = set()
    pattern = os.path.join(home, ".claude", "projects", "**", "*.jsonl")
    for path in sorted(glob.glob(pattern, recursive=True)):
        for o in read_json_lines(path, '"usage"'):
            m = o.get("message")
            u = m.get("usage") if isinstance(m, dict) else None
            if not u:
                continue
            key = (m.get("id"), o.get("requestId"))
            if key in seen:
                continue
            seen.add(key)
            ts = o.get("timestamp")
            if not ts:
                continue
            cache_read = u.get("cache_read_input_tokens") or 0
            total = (
                (u.get("input_tokens") or 0)
                + (u.get("output_tokens") or 0)
                + (u.get("cache_creation_input_tokens") or 0)
                + cache_read
            )
            day = days.setdefault(ts[:10], {"all": 0, "fresh": 0})
            day["all"] += total
            day["fresh"] += total - cache_read
    return days


def _day_add(days, day, total, cache_read):
    d = days.setdefault(day, {"all": 0, "fresh": 0})
    d["all"] += total
    d["fresh"] += total - cache_read


def scan_jcode(home):
    """Per UTC day {all, fresh} from jcode sessions, deduped on message id (forks copy messages)."""
    days, seen = {}, set()
    for path in glob.glob(os.path.join(home, ".jcode", "sessions", "session_*.json")):
        try:
            with open(path, encoding="utf-8", errors="ignore") as fh:
                msgs = json.load(fh).get("messages") or []
        except (ValueError, OSError):
            continue
        for m in msgs:
            u = m.get("token_usage") if isinstance(m, dict) else None
            if not isinstance(u, dict) or m.get("id") in seen or not m.get("timestamp"):
                continue
            seen.add(m.get("id"))
            cr = u.get("cache_read_input_tokens") or 0
            # prompt_tokens is the whole prompt (cache included) for every provider; input_tokens is not
            prompt = u.get("prompt_tokens")
            if prompt is None:
                prompt = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + cr
            _day_add(days, m["timestamp"][:10], prompt + (u.get("output_tokens") or 0), cr)
    return days


OMP_HOST = os.environ.get("TOKEN_SPEND_OMP_HOST", "crew")
OMP_QUERY = (
    "import sqlite3,json,os;c=sqlite3.connect('file:'+os.path.expanduser('~/.omp/stats.db')+'?mode=ro',uri=True);"
    "print(json.dumps(c.execute(\"select strftime('%Y-%m-%d',bucket/1000,'unixepoch'),sum(total_tokens),"
    "sum(cache_read_tokens) from message_rollup group by 1\").fetchall()))"
)


def scan_omp():
    """Per UTC day {all, fresh} from the omp stats db on the agent server, {} if unreachable."""
    if not OMP_HOST:
        return {}
    try:
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", OMP_HOST, "python3", "-"],
            input=OMP_QUERY, capture_output=True, text=True, timeout=60,
        ).stdout
        rows = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    days = {}
    for day, total, cr in rows:
        _day_add(days, day, total or 0, cr or 0)
    return days


def scan_grok(home):
    """Per UTC day {all, fresh} from Grok CLI session usage events (one per turn)."""
    days = {}
    for path in glob.glob(os.path.join(home, ".grok", "sessions", "*", "*", "updates.jsonl")):
        day = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime("%Y-%m-%d")
        for o in read_json_lines(path, '"outputTokens"'):
            u = ((o.get("params") or {}).get("update") or {}).get("usage")
            if isinstance(u, dict):
                _day_add(days, day, u.get("totalTokens") or 0, u.get("cachedReadTokens") or 0)
    return days


def scan_claude_mem(home):
    """Per UTC day tokens the claude-mem note-taker spent writing observations and summaries."""
    import sqlite3
    path = os.path.join(home, ".claude-mem", "claude-mem.db")
    days = {}
    if not os.path.exists(path):
        return days
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        for table in ("observations", "session_summaries"):
            for day, n in con.execute(f"select substr(created_at,1,10), sum(discovery_tokens) from {table} group by 1"):
                if day and n:
                    _day_add(days, day, int(n), 0)
        con.close()
    except sqlite3.Error:
        pass
    return days


def codex_day(rel_path):
    m = re.search(r"(\d{4})/(\d{2})/(\d{2})/", rel_path)
    if m:
        return "-".join(m.groups())
    m = re.search(r"rollout-(\d{4}-\d{2}-\d{2})", os.path.basename(rel_path))
    return m.group(1) if m else None


def scan_codex_file(path):
    """(all, fresh) this file adds beyond the cumulative total it started from, or None."""
    first = last = None
    for o in read_json_lines(path, "total_token_usage"):
        info = (o.get("payload") or {}).get("info") or {}
        t = info.get("total_token_usage")
        last_usage = info.get("last_token_usage") or {}
        if not t:
            continue
        if first is None:
            first = {k: (t.get(k) or 0) - (last_usage.get(k) or 0) for k in CODEX_FIELDS}
        last = t
    if last is None:
        return None
    delta = {k: (last.get(k) or 0) - first[k] for k in CODEX_FIELDS}
    return delta["total_tokens"], delta["total_tokens"] - delta["cached_input_tokens"]


def scan_codex(home):
    """Per session file {all, fresh, day}, keyed by file name.

    The name carries a UUID and survives the move from sessions/ to
    archived_sessions/, so an archived session keeps its single ledger entry.
    """
    root = os.path.join(home, ".codex")
    files = {}
    for sub in ("sessions", "archived_sessions"):
        pattern = os.path.join(root, sub, "**", "*.jsonl")
        for path in sorted(glob.glob(pattern, recursive=True)):
            counts = scan_codex_file(path)
            if counts is None:
                continue
            rel = os.path.relpath(path, root)
            files[os.path.basename(rel)] = {"all": counts[0], "fresh": counts[1], "day": codex_day(rel)}
    return files


def scan_stats_cache(home):
    """Lump totals from ~/.claude/stats-cache.json, or None if it is missing."""
    path = os.path.join(home, ".claude", "stats-cache.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    total = cache_read = 0
    for counters in (data.get("modelUsage") or {}).values():
        for key, value in counters.items():
            # maxOutputTokens is a limit, not usage
            if key.endswith("Tokens") and not key.startswith("max") and isinstance(value, (int, float)) and not isinstance(value, bool):
                total += int(value)
                if key == "cacheReadInputTokens":
                    cache_read += int(value)
    return {
        "through": (data.get("lastComputedDate") or "")[:10],
        "since": (data.get("firstSessionDate") or "")[:10],
        "all": total,
        "fresh": total - cache_read,
    }


def load_ledger(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {"version": LEDGER_VERSION, "stats_cache": None, "codex": {}, "claude": {}}


def merge_counts(stored, fresh):
    """Per-field max so a source that shrank (deleted transcripts) never lowers the ledger."""
    for key, counts in fresh.items():
        current = stored.setdefault(key, {})
        for field, value in counts.items():
            if isinstance(value, (int, float)):
                current[field] = max(current.get(field, value), value)
            elif field not in current:
                current[field] = value


def update_ledger(ledger, claude, codex, stats_cache, extra=None):
    # The stats cache is a frozen baseline: record it once and never touch it again.
    if ledger.get("stats_cache") is None and stats_cache is not None:
        ledger["stats_cache"] = stats_cache
    merge_counts(ledger.setdefault("claude", {}), claude)
    merge_counts(ledger.setdefault("codex", {}), codex)
    for name, days in (extra or {}).items():
        merge_counts(ledger.setdefault(name, {}), days)
    return ledger


def save_ledger(ledger, path):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="ledger.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(ledger, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def seed_from(published):
    """Frozen baseline from the published totals, or None if they are unusable."""
    total, fresh, updated = published.get("total"), published.get("fresh"), published.get("updated")
    if not (isinstance(total, int) and isinstance(fresh, int) and isinstance(updated, str) and len(updated) >= 10):
        return None
    return {"through": updated[:10], "since": published.get("since"), "all": total, "fresh": fresh}


def summarize(ledger):
    """Return (per-source {all, fresh}, overall {all, fresh}, earliest day)."""
    seed = ledger.get("published")
    # A published seed already covers every source up to its day, the stats cache included
    base = seed or ledger.get("stats_cache") or {}
    through = base.get("through") or ""
    sources = {
        "published" if seed else "stats_cache": {"all": base.get("all", 0), "fresh": base.get("fresh", 0)},
        "claude": {"all": 0, "fresh": 0},
        "codex": {"all": 0, "fresh": 0},
    }
    days = [base["since"]] if base.get("since") else []
    for name in DAY_SOURCES:
        for day, counts in ledger.get(name, {}).items():
            days.append(day)
            if day <= through:
                continue
            src = sources.setdefault(name, {"all": 0, "fresh": 0})
            src["all"] += counts["all"]
            src["fresh"] += counts["fresh"]
    for counts in ledger.get("codex", {}).values():
        if counts.get("day"):
            days.append(counts["day"])
        if seed and (counts.get("day") or "") <= through:
            continue
        sources["codex"]["all"] += counts["all"]
        sources["codex"]["fresh"] += counts["fresh"]
    totals = {
        "all": sum(s["all"] for s in sources.values()),
        "fresh": sum(s["fresh"] for s in sources.values()),
    }
    return sources, totals, min(days) if days else None


def compute(home, ledger_path, published=None):
    ledger = load_ledger(ledger_path)
    update_ledger(ledger, scan_claude(home), scan_codex(home), scan_stats_cache(home),
                  {"jcode": scan_jcode(home), "omp": scan_omp(), "grok": scan_grok(home),
                   "claude_mem": scan_claude_mem(home)})
    result = summarize(ledger)
    # Counting less than what is published means the ledger was lost and rebuilt from
    # fewer logs. Start from the published total so uploads resume with the next day's usage.
    seed = seed_from(published) if published and not ledger.get("published") else None
    if seed and seed["all"] > result[1]["all"]:
        ledger["published"] = seed
        result = summarize(ledger)
    save_ledger(ledger, ledger_path)
    return result


def recent_per_day(ledger, now):
    """Mean tokens per day over the RATE_DAYS full UTC days before now, or None until the ledger covers them."""
    end = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=RATE_DAYS)).strftime("%Y-%m-%d")
    dated = [(day, c["all"]) for name in DAY_SOURCES for day, c in ledger.get(name, {}).items()]
    # A Codex session gets no day only when its file name and path carry no date, so no window can hold it
    dated += [(c["day"], c["all"]) for c in ledger.get("codex", {}).values() if c.get("day")]
    if not dated or min(day for day, _ in dated) > start:
        return None
    return int(sum(n for day, n in dated if start <= day < end)) // RATE_DAYS


def build_output(totals, since, per_day, now=None):
    now = now or datetime.now(timezone.utc)
    return {
        "total": int(totals["all"]),
        "fresh": int(totals["fresh"]),
        "since": since,
        "updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "per_day": per_day,
    }


def render(output):
    return json.dumps(output, indent=2) + "\n"


def write_output(output, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(render(output))


def summary_line(sources, totals, since):
    parts = [f"{name} {c['all']}/{c['fresh']}" for name, c in sources.items()]
    parts.append(f"total {totals['all']}/{totals['fresh']} since {since}")
    return "  ".join(parts)


def find_gh():
    gh = shutil.which("gh")
    if gh:
        return gh
    for candidate in GH_FALLBACKS:
        if os.path.exists(candidate):
            return candidate
    raise SystemExit("gh CLI not found")


def gh_api(gh, args, body=None):
    cmd = [gh, "api"] + args
    if body is not None:
        cmd += ["--input", "-"]
    return subprocess.run(cmd, input=body, capture_output=True, text=True)


def fetch_published(gh):
    """(blob sha, parsed JSON) of the published file, or None if it is not on the branch yet."""
    got = gh_api(gh, [f"{ENDPOINT}?ref={BRANCH}"])
    if got.returncode != 0:
        if "404" in got.stderr:
            return None
        raise SystemExit(f"gh api GET failed: {got.stderr.strip()}")
    remote = json.loads(got.stdout)
    try:
        current = json.loads(base64.b64decode(remote.get("content") or "").decode())
    except ValueError:
        current = {}
    return remote["sha"], current


def upload(gh, published, output):
    if published is None:
        print(f"{REMOTE_PATH} is not on {BRANCH} yet; skipping upload")
        return
    sha, current = published
    # Never make the card go down
    if output["total"] <= current.get("total", 0):
        print(f"remote total {current.get('total')} is not below {output['total']}; skipping upload")
        return
    body = json.dumps({
        "message": "Update token spend",
        "content": base64.b64encode(render(output).encode()).decode(),
        "sha": sha,
        "branch": BRANCH,
    })
    put = gh_api(gh, ["-X", "PUT", ENDPOINT], body=body)
    if put.returncode != 0:
        raise SystemExit(f"gh api PUT failed: {put.stderr.strip()}")
    print(f"uploaded {REMOTE_PATH} to {BRANCH}")


def plist_path(home):
    return os.path.join(home, "Library", "LaunchAgents", f"{LABEL}.plist")


def install(home):
    import plistlib  # only needed here; the homebrew python3 on this Mac fails to import it

    dest_dir = support_dir(home)
    os.makedirs(dest_dir, exist_ok=True)
    script = os.path.join(dest_dir, "token_spend.py")
    if os.path.abspath(__file__) != os.path.abspath(script):
        shutil.copyfile(os.path.abspath(__file__), script)
    log = os.path.join(home, "Library", "Logs", "token-spend.log")
    plist = plist_path(home)
    os.makedirs(os.path.dirname(plist), exist_ok=True)
    with open(plist, "wb") as fh:
        plistlib.dump({
            "Label": LABEL,
            # /usr/bin/python3 survives Homebrew and Xcode upgrades
            "ProgramArguments": [SYSTEM_PYTHON if os.path.exists(SYSTEM_PYTHON) else os.path.abspath(sys.executable), script, "--upload"],
            "StartInterval": 21600,
            "RunAtLoad": True,
            "StandardOutPath": log,
            "StandardErrorPath": log,
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
        }, fh)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", plist], check=True)
    print(f"installed {plist}")


def uninstall(home):
    plist = plist_path(home)
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    if os.path.exists(plist):
        os.remove(plist)
    print(f"removed {plist}")


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--write", metavar="PATH", help="write tokens.json to PATH")
    parser.add_argument("--upload", action="store_true", help="publish tokens.json to GitHub via gh")
    parser.add_argument("--install", action="store_true", help="install the 6-hourly launchd job")
    parser.add_argument("--uninstall", action="store_true", help="remove the launchd job")
    parser.add_argument("--ledger", metavar="PATH", help="ledger file (default: Application Support)")
    parser.add_argument("--home", metavar="PATH", help="home directory to scan (default: ~)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    home = os.path.abspath(os.path.expanduser(args.home)) if args.home else os.path.expanduser("~")
    if args.install:
        return install(home)
    if args.uninstall:
        return uninstall(home)
    ledger_path = args.ledger or os.path.join(support_dir(home), "ledger.json")
    gh = published = None
    if args.upload:
        gh = find_gh()
        published = fetch_published(gh)
    sources, totals, since = compute(home, ledger_path, published and published[1])
    print(summary_line(sources, totals, since))
    now = datetime.now(timezone.utc)
    output = build_output(totals, since, recent_per_day(load_ledger(ledger_path), now), now)
    if args.write:
        write_output(output, args.write)
    if args.upload:
        upload(gh, published, output)


if __name__ == "__main__":
    main()
