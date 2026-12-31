# OpenWA availability monitor (Render Free)

This is an optional read-only monitor for the deployed instance. It runs on the public
repository's default `main` branch, independent of which branch Render deploys.
It does not deploy, restart, send WhatsApp messages, change Supabase, provision
resources or set up paid plans. Keep any application deployment and its verification
separate from this workflow.

## Setup

1. In the Render dashboard, open the OpenWA service and copy the displayed public HTTPS
   origin (the `.onrender.com` address, no path).
2. On the recovery release, use a dedicated random `OPENWA_SUMMARY_TOKEN` with at
   least 32 characters in Render and GitHub Actions. This allows only aggregate
   monitoring. Keep the same secret at both ends. Configure it only after deploying
   the live engine summary. Never commit it or send it in chat.
3. In your dedicated Gmail account, enable 2-Step Verification and create a dedicated
   app password at <https://myaccount.google.com/apppasswords>. App passwords grant
   account access; prefer a dedicated sender account and revoke this password when
   discontinuing monitoring. Some Google accounts do not allow app passwords.
4. In GitHub, open **Settings > Secrets and variables > Actions > Secrets** and add:
   - `OPENWA_MONITOR_URL`: the HTTPS origin from Render.
   - `OPENWA_SUMMARY_TOKEN`: the dedicated monitoring credential. Existing installations without this token can still use `OPENWA_MONITOR_API_KEY` with permission to read sessions.
   - `OPENWA_REPORT_FROM`: your Gmail sender address.
   - `OPENWA_REPORT_TO`: the recipient address.
   - `OPENWA_SMTP_APP_PASSWORD`: the Gmail app password, not the account password.
5. In the **Variables** tab, add `OPENWA_MONITOR_ENABLED` = `true`. No requests
   are made until opted in. The job also skips automatically if the repo is private
   or the selected branch is not main.
6. Open Actions > **OpenWA availability and email reports**, enable the workflow
   if GitHub asks, then select **Run workflow**, branch **main**. Check the job
   summary and your inbox. A failed probe is deliberately a failed workflow even if
   mail delivery succeeds. If there is no ready WhatsApp session, link one in the
   dashboard and manually run again.
7. To suspend monitoring, change the variable to `false` or disable the workflow.
   Revoke the SMTP app password if no longer required.

## Frequency

UTC cron schedules give one read-only check every 10 minutes (at :05, :15, :25,
:35, :45, :55 in UTC). The morning, evening and daily summary schedules add a
check at 09:00, 17:30 and 21:00 IST. A manual run always sends a report.
Email alerts on a newly observed failure or recovery and retries failed email
delivery. Continued failures are included in each planned report rather than
emailing every ten minutes. History errors may cause extra notifications. The
21:00 report describes the rolling prior 24 hours, not calendar-day usage.
The workflow summary records the aggregate results of each run.

Checks use GET requests to `/api/health/ready` including both database indicators.
With the summary token, the authenticated check reads `/api/operations/summary` and
requires a live engine reading no more than two minutes old. Invalid credentials
never trigger a fallback to an administrator key. Without a token, the existing
`/api/health` and `/api/sessions?limit=1000` checks use saved session states.
Each run records attempt and HTTP 502, 503 and 504 counts even after recovery.
These are sampled API results. A dashboard navigation between runs can still fail.
At least one ready session must exist. API responses, session identities, URLs and
secrets are not written to logs or reports; the monitor reports aggregate counts.
A ready session does not prove actual message delivery.

## Free-tier limits

- This repo is public; the standard GitHub-hosted runner is free subject to
  [GitHub Actions usage rules](https://docs.github.com/en/actions/concepts/billing-and-usage).
  The variable and private-repository guard help prevent accidental usage.
- Render Free has 750 workspace instance hours per month, shared among all free web
  services. By design, this monitor can reduce inactivity-related sleeping because
  checks create inbound traffic, but it cannot guarantee uninterrupted service.
  One service continuously active takes 672–744 hours per month; in a 31-day month
  only 6 theoretical hours remain for all other services. Actual Render usage must
  be checked in the dashboard. If the limit is exhausted, Render suspends free
  services. Keep other free services inactive if this service needs the allowance.
- GitHub schedules can be delayed or missed and inactive public repos can have
  their scheduled workflows disabled after 60 days. Render may restart free
  instances at any time. Monitor traffic, usage and outbound connections subject
  to provider terms and quotas. Use paid compute or a suitable self-hosted always-on
  environment if uninterrupted operation is required.
- The email report is a workflow sample, not actual Render billing or continuous
  uptime data. The previous 24-hour workflow counts include email failures and
  exclude skipped/missed/in-progress runs. Check actual usage and the Actions
  history separately. Supabase and WhatsApp have independent limitations.
- The workflow is configured but not live-tested until real secrets are set and
  the first scheduled or manual check succeeds.

Local mocked tests: `python3 -m unittest discover -s scripts -p test_openwa_monitor.py -v`.
