import base64
import email
import time


def b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode()


class FakeGmail:
    """Same methods as leadhunter.gmail.Gmail, storing messages in Gmail API format."""

    def __init__(self, sender="me@outreach.co.uk"):
        self.sender, self.sent, self.drafts = sender, [], []
        self.threads, self.msgs, self.search_results = {}, {}, {}
        self.n = 0

    def _store(self, headers: dict, body: str, thread_id=None, labels=("SENT",)):
        self.n += 1
        mid, tid = f"m{self.n}", thread_id or f"t{self.n}"
        api = {"id": mid, "threadId": tid, "labelIds": list(labels), "snippet": body[:100],
               "internalDate": str(int(time.time() * 1000)),
               "payload": {"mimeType": "text/plain", "headers": [{"name": k, "value": v} for k, v in headers.items()],
                           "body": {"data": b64(body)}}}
        self.msgs[mid] = api
        self.threads.setdefault(tid, {"id": tid, "messages": []})["messages"].append(api)
        return api

    def _parse(self, raw):
        m = email.message_from_bytes(base64.urlsafe_b64decode(raw))
        return dict(m.items()), m.get_payload(decode=True).decode()

    def send(self, raw, thread_id=None):
        headers, body = self._parse(raw)
        m = self._store(headers, body, thread_id)
        self.sent.append(m)
        return {"id": m["id"], "threadId": m["threadId"]}

    def create_draft(self, raw, thread_id=None):
        headers, body = self._parse(raw)
        self.n += 1
        d = {"id": f"d{self.n}", "message": {"id": f"dm{self.n}", "threadId": thread_id or f"t{self.n}"},
             "headers": headers, "body": body}
        self.drafts.append(d)
        return {"id": d["id"], "message": d["message"]}

    def get_message(self, msg_id, fmt="full"):
        return self.msgs[msg_id]

    def get_thread(self, thread_id):
        return self.threads.get(thread_id, {"messages": []})

    def search(self, query, limit=100):
        for key, ids in self.search_results.items():
            if key in query:
                return ids
        return []

    # test helpers
    def incoming(self, thread_id, frm, subject, body, **headers):
        return self._store({"From": frm, "Subject": subject, **headers}, body, thread_id, labels=("INBOX",))

    def headers_of(self, api_msg):
        return {h["name"]: h["value"] for h in api_msg["payload"]["headers"]}
