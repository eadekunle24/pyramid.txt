import pytest

from leadhunter import db


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


class FakeResp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


@pytest.fixture
def fake_resp():
    return FakeResp


CFG = {"places_monthly_cap": 900, "audiences": ["smb", "agency"], "niches": ["roofers"], "cities": ["Manchester"],
       "agency_queries": ["marketing agency"], "agency_cities": ["Manchester"], "daily_new_leads": 50,
       "agency_daily_new_leads": 10, "send_mode": "draft", "send_window": "08:30-11:30", "followup_days": [3, 8],
       "min_tier_to_email": "B", "sender_name": "Emmanuel Adekunle", "sender_business": "Eman Web Dev",
       "portfolio_url": "https://emanwebdev.netlify.app"}


def add_lead(conn, pid="p1", name="Apex Roofing", audience="smb", stage="legal_ok", **kw):
    from leadhunter import db
    cols = {"place_id": pid, "name": name, "audience": audience, "stage": stage, "city": "Manchester",
            "niche": "roofers" if audience == "smb" else "marketing agency", "website": f"https://{pid}.co.uk",
            "created_at": db.now_iso(), "legal_status": "ltd_llp"} | kw
    conn.execute(f"INSERT INTO leads ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(cols.values()))
    conn.commit()
    return cols
