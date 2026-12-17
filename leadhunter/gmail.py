"""Thin Gmail API wrapper. Tests use a fake with the same methods."""
from __future__ import annotations

import base64
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/gmail.send",
          "https://www.googleapis.com/auth/gmail.readonly",
          "https://www.googleapis.com/auth/gmail.compose"]


def build_raw(sender_name: str, sender: str, to: str, subject: str, body: str,
              in_reply_to: str | None = None, references: str | None = None) -> str:
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    msg["List-Unsubscribe"] = f"<mailto:{sender}?subject=unsubscribe>"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def header(msg: dict, name: str) -> str:
    for h in (msg.get("payload") or {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def plain_body(msg: dict) -> str:
    """The text/plain part of a Gmail API message (format=full), or its snippet."""
    def walk(part):
        if part.get("mimeType", "").startswith("text/plain") and (part.get("body") or {}).get("data"):
            return base64.urlsafe_b64decode(part["body"]["data"] + "==").decode("utf-8", "replace")
        for p in part.get("parts") or []:
            t = walk(p)
            if t:
                return t
        return ""
    return walk(msg.get("payload") or {}) or msg.get("snippet", "")


# The desktop app looks for this exact text to show its "Reconnect Gmail" button.
GMAIL_EXPIRED = ("Gmail access has expired or was revoked. Reconnect Gmail "
                 "(desktop app: Setup > Connect Gmail; VM: python -m leadhunter gmail-auth).")


class Gmail:
    """Real Gmail API client for SENDER_EMAIL. OAuth token lives in data/token.json."""

    def __init__(self, token_path: Path, client_secret_path: Path | None = None):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        if not token_path.exists():
            raise SystemExit("No Gmail token. Run: python -m leadhunter gmail-auth (see README).")
        from google.auth.exceptions import RefreshError

        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if not creds.valid:
            if not (creds.expired and creds.refresh_token):
                raise SystemExit(GMAIL_EXPIRED)
            try:
                creds.refresh(Request())
            except RefreshError:
                raise SystemExit(GMAIL_EXPIRED) from None
            token_path.write_text(creds.to_json())
            token_path.chmod(0o600)
        self.svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        self.users = self.svc.users()

    def send(self, raw: str, thread_id: str | None = None) -> dict:
        body = {"raw": raw} | ({"threadId": thread_id} if thread_id else {})
        return self.users.messages().send(userId="me", body=body).execute()   # {id, threadId}

    def create_draft(self, raw: str, thread_id: str | None = None) -> dict:
        msg = {"raw": raw} | ({"threadId": thread_id} if thread_id else {})
        return self.users.drafts().create(userId="me", body={"message": msg}).execute()  # {id, message:{id,threadId}}

    def get_message(self, msg_id: str, fmt: str = "full") -> dict:
        return self.users.messages().get(userId="me", id=msg_id, format=fmt).execute()

    def get_thread(self, thread_id: str) -> dict:
        return self.users.threads().get(userId="me", id=thread_id, format="full").execute()

    def search(self, query: str, limit: int = 100) -> list[str]:
        res = self.users.messages().list(userId="me", q=query, maxResults=limit).execute()
        return [m["id"] for m in res.get("messages", [])]


def authorise(client_secret_path: Path, token_path: Path) -> None:
    """One-time OAuth. Run on a machine with a browser, then copy data/token.json to the VM."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_path), SCOPES)
    creds = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json())
    token_path.chmod(0o600)
