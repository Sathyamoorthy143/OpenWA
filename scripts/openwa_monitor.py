"""Read-only OpenWA probe and Gmail notifications. Python standard library only."""
import datetime as dt
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

RESULT = Path(os.environ.get("RUNNER_TEMP", ".")) / "openwa-monitor-result.json"
UTC = dt.timezone.utc
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
KNOWN = {"created", "initializing", "qr_ready", "authenticating", "ready",
         "disconnected", "action_required", "failed"}
REPORTS = {"30 3 * * *": "Morning report", "0 12 * * *": "Evening report",
           "30 15 * * *": "Daily 24-hour summary"}
WORKFLOW = "openwa-monitor.yml"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def origin(raw):
    value = urllib.parse.urlsplit(raw.strip())
    if (value.scheme != "https" or not value.hostname or value.username or value.password
            or value.path not in ("", "/") or value.query or value.fragment):
        raise ValueError("URL must be a public HTTPS origin without path, credentials or query")
    return f"https://{value.netloc}"


def get_json(url, headers=None, timeout=8):
    request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   **(headers or {})})
    try:
        with OPENER.open(request, timeout=timeout) as response:
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                return response.status, None
            try:
                return response.status, json.loads(raw)
            except (ValueError, UnicodeError):
                return response.status, None
    except urllib.error.HTTPError as error:
        return error.code, None
    except (OSError, ValueError):
        return None, None


def probe(url, key, get=get_json, sleep=time.sleep, clock=time.monotonic, token="", now=time.time):
    start = clock()
    result = {"ready": False, "authenticated": False, "sessions_checked": False,
              "session_counts": {}, "healthy": False, "reason": "Configuration missing"}
    try:
        root = origin(url)
        if not key and not token:
            raise ValueError("Missing API key")
    except (ValueError, AttributeError):
        return result
    # Cold-start recovery is bounded. Retry real checks, never spin in a background loop.
    deadline = start + 100
    gateway_errors = {}
    result["gateway_errors"] = gateway_errors

    def request(path, headers=None):
        status, data = get(root + path, headers) if headers else get(root + path)
        if status in (502, 503, 504):
            gateway_errors[str(status)] = gateway_errors.get(str(status), 0) + 1
        return status, data

    for attempt in range(12):
        result.update(attempts=attempt + 1, ready=False, authenticated=False, sessions_checked=False,
                      session_counts={}, healthy=False, reason="Readiness or database unavailable")
        status, data = request("/api/health/ready")
        result["readiness_http"] = status
        if isinstance(data, dict):
            details = data.get("details")
            if isinstance(details, dict):
                dbs = (details.get("mainDatabase"), details.get("dataDatabase"))
                result["ready"] = (status == 200 and data.get("status") == "ok"
                                   and all(isinstance(db, dict) and db.get("status") == "up"
                                           for db in dbs))
        if result["ready"] and token:
            # Prefer the aggregate-only credential. Never fall back to a more powerful key.
            status, data = request("/api/operations/summary", {"Authorization": "Bearer " + token})
            result["auth_http"] = status
            result["reason"] = "Engine summary unavailable or token rejected"
            if status in (401, 403, 404):
                break
            if status == 200 and isinstance(data, dict) and data.get("version") == 1:
                result["authenticated"] = True
                engines, timestamp = data.get("engineReady"), data.get("at")
                result["reason"] = "Missing or stale live engine status"
                if (type(engines) is int and 0 <= engines <= 100 and type(timestamp) is int
                        and abs(int(now() * 1000) - timestamp) <= 120000):
                    result.update(sessions_checked=True, session_counts={"live_ready": engines})
                    if engines:
                        result.update(healthy=True, reason="Live engine ready")
                        break
                    result["reason"] = "No live WhatsApp engine ready"
                    if data.get("stopped") and not data.get("attention"):
                        result["reason"] = "No engine ready, stopped sessions present"
                        break
        elif result["ready"]:
            auth = {"X-API-Key": key}
            status, data = request("/api/health", auth)
            result["auth_http"] = status
            result["authenticated"] = (status == 200 and isinstance(data, dict)
                                       and data.get("status") == "ok"
                                       and isinstance(data.get("version"), str))
            result["reason"] = "Authenticated API unavailable or key rejected"
            if status in (401, 403):
                break
            if result["authenticated"]:
                status, rows = request("/api/sessions?limit=1000", auth)
                result["sessions_http"] = status
                result["reason"] = "Session endpoint unavailable"
                if status in (401, 403):
                    break
                if status == 200 and isinstance(rows, list):
                    counts = {}
                    for row in rows:
                        state = row.get("status") if isinstance(row, dict) else None
                        state = state if isinstance(state, str) and state in KNOWN else "unknown"
                        counts[state] = counts.get(state, 0) + 1
                    result.update(sessions_checked=True, session_counts=counts)
                    if counts.get("ready", 0) > 0:
                        result.update(healthy=True, reason="Ready")
                        break
                    result["reason"] = "No ready WhatsApp session"
                    if not rows or counts.get("qr_ready") or counts.get("action_required"):
                        break
        elif status in (400, 401, 403, 404):
            break
        if attempt == 11 or clock() + 5 >= deadline:
            break
        sleep(5)
    result["elapsed_seconds"] = round(clock() - start, 1)
    return result


def github_json(path, get=get_json):
    status, data = get("https://api.github.com" + path, {
        "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
        "X-GitHub-Api-Version": "2022-11-28"})
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError("GitHub monitoring history unavailable")
    return data


def history(now, fetch=github_json):
    """Return completed previous runs in the rolling day, plus last known probe."""
    repo = os.environ["GITHUB_REPOSITORY"]
    current = int(os.environ["GITHUB_RUN_ID"])
    start = (now - dt.timedelta(hours=24)).isoformat(timespec="seconds")
    query = {"branch": "main", "status": "completed", "created": ">=" + start,
             "per_page": 100}
    runs = []
    # 147 planned runs/day; allow manual re-runs but bound API work.
    for page in range(1, 5):
        query["page"] = page
        data = fetch(f"/repos/{repo}/actions/workflows/{WORKFLOW}/runs?" +
                     urllib.parse.urlencode(query))
        batch = data.get("workflow_runs", [])
        runs.extend(r for r in batch if r["id"] != current and r["conclusion"] != "skipped")
        if len(batch) < 100:
            break
    else:
        raise RuntimeError("Monitoring history incomplete")
    runs.sort(key=lambda item: item["created_at"], reverse=True)
    prior = None
    prior_mail_failed = False
    for run in runs[:5]:
        details = fetch(f"/repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=10")
        for job in details.get("jobs", []):
            steps = {step["name"]: step.get("conclusion") for step in job.get("steps", [])}
            outcome = steps.get("Probe health")
            if outcome in ("success", "failure"):
                prior = outcome == "success"
                prior_mail_failed = steps.get("Send report") == "failure"
                break
        if prior is not None:
            break
    stats = {key: sum(r["conclusion"] == key for r in runs)
             for key in ("success", "failure", "cancelled", "timed_out")}
    stats["other"] = len(runs) - sum(stats.values())
    stats["total"] = len(runs)
    return prior, prior_mail_failed, stats


def mail_reason(healthy, prior, previous_mail_failed, slot, event):
    reasons = []
    if event == "workflow_dispatch":
        reasons.append("Manual check")
    elif slot in REPORTS:
        reasons.append(REPORTS[slot])
    if not healthy and (prior is not False or previous_mail_failed):
        reasons.append("Failure alert")
    elif healthy and prior is False:
        reasons.append("Recovery alert")
    elif healthy and prior is None:
        reasons.append("Monitoring started / history unavailable")
    elif healthy and previous_mail_failed:
        reasons.append("Restored reporting")
    return " | ".join(reasons)


def make_body(result, now, stats):
    status = "HEALTHY" if result.get("healthy") else "UNHEALTHY"
    lines = [f"OpenWA: {status}", f"Checked: {now.astimezone(IST):%d %b %Y %I:%M:%S %p} IST",
             f"Reason: {result.get('reason', 'Probe did not complete')}",
             f"Application and databases ready: {bool(result.get('ready'))}",
             f"Authenticated API: {bool(result.get('authenticated'))}",
             f"Session status checked: {bool(result.get('sessions_checked'))}",
             "Session status totals: " + json.dumps(result.get("session_counts", {}), sort_keys=True),
             f"Read attempts: {result.get('attempts', 'unknown')}",
             "HTTP 502/503/504 responses including retries: " + json.dumps(result.get("gateway_errors", {}), sort_keys=True),
             f"Probe duration: {result.get('elapsed_seconds', 'unknown')} seconds", ""]
    if stats is None:
        lines.append("Previous 24h workflow history: unavailable; do not infer uptime.")
    else:
        lines.extend(["Previous 24h completed monitoring workflows (excluding this run):",
                      f"  Success: {stats['success']}; Failure: {stats['failure']}; "
                      f"Cancelled: {stats['cancelled']}; Timed out: {stats['timed_out']}; Other: {stats['other']}",
                      f"  Total recorded: {stats['total']}; planned scheduled runs per day: 147.",
                      "Workflow outcomes also include reporting failures; this is not measured uptime.",
                      "Delayed, missed, in-progress and skipped jobs are not counted."])
    days = (dt.date(now.year + (now.month == 12), 1 if now.month == 12 else now.month + 1, 1)
            - dt.date(now.year, now.month, 1)).days
    lines += ["", f"Render plan estimate: {days * 24}/750 hours if one service runs all month (UTC).",
              "This is a theoretical maximum, not measured Render usage. Other free services share the allowance.",
              "Check actual usage: https://dashboard.render.com/",
              "No WhatsApp messages sent. A ready session is not an end-to-end delivery test.",
              "GitHub schedules and Render Free are best-effort.",
              f"Workflow run: https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"]
    return "\n".join(lines)


def send_mail(subject, body, smtp_factory=smtplib.SMTP_SSL):
    sender = os.environ.get("OPENWA_REPORT_FROM", "").strip()
    recipient = os.environ.get("OPENWA_REPORT_TO", "").strip()
    password = os.environ.get("OPENWA_SMTP_APP_PASSWORD", "").replace(" ", "")
    if not password or not all(re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", x)
                               for x in (sender, recipient)):
        raise ValueError("Set the report sender, recipient and Gmail app password")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, recipient
    msg.set_content(body)
    with smtp_factory("smtp.gmail.com", 465, timeout=20, context=ssl.create_default_context()) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg)


def delivery_summary(url, token, get=get_json):
    """Aggregate only. Call after writing public job summaries."""
    if not token:
        return ""
    unknown = "\n\nDelivery and recovery statistics unavailable."
    try:
        status, data = get(origin(url) + "/api/operations/summary", {"Authorization": "Bearer " + token})
        if status != 200 or data["version"] != 1 or not isinstance(data["messages"], dict):
            return unknown
        counts = [data["messages"].get(key, 0) for key in ("pending", "sent", "delivered", "read", "failed")]
        counts += [data[key] for key in ("reconnects", "loops", "rss", "attention", "stopped")]
        if not all(type(v) is int and 0 <= v <= 10**12 for v in counts):
            return unknown
        pending, sent, delivered, read, failed, reconnects, loops, rss, attention, stopped = counts
        live = data.get("engineReady")
        live = live if type(live) is int and 0 <= live <= 100 else "unknown"
        return ("\n\nOutgoing messages created in the last 24 hours (current status)"
                f"\nPending {pending} | Sent only {sent} | Delivered {delivered} | Read {read} | Failed {failed}"
                f"\nLive ready engines {live} | Process RSS {rss} MiB | Reconnects since boot {reconnects} | Loop alerts {loops}"
                f"\nSessions requiring review {attention} | Intentionally stopped {stopped}")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return unknown


def main(mode):
    if mode == "probe":
        result = probe(os.environ.get("OPENWA_MONITOR_URL", ""),
                       os.environ.get("OPENWA_MONITOR_API_KEY", ""),
                       token=os.environ.get("OPENWA_SUMMARY_TOKEN", ""))
        RESULT.write_text(json.dumps(result), encoding="utf-8")
        # Only booleans, aggregate counts, fixed reasons, status codes and duration are logged.
        print(json.dumps(result, sort_keys=True))
        return 0 if result["healthy"] else 1
    if mode != "report":
        return 2
    try:
        result = json.loads(RESULT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = {"healthy": False, "reason": "Probe did not complete"}
    now = dt.datetime.now(UTC)
    try:
        prior, last_mail_failed, stats = history(now)
    except (RuntimeError, OSError, ValueError, KeyError):
        prior, last_mail_failed, stats = None, False, None
    subject = mail_reason(bool(result.get("healthy")), prior, last_mail_failed,
                          os.environ.get("MONITOR_SCHEDULE", ""), os.environ.get("MONITOR_EVENT", ""))
    body = make_body(result, now, stats)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write("## OpenWA monitoring\n\n" + body + "\n")
    if subject:
        try:
            body += delivery_summary(os.environ.get("OPENWA_MONITOR_URL", ""),
                                     os.environ.get("OPENWA_SUMMARY_TOKEN", ""))
            send_mail("[OpenWA] " + subject + (" — HEALTHY" if result.get("healthy") else " — UNHEALTHY"), body)
            print("Email report sent.")
        except (OSError, ValueError, smtplib.SMTPException):
            # Never log SMTP error bodies, addresses or credentials.
            print("Email report failed; check the Gmail app password and recipient configuration.", file=sys.stderr)
            return 1
    else:
        print("No report due; service state unchanged.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
