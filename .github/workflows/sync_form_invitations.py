#!/usr/bin/env python3
"""Sync Microsoft Forms onboarding responses with GitHub org invitations.

Downloads an Excel file of form responses (shared via OneDrive link),
checks each GitHub username against the organization membership, and
sends invitations to non-members.

Usage:
    python3 sync_form_invitations.py [--dry-run]

Environment variables:
    EXCEL_DOWNLOAD_URL   - Direct download URL for the shared Excel file
    GH_ORG_ADMIN_TOKEN   - GitHub PAT with admin:org scope
"""

import argparse
import logging
import os
import sys
import tempfile
import time

import openpyxl
import requests

class ColorFormatter(logging.Formatter):
    """Logging formatter with ANSI colors (disabled when not a TTY)."""

    COLORS = {
        logging.DEBUG: "\033[90m",     # gray
        logging.INFO: "\033[36m",      # cyan
        logging.WARNING: "\033[33m",   # yellow
        logging.ERROR: "\033[31m",     # red
        logging.CRITICAL: "\033[1;31m",  # bold red
    }
    RESET = "\033[0m"

    def __init__(self, use_color=True):
        super().__init__(fmt="[%(levelname)s] %(message)s")
        self.use_color = use_color

    def format(self, record):
        if self.use_color:
            color = self.COLORS.get(record.levelno, "")
            record.levelname = f"{color}{record.levelname}{self.RESET}"
        return super().format(record)


handler = logging.StreamHandler()
handler.setFormatter(ColorFormatter(use_color=sys.stderr.isatty()))
logging.basicConfig(level=logging.INFO, handlers=[handler])
logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
GITHUB_ORG = "webuild-consortium"
MAX_RETRIES = 3
RETRY_BACKOFF = 2  # seconds, doubled each retry


def github_request(method, path, token, json_body=None):
    """Make an authenticated GitHub API request with retry logic."""
    url = f"{GITHUB_API}{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.request(method, url, headers=headers, json=json_body, timeout=30)
            # Handle rate limiting
            if resp.status_code == 403 and "rate limit" in resp.text.lower():
                retry_after = int(resp.headers.get("Retry-After", RETRY_BACKOFF * (2 ** attempt)))
                logger.warning("Rate limited, waiting %d seconds...", retry_after)
                time.sleep(retry_after)
                continue
            return resp
        except requests.RequestException as e:
            if attempt < MAX_RETRIES - 1:
                wait = RETRY_BACKOFF * (2 ** attempt)
                logger.warning("Request failed (%s), retrying in %ds...", e, wait)
                time.sleep(wait)
            else:
                raise
    return resp


def download_excel(url):
    """Download Excel file from sharing URL, return path to temp file."""
    logger.info("Downloading Excel file...")
    resp = requests.get(url, timeout=60, allow_redirects=True)
    resp.raise_for_status()
    tmp = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    tmp.write(resp.content)
    tmp.close()
    logger.info("Downloaded %d bytes to %s", len(resp.content), tmp.name)
    return tmp.name


def find_columns(header_row):
    """Auto-detect email and GitHub username columns from header row.

    Returns (email_idx, github_idx) as 0-based indices, or raises if not found.
    """
    email_idx = None
    github_idx = None
    for idx, cell in enumerate(header_row):
        val = str(cell).strip().lower() if cell else ""
        # Prefer "email address" over bare "email" (avoid Forms metadata columns)
        if "email address" in val:
            email_idx = idx
        elif "email" in val and email_idx is None:
            email_idx = idx
        if "github" in val and github_idx is None:
            github_idx = idx
    if github_idx is None:
        raise ValueError(
            f"Could not find a GitHub username column in headers: {header_row}. "
            "Expected a column header containing 'github'."
        )
    if email_idx is None:
        logger.warning("Could not find an email column — email-based fallback invitations will not work.")
    return email_idx, github_idx


def parse_responses(filepath):
    """Parse Excel file and return list of (email, github_username) tuples."""
    wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    if len(rows) < 2:
        logger.info("Excel file has no data rows (only header or empty).")
        return []

    header = rows[0]
    logger.info("Columns found: %s", [str(h) for h in header])
    email_idx, github_idx = find_columns(header)
    logger.info("Using column %d for email, column %d for GitHub username", email_idx or -1, github_idx)

    responses = []
    for row_num, row in enumerate(rows[1:], start=2):
        github_user = str(row[github_idx]).strip() if github_idx < len(row) and row[github_idx] else ""
        email = ""
        if email_idx is not None and email_idx < len(row) and row[email_idx]:
            email = str(row[email_idx]).strip()

        # Clean up GitHub username — remove @ prefix and URL prefixes
        if github_user.startswith("@"):
            github_user = github_user[1:]
        if "github.com/" in github_user:
            github_user = github_user.split("github.com/")[-1].strip("/")

        if not github_user:
            logger.debug("Row %d: empty GitHub username, skipping.", row_num)
            continue

        responses.append((email, github_user))

    return responses


def validate_github_user(token, username):
    """Check if a GitHub user exists. Returns user ID if found, None otherwise."""
    resp = github_request("GET", f"/users/{username}", token)
    if resp.status_code == 200:
        return resp.json().get("id")
    if resp.status_code == 404:
        return None
    logger.warning("Unexpected status %d checking user %s: %s", resp.status_code, username, resp.text)
    return None


def check_membership(token, org, username):
    """Check if user is an org member. Returns 'member', 'not_member', or 'error'."""
    resp = github_request("GET", f"/orgs/{org}/members/{username}", token)
    if resp.status_code == 204:
        return "member"
    if resp.status_code == 404:
        return "not_member"
    if resp.status_code == 302:
        # Requester is not an org member — token may lack permissions
        return "not_member"
    logger.warning("Unexpected status %d checking membership for %s: %s", resp.status_code, username, resp.text)
    return "error"


def get_pending_invitations(token, org):
    """Fetch all pending org invitations. Returns set of lowercase usernames."""
    pending = set()
    page = 1
    while True:
        resp = github_request("GET", f"/orgs/{org}/invitations?per_page=100&page={page}", token)
        if resp.status_code != 200:
            logger.warning("Failed to fetch pending invitations (page %d): %d", page, resp.status_code)
            break
        data = resp.json()
        if not data:
            break
        for inv in data:
            login = inv.get("login")
            if login:
                pending.add(login.lower())
            email = inv.get("email")
            if email:
                pending.add(email.lower())
        page += 1
    return pending


def get_expired_invitations(token, org):
    """Fetch failed/expired org invitations.

    Returns a dict mapping lowercase login/email to the most recent failure
    timestamp (ISO-8601 string, or None if GitHub did not report one).

    GitHub rejects a re-invite for a short cooldown period after an invitation
    expires, and does so with an opaque 422 whose message carries no reason.
    This lets us tell that case apart from a genuine failure.
    """
    expired = {}
    page = 1
    while True:
        resp = github_request("GET", f"/orgs/{org}/failed_invitations?per_page=100&page={page}", token)
        if resp.status_code != 200:
            # Non-fatal: we simply lose the ability to classify cooldown 422s.
            logger.warning("Failed to fetch expired invitations (page %d): %d", page, resp.status_code)
            break
        data = resp.json()
        if not data:
            break
        for inv in data:
            failed_at = inv.get("failed_at")
            for key in (inv.get("login"), inv.get("email")):
                if not key:
                    continue
                key = key.lower()
                # Keep the most recent failure per identity
                if key not in expired or (failed_at or "") > (expired[key] or ""):
                    expired[key] = failed_at
        page += 1
    return expired


def send_invitation(token, org, user_id=None, email=None):
    """Send an org invitation.

    Returns 'ok', 'already_member', 'already_invited', 'unprocessable', or 'error'.

    'unprocessable' is a 422 that GitHub declined to explain. GitHub returns it
    when inviting by user ID someone whose earlier invitation expired, while an
    invitation by email for the same person succeeds, so the caller retries by email.
    """
    body = {}
    if user_id:
        body["invitee_id"] = user_id
    elif email:
        body["email"] = email
    else:
        return "error"

    resp = github_request("POST", f"/orgs/{org}/invitations", token, json_body=body)
    if resp.status_code == 201:
        return "ok"

    if resp.status_code == 422:
        resp_text = resp.text.lower()
        if "already a part of" in resp_text or "already a member" in resp_text:
            logger.info("User (user_id=%s, email=%s) is already in the org.", user_id, email)
            return "already_member"
        if "already been invited" in resp_text:
            logger.info("User (user_id=%s, email=%s) already has a pending invitation.", user_id, email)
            return "already_invited"
        # Generic "unprocessable" 422 — no reason given by the API.
        return "unprocessable"

    logger.error("Failed to invite (user_id=%s, email=%s): %d %s", user_id, email, resp.status_code, resp.text)
    return "error"


def write_summary(summary_lines):
    """Write summary to GitHub Actions step summary if available."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as f:
            f.write("\n".join(summary_lines) + "\n")


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Sync Microsoft Forms onboarding responses with GitHub org invitations.",
        epilog=(
            "Required environment variables:\n"
            "  EXCEL_DOWNLOAD_URL   Direct download URL for the shared Excel file\n"
            "  GH_ORG_ADMIN_TOKEN   GitHub PAT with admin:org scope\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview only — no invitations will be sent",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    excel_url = os.environ.get("EXCEL_DOWNLOAD_URL", "")
    gh_token = os.environ.get("GH_ORG_ADMIN_TOKEN", "")

    if not excel_url:
        logger.critical("EXCEL_DOWNLOAD_URL environment variable is not set.")
        sys.exit(1)
    if not gh_token:
        logger.critical("GH_ORG_ADMIN_TOKEN environment variable is not set.")
        sys.exit(1)

    org = GITHUB_ORG
    dry_run = args.dry_run

    if dry_run:
        yellow = "\033[33m" if sys.stderr.isatty() else ""
        reset = "\033[0m" if sys.stderr.isatty() else ""
        print(f"{yellow}=== DRY RUN MODE — no invitations will be sent ==={reset}", file=sys.stderr)

    # Download and parse Excel
    filepath = download_excel(excel_url)
    try:
        responses = parse_responses(filepath)
    finally:
        os.unlink(filepath)

    # Deduplicate responses by GitHub username (case-insensitive)
    total_from_spreadsheet = len(responses)
    seen_users = set()
    unique_responses = []
    duplicates_removed = 0
    for email, github_user in responses:
        key = github_user.lower()
        if key in seen_users:
            duplicates_removed += 1
            logger.debug("Skipping duplicate response for '%s'.", github_user)
            continue
        seen_users.add(key)
        unique_responses.append((email, github_user))
    if duplicates_removed:
        logger.info("Removed %d duplicate response(s) (by GitHub username).", duplicates_removed)
    responses = unique_responses

    if not responses:
        logger.info("No form responses to process.")
        write_summary(["## Sync Form Invitations", "No form responses to process."])
        return

    logger.info("Found %d form responses to process.", len(responses))

    # Fetch pending invitations once (avoid per-user API calls)
    pending_invitations = get_pending_invitations(gh_token, org)
    logger.info("Found %d pending invitations.", len(pending_invitations))

    # Fetch expired invitations to explain otherwise-opaque 422 responses
    expired_invitations = get_expired_invitations(gh_token, org)
    logger.info("Found %d identities with expired invitations.", len(expired_invitations))

    # Process each response
    stats = {
        "already_member": 0,
        "already_pending": 0,
        "invited": 0,
        "invalid_user": 0,
        "error": 0,
        "skipped": 0,
        "already_in_org": 0,
        "cooldown": 0,
    }
    results = []
    # Expired invitations among the people in this spreadsheet (not org-wide)
    expired_in_scope = []

    for email, github_user in responses:
        # Record any previously expired invitation for this person, whatever
        # their current status, so the summary can report on invitation drop-off.
        prior_failure = expired_invitations.get(github_user.lower())
        if prior_failure is None and email:
            prior_failure = expired_invitations.get(email.lower())
        if prior_failure is not None:
            expired_in_scope.append((github_user, prior_failure))

        # Check if already pending
        if github_user.lower() in pending_invitations or (email and email.lower() in pending_invitations):
            logger.info("%-25s — already has pending invitation, skipping.", github_user)
            stats["already_pending"] += 1
            results.append((github_user, "already pending"))
            continue

        # Check org membership
        membership = check_membership(gh_token, org, github_user)
        if membership == "member":
            logger.info("%-25s — already a member.", github_user)
            stats["already_member"] += 1
            results.append((github_user, "already member"))
            continue
        if membership == "error":
            stats["error"] += 1
            results.append((github_user, "error checking membership"))
            continue

        # Validate GitHub user exists
        user_id = validate_github_user(gh_token, github_user)
        if user_id is None and not email:
            logger.warning("%-25s — GitHub user not found and no email for fallback.", github_user)
            stats["invalid_user"] += 1
            results.append((github_user, "user not found, no email"))
            continue

        # Send invitation
        if dry_run:
            method = f"by user_id={user_id}" if user_id else f"by email={email}"
            logger.info("%-25s — WOULD invite (%s).", github_user, method)
            stats["invited"] += 1
            results.append((github_user, f"would invite ({method})"))
            pending_invitations.add(github_user.lower())
            if email:
                pending_invitations.add(email.lower())
        else:
            result = send_invitation(gh_token, org, user_id=user_id, email=email if not user_id else None)
            if result == "unprocessable" and user_id and email:
                logger.info("%-25s — invite by user_id rejected, retrying by email.", github_user)
                result = send_invitation(gh_token, org, email=email)
            if result == "ok":
                logger.info("%-25s — invitation sent!", github_user)
                stats["invited"] += 1
                results.append((github_user, "invited"))
                pending_invitations.add(github_user.lower())
                if email:
                    pending_invitations.add(email.lower())
            elif result == "already_member":
                logger.info("%-25s — already in org (different identity).", github_user)
                stats["already_in_org"] += 1
                results.append((github_user, "already in org (different identity)"))
            elif result == "already_invited":
                stats["already_pending"] += 1
                results.append((github_user, "already invited"))
                pending_invitations.add(github_user.lower())
                if email:
                    pending_invitations.add(email.lower())
            elif result == "unprocessable":
                # GitHub gave a 422 with no reason and the email retry (if any
                # email was available) failed too. If this identity has an
                # expired invitation on record, flag it for manual follow-up
                # without failing the run.
                failed_at = expired_invitations.get(github_user.lower())
                if failed_at is None and email:
                    failed_at = expired_invitations.get(email.lower())
                if failed_at is not None:
                    logger.warning(
                        "%-25s — expired invitation (%s), could not re-invite, needs manual follow-up.",
                        github_user,
                        failed_at,
                    )
                    stats["cooldown"] += 1
                    results.append((github_user, f"expired invitation, could not re-invite (expired {failed_at})"))
                else:
                    logger.error(
                        "%-25s — unprocessable 422 with no expired invitation on record.",
                        github_user,
                    )
                    stats["error"] += 1
                    results.append((github_user, "invitation failed (unprocessable)"))
            else:
                stats["error"] += 1
                results.append((github_user, "invitation failed"))

    # Print summary
    use_color = sys.stdout.isatty()
    BOLD = "\033[1m" if use_color else ""
    DIM = "\033[90m" if use_color else ""
    GREEN = "\033[32m" if use_color else ""
    YELLOW = "\033[33m" if use_color else ""
    RED = "\033[31m" if use_color else ""
    RESET = "\033[0m" if use_color else ""

    print()
    print(f"{DIM}{'=' * 55}{RESET}")
    print(f"  {BOLD}Sync Form Invitations — Summary{RESET}")
    if dry_run:
        print(f"  {YELLOW}(DRY RUN — no invitations were sent){RESET}")
    print(f"{DIM}{'=' * 55}{RESET}")
    print(f"  Spreadsheet rows:     {BOLD}{total_from_spreadsheet}{RESET}")
    print(f"  Duplicates removed:   {DIM}{duplicates_removed}{RESET}")
    print(f"  Unique to process:    {BOLD}{len(responses)}{RESET}")
    print(f"{DIM}{'-' * 55}{RESET}")
    print(f"  Already members:      {DIM}{stats['already_member']}{RESET}")
    print(f"  Already pending:      {DIM}{stats['already_pending']}{RESET}")
    print(f"  Already in org (422): {DIM}{stats['already_in_org']}{RESET}")
    print(f"  Invited:              {GREEN}{stats['invited']}{RESET}")
    print(f"  Expired, not re-invited: {YELLOW}{stats['cooldown']}{RESET}")
    print(f"  Invalid/not found:    {YELLOW}{stats['invalid_user']}{RESET}")
    print(f"  Errors:               {RED}{stats['error']}{RESET}")
    print(f"{DIM}{'-' * 55}{RESET}")
    print(f"  Expired invitations (this spreadsheet): {YELLOW}{len(expired_in_scope)}{RESET}")
    print(f"  Expired invitations (org-wide):         {DIM}{len(expired_invitations)}{RESET}")
    print(f"{DIM}{'=' * 55}{RESET}")
    print(f"\n  View members: https://github.com/orgs/{org}/people")

    # GitHub Actions summary
    summary = [
        "## Sync Form Invitations",
        "",
        f"**Mode:** {'Dry run' if dry_run else 'Live'}",
        f"**Organization:** {org}",
        "",
        "| Metric | Count |",
        "|--------|-------|",
        f"| Spreadsheet rows | {total_from_spreadsheet} |",
        f"| Duplicates removed | {duplicates_removed} |",
        f"| **Unique to process** | **{len(responses)}** |",
        f"| Already members | {stats['already_member']} |",
        f"| Already pending | {stats['already_pending']} |",
        f"| Already in org (via email) | {stats['already_in_org']} |",
        f"| Invited | {stats['invited']} |",
        f"| Expired, not re-invited | {stats['cooldown']} |",
        f"| Invalid/not found | {stats['invalid_user']} |",
        f"| Errors | {stats['error']} |",
        "",
        "### Expired invitations",
        "",
        f"**{len(expired_in_scope)}** of the {len(responses)} people in this spreadsheet have "
        f"previously let an invitation expire unaccepted "
        f"({len(expired_invitations)} identities org-wide).",
        "",
    ]
    if expired_in_scope:
        summary += [
            "| GitHub Username | Last expired |",
            "|-----------------|--------------|",
        ]
        for username, failed_at in sorted(expired_in_scope, key=lambda r: r[1] or "", reverse=True):
            summary.append(f"| `{username}` | {failed_at or 'unknown'} |")
        summary.append("")
    summary += [
        "### Details",
        "",
        "| GitHub Username | Status |",
        "|-----------------|--------|",
    ]
    for username, status in results:
        summary.append(f"| `{username}` | {status} |")
    summary.append("")
    summary.append(f"[View organization members](https://github.com/orgs/{org}/people)")

    write_summary(summary)

    # Fail only on errors that suggest something is actually broken, rather
    # than on per-user conditions that resolve themselves. A cooldown or an
    # unresolvable individual row should not mask an otherwise healthy sync;
    # a systemic fault (bad token, org invite cap, API outage) should.
    if stats["error"] > 0:
        # If every attempted invitation failed, treat it as systemic.
        attempted = stats["invited"] + stats["error"] + stats["cooldown"]
        if stats["invited"] == 0 and stats["error"] == attempted and attempted > 1:
            logger.critical(
                "All %d invitation attempts failed — likely a systemic problem "
                "(token scope, org invitation limit, or API outage).",
                attempted,
            )
            sys.exit(1)
        logger.warning(
            "%d individual invitation(s) failed; the rest of the sync succeeded.",
            stats["error"],
        )


if __name__ == "__main__":
    main()
