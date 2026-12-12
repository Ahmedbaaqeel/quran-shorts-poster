#!/usr/bin/env python3
"""Daily health check for both posting accounts (runs on GitHub Actions).

  python health.py            check both accounts, write health.json
  python health.py --account quran|hadith --out x.json   one account (used by the above)

Every account gets the same checks, on every Buffer channel it posts to:
  1. posts due in the last 36 hours really went out (Buffer status "sent")
  2. today's post was queued on every platform
  3. the Buffer queue holds exactly one post per platform for every day in the
     queue_ahead window, at the right time, with the right caption, no strays
  4. every remaining day has its video file and caption, at least 3 videos left
  5. no failed GitHub runs in the last 26 hours, and the account's queue
     workflow ran successfully

Fixes it makes on its own (unless DRY_RUN=1, which only reports them):
  - a queued post missing from Buffer is queued again
  - a duplicate queued post is deleted from Buffer
  - a post Buffer marked as failed is retried once (about 10 minutes later)
  - a day that is due but was never queued is posted now

Secrets: BUFFER_API_KEY_QURAN and BUFFER_API_KEY_HADITH. Standard library only
(plus ffmpeg for the hook card check).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
NOW = datetime.now(timezone.utc)
MIN_VIDEOS_LEFT = 3

ACCOUNTS = {
    "quran": {"label": "qurano_97", "dir": "", "key_env": "BUFFER_API_KEY_QURAN", "workflow": "post.yml",
              "since": None, "hook": False, "arabic_only": False},
    "hadith": {"label": "Haditho_97", "dir": "hadith", "key_env": "BUFFER_API_KEY_HADITH",
               "workflow": "hadith-buffer.yml",
               # Posts queued before this went through another Buffer account, which this key cannot see.
               "since": datetime(2026, 11, 27, tzinfo=timezone.utc), "hook": True, "arabic_only": True},
}
SERVICES = ("instagram", "tiktok", "youtube", "facebook")
WANTED_FIELDS = ["id", "status", "dueAt", "sentAt", "createdAt", "text", "externalLink", "error", "errorMessage"]
ALLOWED_LATIN = {"Haditho_97", "Shorts"}


def ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def norm_text(t: str | None) -> str:
    return re.sub(r"\s+", " ", t or "").strip()


# ================================================================ one account

def account_check(name: str, out_path: str) -> int:
    acct = ACCOUNTS[name]
    os.environ["ACCOUNT"] = acct["dir"]
    sys.path.insert(0, str(ROOT))
    import post  # noqa: E402  (reads the account's files on import)

    tz = post.TZ
    today = NOW.astimezone(tz).date()
    problems: list[str] = []
    fixed: list[str] = []
    info: list[str] = []

    def local(dt: datetime | None) -> str:
        return dt.astimezone(tz).strftime("%a %d %b %H:%M") if dt else "?"

    # ------------------------------------------------------------ Buffer
    def post_fields() -> str:
        ty = post.gql('query { __type(name: "Post") { fields { name type { kind name ofType { kind name } } } } }')["__type"]
        have = {f["name"]: f for f in (ty or {}).get("fields") or []}
        out = []
        for fname in WANTED_FIELDS:
            f = have.get(fname)
            if not f:
                continue
            t = f["type"]
            kind = t["kind"] if t["kind"] != "NON_NULL" else t["ofType"]["kind"]
            tname = t["name"] or t["ofType"]["name"]
            if kind in ("SCALAR", "ENUM"):
                out.append(fname)
            elif kind == "OBJECT":
                sub = post.gql('query($n:String!){ __type(name:$n){ fields { name type { kind ofType { kind } } } } }', {"n": tname})["__type"]
                scal = [s["name"] for s in sub["fields"] if (s["type"]["kind"] in ("SCALAR", "ENUM")
                        or (s["type"].get("ofType") or {}).get("kind") in ("SCALAR", "ENUM"))][:4]
                if scal:
                    out.append(f"{fname} {{ {' '.join(scal)} }}")
        return " ".join(out or ["id", "status", "dueAt", "text"])

    def org_of(channel_id: str) -> str:
        for o in post.gql("query { account { organizations { id } } }")["account"]["organizations"]:
            chans = post.gql("query($org: OrganizationId!) { channels(input: {organizationId: $org}) { id } }", {"org": o["id"]})["channels"]
            if any(c["id"] == channel_id for c in chans):
                return o["id"]
        raise SystemExit("Buffer channel not found in any organization")

    def channel_posts(org: str, ch: dict, fields: str) -> list[dict]:
        found: dict[str, dict] = {}
        for status in ("scheduled", "sent", "error"):
            after = None
            for _ in range(10):
                q = ("query($i: PostsInput!, $a: String) { posts(input: $i, first: 50, after: $a) "
                     f"{{ edges {{ node {{ {fields} }} }} pageInfo {{ hasNextPage endCursor }} }} }}")
                inp = {"organizationId": org, "filter": {"channelIds": [ch["id"]], "status": [status]}}
                try:
                    res = post.gql(q, {"i": inp, "a": after})["posts"]
                except SystemExit:
                    try:  # older API shape without paging
                        res = post.gql("query($i: PostsInput!) { posts(input: $i, first: 50) "
                                       f"{{ edges {{ node {{ {fields} }} }} }} }}", {"i": inp})["posts"]
                    except SystemExit as exc:
                        problems.append(f"Could not read Buffer {ch['service'].lower()} '{status}' posts: {exc}")
                        break
                for e in res["edges"]:
                    n = e["node"]
                    n["status"] = str(n.get("status") or status).lower()
                    found[n["id"]] = n
                pi = res.get("pageInfo") or {}
                if not pi.get("hasNextPage"):
                    break
                after = pi.get("endCursor")
        return list(found.values())

    def delete_post(pid: str) -> None:
        post.gql("mutation($i: DeletePostInput!) { deletePost(input: $i) { __typename } }", {"i": {"id": pid}})

    # ------------------------------------------------------------ video + caption checks
    release_sizes: dict[str, int] | None = None

    def video_issue(e: dict) -> str | None:
        nonlocal release_sizes
        if acct["dir"]:  # videos live in the repo
            vid = post.DATA / "videos" / e["file"]
            if not vid.exists():
                return f"video file {e['file']} is missing"
            if vid.stat().st_size != e["size"]:
                return f"{e['file']} size does not match schedule.json"
            if acct["hook"] and has_hook(vid) is False:
                return f"{e['file']} has no hook card at the start"
            return None
        if release_sizes is None:  # videos live in a GitHub release
            release_sizes = release_assets(post.SCHEDULE.get("release_tag", ""))
            if release_sizes is None:
                info.append("Video files not checked (could not read the GitHub release).")
        if release_sizes is None:
            return None
        if e["file"] not in release_sizes:
            return f"video file {e['file']} is missing from the release"
        if release_sizes[e["file"]] != e["size"]:
            return f"{e['file']} size does not match schedule.json"
        return None

    def caption_issue(text: str, svc: str = "instagram") -> str | None:
        if not norm_text(text):
            return "is empty"
        if acct["arabic_only"]:
            words = set(re.findall(r"[A-Za-z][A-Za-z0-9_]*", text))
            bad = sorted(w for w in words if w not in ALLOWED_LATIN)
            if bad:
                return "has non-Arabic words: " + ", ".join(bad[:6])
            if "#Haditho_97" not in text and svc != "tiktok":  # TikTok keeps only 5 hashtags
                return "is missing #Haditho_97"
        return None

    def expected_text(e: dict, svc: str) -> str:
        text = post.reach_caption(e)
        if svc == "tiktok":
            text = post.limit_hashtags(text, int(post.CONFIG.get("tiktok_max_hashtags", 5)))
        return text

    def run_queue(env_extra: dict, what: str) -> bool:
        if DRY_RUN:
            return True
        env = {**os.environ, **env_extra}
        r = subprocess.run([sys.executable, str(ROOT / "post.py"), "queue"], env=env, capture_output=True, text=True)
        print(f"[{acct['label']}] post.py queue {what}\n" + r.stdout + r.stderr, flush=True)
        return r.returncode == 0

    def fix(msg: str, ok: bool = True) -> None:
        if DRY_RUN:
            fixed.append("WOULD: " + msg)
        elif ok:
            fixed.append(msg)
        else:
            problems.append("Fix failed: " + msg)

    # ------------------------------------------------------------ the check
    channels = post.find_channels()  # {svc: channel}
    for s in post.CONFIG["platforms"]:
        if s not in channels:
            problems.append(f"No {s} channel is connected in Buffer.")
    if not channels:
        raise SystemExit("No Buffer channels found for this account")
    org = org_of(next(iter(channels.values()))["id"])
    fields = post_fields()

    def check(final: bool) -> dict:
        posted = post.load_posted()
        sched = post.SCHEDULE["videos"]
        by_file = {e["file"]: e for e in sched}
        bposts: dict[str, list[dict]] = {}
        for svc, ch in channels.items():
            for flag in ("isDisconnected", "isLocked", "isQueuePaused"):
                if ch.get(flag) and not final:
                    problems.append(f"The Buffer {svc} channel is {flag[2:].lower()}: nothing will post there until it is fixed in Buffer.")
            bposts[svc] = channel_posts(org, ch, fields)
        byid = {p["id"]: (svc, p) for svc, ps in bposts.items() for p in ps}

        # buffer id -> (posted key, platform, record)
        known: dict[str, tuple[str, str, dict]] = {}
        for key, rec in posted.items():
            for svc in channels:
                r = rec.get(svc)
                if isinstance(r, dict) and r.get("buffer_post_id") and (
                        not acct["since"] or (ts(r.get("queued_at")) or NOW) >= acct["since"]):
                    known[r["buffer_post_id"]] = (key, svc, rec)

        handled: set[tuple[str, str]] = set()
        retry: dict[str, list[str]] = {}  # file -> platforms to post again

        # 1. posts due in the last 36 hours
        recent = []
        for pid, (key, svc, rec) in known.items():
            bp = (byid.get(pid) or (None, None))[1]
            due = ts((bp or {}).get("dueAt")) or ts((bp or {}).get("sentAt")) or ts(rec[svc].get("due"))
            if due and NOW - timedelta(hours=36) <= due <= NOW - timedelta(minutes=5):
                recent.append((due, svc, pid, key, rec))
        for due, svc, pid, key, rec in sorted(recent):
            handled.add((key, svc))
            bp = (byid.get(pid) or (None, None))[1]
            nm = f"{svc} {rec['file']} ({local(due)})"
            if bp and bp["status"] == "sent":
                link = bp.get("externalLink") or ""
                info.append(f"Posted {nm} at {local(ts(bp.get('sentAt')))} {link}".rstrip())
                if acct["hook"] and key >= "2026-11-28":
                    vid = post.DATA / "videos" / rec["file"]
                    if vid.exists() and has_hook(vid) is False:
                        problems.append(f"{nm} went out without the hook card at the start.")
                issue = caption_issue(bp.get("text") or "", svc)
                if issue and key >= "2026-11-28":
                    problems.append(f"Caption of {nm} {issue}.")
            elif bp and bp["status"] == "error":
                err = json.dumps(bp.get("error") or bp.get("errorMessage") or "", ensure_ascii=False)[:200]
                if f"{svc}_failed" in rec or final:
                    problems.append(f"Buffer could not publish {nm} {err}. Already retried once; needs a look.")
                else:
                    if not DRY_RUN:
                        rec[f"{svc}_failed"] = rec.pop(svc)
                    retry.setdefault(rec["file"], []).append(svc)
                    info.append(f"{nm} failed in Buffer: {err}")
            elif bp and bp["status"] == "scheduled":
                if NOW - due > timedelta(minutes=45):
                    problems.append(f"{nm} is still waiting in Buffer {int((NOW - due).total_seconds() // 60)} minutes after its time.")
            else:
                cap = norm_text(expected_text(by_file[rec["file"]], svc)) if rec["file"] in by_file else ""
                twin = next((p for p in bposts[svc] if p["status"] == "sent" and cap and norm_text(p.get("text")) == cap), None)
                if twin:
                    info.append(f"Posted {nm} (found by caption)")
                else:
                    problems.append(f"{nm} is not in Buffer at all (deleted in Buffer?). Not sure it went out.")
        if retry and not DRY_RUN:
            post.save_posted(posted)
        for f, svcs in retry.items():
            ok = run_queue({"POST_FILE": f}, f"retry {f}")
            fix(f"retried {f} on {', '.join(svcs)} after Buffer failed (goes out in about 10 minutes)", ok)
        if retry and not DRY_RUN:
            posted = post.load_posted()  # post.py changed it; never write back a stale copy

        # 2. today's post never queued on some platform
        for e in sched:
            if post.is_extra(e) or e["date"] != today.isoformat() or final:
                continue
            if any(r.get("file") == e["file"] for k, r in posted.items() if k != e["date"]):
                continue  # posted under another day
            rec = posted.get(e["date"], {})
            missing = [s for s in channels if s not in rec and f"{s}_failed" not in rec and s not in retry.get(e["file"], [])]
            if missing and post.due_time(today) <= NOW + timedelta(minutes=11):
                ok = run_queue({"POST_FILE": e["file"]}, f"today {e['file']}")
                fix(f"today's {e['file']} was never queued on {', '.join(missing)}; posting it now", ok)
                handled |= {(e["date"], s) for s in missing}
                if not DRY_RUN:
                    posted = post.load_posted()

        # 3. the queue window
        needs_queue = False
        seen_ids: set[str] = set()
        for e in post.upcoming(today):
            rec = posted.get(e["date"], {})
            if rec.get("file", e["file"]) != e["file"]:
                continue
            if any(r.get("file") == e["file"] for k, r in posted.items() if k != e["date"]):
                continue  # posted under another key; post.py never queues it twice
            want = post.due_time(datetime.fromisoformat(e["date"]).date())
            for svc in channels:
                r = rec.get(svc) if isinstance(rec.get(svc), dict) else {}
                bp = (byid.get(r.get("buffer_post_id", "")) or (None, None))[1]
                if bp and bp["status"] == "sent":
                    continue
                if (e["date"], svc) in handled or f"{svc}_failed" in rec:
                    continue
                if r and ts(r.get("due")) and ts(r["due"]) <= NOW:
                    continue  # already due: the "last 36 hours" check covers it
                if not bp or bp["status"] != "scheduled":
                    if final:
                        problems.append(f"{e['date']} ({e['file']}) is not queued on {svc}.")
                    else:
                        if r and not DRY_RUN:
                            n = sum(1 for k in rec if k.startswith(f"{svc}_lost"))
                            rec[f"{svc}_lost{n or ''}"] = rec.pop(svc)
                            post.save_posted(posted)
                        needs_queue = True
                        fix(f"{e['date']} ({e['file']}) was missing from the {svc} queue; queued it again")
                    continue
                seen_ids.add(bp["id"])
                due = ts(bp.get("dueAt"))
                if due and abs((due - want).total_seconds()) > 120 and want > NOW + timedelta(minutes=11) and not final:
                    problems.append(f"{e['date']} {svc} is queued for {local(due)}, not {local(want)}.")
                if not final and norm_text(bp.get("text")) != norm_text(expected_text(e, svc)):
                    problems.append(f"{e['date']} {svc} caption in Buffer differs from schedule.json.")
        extras = []
        scheduled_total = 0
        for svc in channels:
            scheduled = [p for p in bposts[svc] if p["status"] == "scheduled"]
            scheduled_total = max(scheduled_total, len(scheduled))
            for p in scheduled:
                if p["id"] in seen_ids:
                    continue
                if p["id"] in known:
                    extras.append(f"{svc} {known[p['id']][2]['file']} at {local(ts(p.get('dueAt')))}")
                    continue
                pday = (ts(p.get("dueAt")) or NOW).astimezone(tz).date()
                twin = next((q for q in scheduled if q["id"] != p["id"] and q["id"] in known
                             and norm_text(q.get("text")) == norm_text(p.get("text"))
                             and (ts(q.get("dueAt")) or NOW).astimezone(tz).date() == pday), None)
                if twin and not final:
                    if not DRY_RUN:
                        delete_post(p["id"])
                    fix(f"deleted a duplicate {svc} post for {local(ts(p.get('dueAt')))}")
                elif not twin:
                    problems.append(f"Unknown post in the {svc} queue at {local(ts(p.get('dueAt')))}: {(p.get('text') or '')[:50]!r}")
            if len(scheduled) >= 10:
                problems.append(f"The {svc} queue holds {len(scheduled)} posts; Buffer's free plan allows 10 per channel.")
        if needs_queue and not final:
            if not run_queue({}, "refill the queue"):
                problems.append("Re-queueing the missing posts failed (see the run log).")

        # 4. remaining videos and captions
        left = [e for e in sched if not post.is_extra(e) and e["date"] > today.isoformat()]
        dates = sorted(e["date"] for e in left)
        if not final:
            if len(left) < MIN_VIDEOS_LEFT:
                problems.append(f"Only {len(left)} videos left after today (minimum {MIN_VIDEOS_LEFT}).")
            post_days = [d[:3].lower() for d in post.CONFIG.get("post_days", [])]
            if dates:
                d = today + timedelta(days=1)
                last = datetime.fromisoformat(dates[-1]).date()
                while d <= last:
                    if d.isoformat() not in dates and (not post_days or d.strftime("%a").lower() in post_days):
                        problems.append(f"No video scheduled for {d}.")
                    d += timedelta(days=1)
                dup = sorted({x for x in dates if dates.count(x) > 1})
                if dup:
                    problems.append("More than one video on: " + ", ".join(dup))
            files_seen: dict[str, str] = {}
            for e in [x for x in sched if x["date"] == today.isoformat() and not post.is_extra(x)] + left:
                if e["file"] in files_seen:
                    problems.append(f"{e['file']} is scheduled twice ({files_seen[e['file']]} and {e['date']}).")
                files_seen[e["file"]] = e["date"]
                issue = video_issue(e)
                if issue:
                    problems.append(f"{e['date']}: {issue}.")
                for svc in channels:
                    issue = caption_issue(expected_text(e, svc), svc)
                    if issue:
                        problems.append(f"{e['date']} {svc} caption {issue}.")
                        break
                if post.CONFIG.get("caption_style") == "reach" and post.reach_caption(e) == e["caption"]:
                    problems.append(f"{e['date']}: caption could not be put in the reach format.")

        return {
            "platforms": sorted(channels),
            "videos_left": len(left),
            "last_date": dates[-1] if dates else None,
            "queued": {svc: sorted(f"{(ts(p.get('dueAt')) or NOW).astimezone(tz):%Y-%m-%d %H:%M}"
                                   for p in bposts[svc] if p["status"] == "scheduled") for svc in channels},
            "queued_extras": extras,
        }

    summary = check(final=False)
    if fixed and not DRY_RUN:
        # Read Buffer and posted.json again after the fixes and report what is still wrong.
        summary = check(final=True)
    result = {"account": acct["label"], "ok": not problems, "problems": list(dict.fromkeys(problems)),
              "fixed": fixed, "info": list(dict.fromkeys(info)), **summary}
    Path(out_path).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


def has_hook(path: Path) -> bool | None:
    """The green question card sits across the upper third at ~0.8 s."""
    try:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", "0.8", "-i", str(path), "-frames:v", "1", "-vf",
                              "crop=iw*0.5:ih*0.03:iw*0.25:ih*0.335,scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                             capture_output=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    if len(raw) < 3:
        return None
    r, g, b = raw[0], raw[1], raw[2]
    return r + g + b < 450 and g >= r and g > b


# ================================================================ GitHub

def gh_get(path: str):
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        return None
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/{path}",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def release_assets(tag: str) -> dict[str, int] | None:
    try:
        rel = gh_get(f"releases/tags/{tag}")
        if rel is None:
            return None
        sizes = {a["name"]: a["size"] for a in rel["assets"]}
        page = 2
        while len(sizes) >= 100 * (page - 1):  # more than one page of assets
            more = gh_get(f"releases/{rel['id']}/assets?per_page=100&page={page}")
            if not more:
                break
            sizes.update({a["name"]: a["size"] for a in more})
            page += 1
        return sizes
    except Exception:  # noqa: BLE001
        return None


def workflow_runs(results: dict) -> None:
    """Failed runs of any workflow in the last 26 hours, and a recent success of each queue workflow."""
    since = (NOW - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        data = gh_get(f"actions/runs?per_page=100&created=%3E{since}")
    except Exception as exc:  # noqa: BLE001
        for r in results.values():
            r["problems"].append(f"Could not read the GitHub runs: {exc}")
        return
    if data is None:
        for r in results.values():
            r["info"].append("GitHub runs not checked (no token).")
        return
    me = os.environ.get("GITHUB_RUN_ID", "")
    runs = [r for r in data["workflow_runs"] if str(r["id"]) != me]
    riyadh = datetime.now().astimezone().tzinfo
    try:
        from zoneinfo import ZoneInfo
        riyadh = ZoneInfo("Asia/Riyadh")
    except Exception:  # noqa: BLE001
        pass
    for r in runs:
        if r.get("conclusion") not in ("failure", "timed_out", "startup_failure"):
            continue
        wf = Path(r.get("path") or r.get("name") or "?").name
        owner = "hadith" if wf.startswith("hadith") else "quran"
        if wf == "health.yml":
            owner = "quran" if "quran" in results else next(iter(results))
        when = ts(r["created_at"]).astimezone(riyadh).strftime("%a %d %b %H:%M")
        results[owner]["problems"].append(f"GitHub run {wf} failed at {when} Riyadh: {r['html_url']}")
    for name, res in results.items():
        wf = ACCOUNTS[name]["workflow"]
        ok = [r for r in runs if Path(r.get("path") or "").name == wf and r.get("conclusion") == "success"]
        if not ok:
            res["problems"].append(f"{wf} has not run successfully in the last 26 hours.")
        else:
            res["info"].append(f"{wf}: {len(ok)} successful run(s) in the last 26 hours.")
    for res in results.values():
        res["ok"] = not res["problems"]


# ================================================================ both accounts

def one_line(results: dict) -> str:
    """Short text for the phone notification."""
    parts = []
    for res in results.values():
        lab = res["account"]
        if res["problems"]:
            parts.append(f"{lab}: {len(res['problems'])} problem(s): " + "; ".join(p[:70] for p in res["problems"][:2]))
        if res["fixed"]:
            parts.append(f"{lab} fixed: " + "; ".join(f[:60] for f in res["fixed"][:2]))
    if not parts:
        return "All OK: both accounts posted, queues full, " + ", ".join(
            f"{r['account']} {r['videos_left']} videos left" for r in results.values())
    return " | ".join(parts)


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--account":
        out = sys.argv[sys.argv.index("--out") + 1]
        return account_check(sys.argv[2], out)

    results: dict[str, dict] = {}
    for name, acct in ACCOUNTS.items():
        key = os.environ.get(acct["key_env"], "")
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as fh:
            out = fh.name
        env = {**os.environ, "BUFFER_API_KEY": key}
        if acct["dir"]:
            env["VIDEO_BASE_URL"] = os.environ.get("HADITH_VIDEO_BASE_URL", "")
        else:
            env["VIDEO_BASE_URL"] = os.environ.get("QURAN_VIDEO_BASE_URL", "")
        if not key:
            results[name] = {"account": acct["label"], "ok": False, "problems": [f"Secret {acct['key_env']} is not set."],
                             "fixed": [], "info": []}
            continue
        r = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--account", name, "--out", out], env=env,
                           capture_output=True, text=True)
        print(r.stdout + r.stderr, flush=True)
        try:
            results[name] = json.loads(Path(out).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["no output"]
            results[name] = {"account": acct["label"], "ok": False, "fixed": [], "info": [],
                             "problems": [f"The check itself crashed: {tail[0][:200]}"]}
    workflow_runs(results)

    tz = None
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Riyadh")
    except Exception:  # noqa: BLE001
        pass
    health = {
        "checked_at": NOW.astimezone(tz).isoformat(timespec="minutes"),
        "dry_run": DRY_RUN,
        "ok": all(r["ok"] for r in results.values()),
        "summary": one_line(results),
        "accounts": results,
    }
    text = json.dumps(health, ensure_ascii=False, indent=2)
    print(text)
    if not DRY_RUN:
        (ROOT / "health.json").write_text(text + "\n", encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        lines = [f"## Health {'✅ all good' if health['ok'] else '⚠️ needs a look'}" + (" (dry run)" if DRY_RUN else ""),
                 health["summary"]]
        for res in results.values():
            lines += ["", f"### {res['account']}: {res.get('videos_left', '?')} videos left (last {res.get('last_date')})"]
            lines += [f"- ❌ {p}" for p in res["problems"]]
            lines += [f"- 🔧 {p}" for p in res["fixed"]]
            lines += [f"- {p}" for p in res["info"]]
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
