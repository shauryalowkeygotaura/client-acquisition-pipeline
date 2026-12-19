import gspread
import pytest
import requests
from gspread.exceptions import APIError
from gspread.utils import rowcol_to_a1

from modules import sheets_writer
from modules.sheets_writer import domain_exists, build_row, HEADERS

def test_headers_complete():
    required = {
        "slug", "company_name", "website", "domain", "contact_name",
        "email", "linkedin_url", "vapi_prompt", "email_subject",
        "email_body", "linkedin_msg", "email_sent", "linkedin_sent",
        "status", "sent_at", "replied_at", "vapi_assistant_id"
    }
    assert required.issubset(set(HEADERS))

def test_build_row_all_fields(sample_research):
    data = {**sample_research, "slug": "meridian-dental",
            "company_website": "https://meridiandental.com",
            "domain": "meridiandental.com",
            "vapi_prompt": "You are...", "email_subject": "Subj",
            "email_body": "Body", "linkedin_msg": "Msg"}
    row = build_row(data)
    assert len(row) == len(HEADERS)
    assert row[HEADERS.index("slug")] == "meridian-dental"
    assert row[HEADERS.index("status")] == "pending"
    assert row[HEADERS.index("email_sent")] == "FALSE"

def test_domain_exists_true():
    existing = [{"domain": "meridiandental.com"}, {"domain": "acme.com"}]
    assert domain_exists("meridiandental.com", existing) is True

def test_domain_exists_false():
    existing = [{"domain": "acme.com"}]
    assert domain_exists("meridiandental.com", existing) is False

def test_domain_exists_case_insensitive():
    existing = [{"domain": "MeridianDental.com"}]
    assert domain_exists("meridiandental.com", existing) is True


class _Sheet:
    def __init__(self): self.reads, self.writes = 0, []
    def col_values(self, n):
        self.reads += 1
        return ["slug", "a", "b"]
    def batch_update(self, data, **k): self.writes.append({d["range"]: d["values"][0][0] for d in data})


def test_marking_a_lead_sent_is_one_read_and_one_write(monkeypatch):
    sheet = _Sheet()
    monkeypatch.setattr(sheets_writer, "get_sheet", lambda tab: sheet)
    sheets_writer.mark_sent("b", "<id>", "me@x.in", status="sent")
    assert sheet.reads == 1 and len(sheet.writes) == 1
    cell = rowcol_to_a1(3, HEADERS.index("email_sent") + 1)
    assert sheet.writes[0][cell] == "TRUE" and len(sheet.writes[0]) == 6
    with pytest.raises(ValueError):
        sheets_writer.update_field("nobody", "status", "x")


def _answers(monkeypatch, *codes):
    codes, calls = list(codes), []

    def request(self, method, *a, **k):
        code = codes.pop(0)
        calls.append(method)
        if code != 200:
            r = requests.Response()
            r.status_code, r._content = code, b'{"error": {"code": %d, "message": "m", "status": "s"}}' % code
            raise APIError(r)
        return "ok"
    monkeypatch.setattr(gspread.HTTPClient, "request", request)
    monkeypatch.setattr(sheets_writer.time, "sleep", lambda s: None)
    return calls, object.__new__(sheets_writer._PatientClient)


def test_quota_is_waited_out_but_a_write_is_never_doubled(monkeypatch):
    calls, client = _answers(monkeypatch, 429, 429, 200)
    assert client.request("post", "u") == "ok" and len(calls) == 3
    calls, client = _answers(monkeypatch, 503, 200)
    assert client.request("get", "u") == "ok"
    calls, client = _answers(monkeypatch, 503, 200)
    with pytest.raises(APIError):
        client.request("post", "u")
    assert len(calls) == 1
