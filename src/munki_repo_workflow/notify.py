"""Notifications: a Slack message and the GitHub job summary.

Both are best effort: a failed notification is logged, never fails the job.
"""

import json
import os
import urllib.request


def slack_webhook(config):
    """The webhook URL, from the env var the config names (unset: no Slack)."""
    name = config.notify.slack_webhook_secret if config else None
    return os.environ.get(name or "SLACK_WEBHOOK_URL") or None


def post_slack(webhook_url, message, log=print, opener=None):
    if not webhook_url:
        log("Slack: no webhook set, nothing sent")
        return False
    req = urllib.request.Request(webhook_url, data=json.dumps(message).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=30) as r:
            log(f"Slack: HTTP {r.status}")
            return True
    except Exception as e:  # never fail a job on its notification
        log(f"Slack: not sent: {e}")
        return False


def slack_message(title, lines=(), ok=True, sections=()):
    """A simple message: a title, lines of text, and optional (heading, lines)
    sections in a second, warning-colored attachment."""
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*"}}]
    if lines:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)[:2900]}})
    attachments = [{"color": "#4bb543" if ok else "#d9534f", "blocks": blocks}]
    for heading, section_lines in sections:
        if section_lines:
            attachments.append({"color": "#f2c744", "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": f":warning: *{heading}*"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(section_lines)[:2900]}},
            ]})
    return {"text": title, "attachments": attachments}


def job_summary(markdown):
    """Append to the GitHub job summary, when running in GitHub Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(markdown.rstrip() + "\n\n")


def md_table(headers, rows):
    def cell(v):
        return str(v).replace("|", "\\|").replace("\n", " ")
    out = ["| " + " | ".join(headers) + " |", "|" + " --- |" * len(headers)]
    out += ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return "\n".join(out)
