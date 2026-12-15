""".dat uploads to CloudMR storage (cloudmr_uploads.py, uploads_app.py, main.py).

Everything runs against a mock CloudMR upload API shaped like
functions/multipart_uploads/handler.py and functions/data/list.py. No real
network, no AWS, nothing is deleted anywhere.
"""

import json
import logging
import time
import uuid
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

import app_state
import main
import uploads_app
from brain_client import BrainClient
from cloudmr_uploads import (
    COMPLETED, FINALIZED, INITIATED, PART_SIZE, InitiateResult, UploadError, UploadStore,
    describe_attachments, normalize_parts, validate_filename, validate_md5, validate_size,
    verify_initiate_response, verify_listed,
)
from conftest import USER_A, USER_B, FakeClock, body, headers, reply_text
from fakes import BRAIN_URL

PUBLIC = "http://localhost:3001"
PREFIX = "/cloudmr-api/uploads"
APP = "MR Optimum"
MD5 = "0123456789abcdef0123456789abcdef"
SIZE = 26_463_584                       # BrainSingleSliceSignal.dat, 3 parts
NAME = "BrainSingleSliceSignal.dat"
ETAG = '"9b2cf535f27731c974343645a3985328"'


def token_for(cmr_id: str) -> str:
    return f"mock-token-for-{cmr_id}"


# ------------------------------------------------------------- mock CloudMR

class FakeUploadAPI:
    """POST /api/upload_initiate, POST /api/upload_finalize, GET /api/data."""

    def __init__(self):
        self.records: dict[str, dict] = {}          # data id -> DynamoDB item
        self.uploads: dict[str, str] = {}           # S3 upload id -> key
        self.calls: list[tuple[str, str, dict | None]] = []
        self.initiate_mode = "ok"    # ok | http_<code> | network | other_user | other_prefix | bad_urls
        self.finalize_mode = "ok"    # ok | http_<code> | network | no_location
        self.list_mode = "ok"        # ok | missing | other_owner | network | http_<code>
        self.transport = httpx.MockTransport(self._handle)

    def _user(self, request):
        auth = request.headers.get("authorization", "")
        assert auth.startswith("Bearer mock-token-for-"), "CloudMR must get the user's own token"
        return auth[len("Bearer mock-token-for-"):]

    @staticmethod
    def _fail(mode, request):
        if mode == "network":
            raise httpx.ConnectError("down", request=request)
        if mode.startswith("http_"):
            return httpx.Response(int(mode[5:]), json={"error": "secret backend detail"})
        return None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        user = self._user(request)
        path = request.url.path
        payload = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, payload))
        if request.method == "POST" and path == "/Prod/api/upload_initiate":
            return self._fail(self.initiate_mode, request) or self._initiate(user, payload)
        if request.method == "POST" and path == "/Prod/api/upload_finalize":
            return self._fail(self.finalize_mode, request) or self._finalize(payload)
        if request.method == "GET" and path == "/Prod/api/data":
            assert request.url.params.get("cloudapp_name") == APP
            return self._fail(self.list_mode, request) or self._list(user)
        return httpx.Response(404)

    def _initiate(self, user, p):
        owner = "cmr-mallory" if self.initiate_mode == "other_user" else user
        prefix_user = "cmr-mallory" if self.initiate_mode == "other_prefix" else user
        key = f"{p['cloudapp_name']}/{prefix_user}/{uuid.uuid4()}_{p['filename']}"
        data_id = str(uuid.uuid4())
        item = {"id": data_id, "user_id": owner, "filename": p["filename"],
                "location": json.dumps({"Key": key, "Bucket": "cloudmr-data-test"}),
                "size": p["filesize"], "md5": p["filemd5"], "cloudapp_id": "app-1"}
        self.records[data_id] = item
        upload_id = f"s3-upload-{uuid.uuid4().hex}"
        self.uploads[upload_id] = key
        count = -(-p["filesize"] // PART_SIZE)
        host = "evil.example.com" if self.initiate_mode == "bad_urls" else "cloudmr-data-test.s3.amazonaws.com"
        urls = [f"https://{host}/{quote(key)}?partNumber={n}&uploadId={upload_id}"
                f"&X-Amz-Signature=sig{n}" for n in range(1, count + 1)]
        return httpx.Response(200, json={"response": item, "uploadId": upload_id,
                                         "partUrls": urls, "Key": key})

    def _finalize(self, p):
        assert self.uploads.get(p["uploadId"]) == p["Key"], "finalize must use the initiated key"
        parts = sorted(p["parts"], key=lambda x: x["partNumber"])
        assert [x["partNumber"] for x in parts] == list(range(1, len(parts) + 1))
        location = None if self.finalize_mode == "no_location" else \
            f"https://cloudmr-data-test.s3.amazonaws.com/{quote(p['Key'])}"
        return httpx.Response(200, json={"message": "Upload completed successfully", "location": location})

    def _list(self, user):
        demo = {"id": str(uuid.uuid4()), "user_id": "demo", "filename": "demo.dat",
                "location": "{}", "is_demo_data": True}
        if self.list_mode == "missing":
            return httpx.Response(200, json=[demo])
        items = [dict(r) for r in self.records.values() if r["user_id"] == user]
        if self.list_mode == "other_owner":
            items = [dict(r, user_id="cmr-mallory") for r in self.records.values()]
        return httpx.Response(200, json=items + [demo])

    def count(self, path_suffix):
        return sum(1 for _, path, _ in self.calls if path.endswith(path_suffix))


@pytest.fixture
def cloudmr(monkeypatch):
    fake = FakeUploadAPI()
    monkeypatch.setattr(app_state, "upload_client", BrainClient(BRAIN_URL, transport=fake.transport))
    monkeypatch.setattr(app_state, "upload_store", UploadStore())
    monkeypatch.setattr(app_state, "UPLOAD_CLOUDAPP_NAME", APP)
    return fake


@pytest.fixture
def api(sm, webui, monkeypatch):
    monkeypatch.setattr(app_state, "OPEN_WEBUI_PUBLIC_URL", PUBLIC)
    monkeypatch.setattr(app_state, "LINK_PUBLIC_ORIGIN", "http://localhost:8002")
    monkeypatch.setattr(app_state, "upload_store", UploadStore())
    return TestClient(uploads_app.app, base_url=PUBLIC)


def link_cmr(sm, user=USER_A, cmr="cmr-alice", sub="sub-alice"):
    sm.set_token(user, token_for(cmr), time.time() + 3600, sub, cloudmr_user_id=cmr)


def auth(webui, user=USER_A):
    return {"Authorization": f"Bearer {webui.sign_in(user)}"}


def start(api, h, name=NAME, size=SIZE, md5=MD5):
    return api.post(PREFIX, json={"name": name, "size": size, "md5": md5}, headers=h)


def parts_for(n, quoted=True):
    etag = ETAG if quoted else ETAG.strip('"').upper()
    return [{"partNumber": i, "etag": etag} for i in range(n, 0, -1)]   # any order


def upload_ok(api, h, name=NAME):
    r = start(api, h, name=name)
    assert r.status_code == 201, r.text
    init = r.json()
    r = api.post(f"{PREFIX}/{init['uploadId']}/complete",
                 json={"parts": parts_for(len(init["partUrls"]))}, headers=h)
    assert r.status_code == 200, r.text
    return init, r.json()["upload"]


# ================================================================ pure rules

@pytest.mark.parametrize("name", [NAME, "BRAIN_noise.DAT", "scan (1).dat", "a+b-c.dat"])
def test_filename_accepts_plain_dat_names(name):
    assert validate_filename(name) == name


@pytest.mark.parametrize("name,code", [
    ("notes.txt", "unsupported_file_type"), ("scan.dat.exe", "unsupported_file_type"),
    (None, "unsupported_file_type"), (".dat", "invalid_filename"),
    ("../etc/passwd.dat", "invalid_filename"), ("a/b.dat", "invalid_filename"),
    ("a\\b.dat", "invalid_filename"), ("line\nbreak.dat", "invalid_filename"),
    ("tick`s.dat", "invalid_filename"), ("x" * 197 + ".dat", "invalid_filename"),
    ("a..b.dat", "invalid_filename"), ("<script>.dat", "invalid_filename"),
])
def test_filename_refuses_unsafe_or_non_dat(name, code):
    with pytest.raises(UploadError) as exc:
        validate_filename(name)
    assert exc.value.code == code


@pytest.mark.parametrize("size", [0, -1, True, 1.5, "10", None])
def test_size_must_be_a_positive_int(size):
    with pytest.raises(UploadError):
        validate_size(size, 100)


def test_size_limit():
    assert validate_size(100, 100) == 100
    with pytest.raises(UploadError) as exc:
        validate_size(101, 100)
    assert exc.value.status == 413


@pytest.mark.parametrize("md5", ["", "0123", MD5.upper(), MD5 + "0", None, "g" * 32])
def test_md5_must_be_lowercase_hex(md5):
    with pytest.raises(UploadError):
        validate_md5(md5)


def test_parts_are_normalized_and_complete():
    out = normalize_parts([{"partNumber": 2, "etag": "ABCDEF0123456789ABCDEF0123456789"},
                           {"partNumber": 1, "etag": ETAG}], 2)
    assert out == [{"partNumber": 1, "etag": ETAG},
                   {"partNumber": 2, "etag": '"abcdef0123456789abcdef0123456789"'}]


@pytest.mark.parametrize("parts", [
    [{"partNumber": 1, "etag": ETAG}],                                          # missing
    [{"partNumber": 1, "etag": ETAG}, {"partNumber": 1, "etag": ETAG}],         # duplicate
    [{"partNumber": 1, "etag": ETAG}, {"partNumber": 3, "etag": ETAG}],         # out of range
    [{"partNumber": 1, "etag": ETAG}, {"partNumber": 2, "etag": "nope"}],       # bad ETag
    [{"partNumber": True, "etag": ETAG}, {"partNumber": 2, "etag": ETAG}],      # bool
    [{"partNumber": 1, "etag": ETAG}, "x"], "parts", None,
])
def test_parts_must_match_the_upload(parts):
    with pytest.raises(UploadError) as exc:
        normalize_parts(parts, 2)
    assert exc.value.code == "invalid_parts"


def _init_response(user="cmr-alice", key_user="cmr-alice", n=3, host="b.s3.amazonaws.com",
                   name=NAME, key_tail=None):
    key = f"{APP}/{key_user}/{key_tail or str(uuid.uuid4()) + '_' + name}"
    return {"response": {"id": str(uuid.uuid4()), "user_id": user, "filename": name},
            "uploadId": "up-1", "Key": key,
            "partUrls": [f"https://{host}/k?partNumber={i}&uploadId=up-1" for i in range(1, n + 1)]}


def test_initiate_response_accepted_for_the_same_user():
    result = verify_initiate_response(_init_response(), cloudmr_user_id="cmr-alice",
                                      cloudapp_name=APP, filename=NAME, size=SIZE)
    assert len(result.part_urls) == 3 and result.key.startswith(f"{APP}/cmr-alice/")


@pytest.mark.parametrize("kwargs,code", [
    ({"user": "cmr-mallory"}, "ownership_mismatch"),
    ({"key_user": "cmr-mallory"}, "ownership_mismatch"),
    ({"key_tail": "x/../y_" + NAME}, "ownership_mismatch"),
    ({"key_tail": str(uuid.uuid4()) + "_other.dat"}, "ownership_mismatch"),
    ({"n": 2}, "cloudmr_bad_response"),
    ({"host": "evil.example.com"}, "cloudmr_bad_response"),
])
def test_initiate_response_for_another_owner_or_malformed_is_refused(kwargs, code):
    with pytest.raises(UploadError) as exc:
        verify_initiate_response(_init_response(**kwargs), cloudmr_user_id="cmr-alice",
                                 cloudapp_name=APP, filename=NAME, size=SIZE)
    assert exc.value.code == code


def test_initiate_response_rejects_http_part_urls():
    response = _init_response()
    response["partUrls"][0] = response["partUrls"][0].replace("https://", "http://")
    with pytest.raises(UploadError):
        verify_initiate_response(response, cloudmr_user_id="cmr-alice", cloudapp_name=APP,
                                 filename=NAME, size=SIZE)


def test_listing_must_show_the_record_as_the_users_own():
    loc = json.dumps({"Key": "k1", "Bucket": "b"})
    mine = {"id": "d1", "user_id": "u1", "location": loc}
    assert verify_listed([mine], data_id="d1", cloudmr_user_id="u1", key="k1")
    assert verify_listed([dict(mine, location={"Key": "k1"})], data_id="d1", cloudmr_user_id="u1", key="k1")
    assert not verify_listed([], data_id="d1", cloudmr_user_id="u1", key="k1")
    assert not verify_listed([dict(mine, user_id="u2")], data_id="d1", cloudmr_user_id="u1", key="k1")
    assert not verify_listed([mine], data_id="d1", cloudmr_user_id="u1", key="k2")
    assert not verify_listed("nope", data_id="d1", cloudmr_user_id="u1", key="k1")


# ================================================================== store

def _store_record(store, owner=USER_A, identity=("sub-a", "cmr-a"), name=NAME):
    result = InitiateResult("up", f"{APP}/cmr-a/x_{name}", str(uuid.uuid4()), ("u1",))
    return store.create(owner, identity, cloudapp_name=APP, filename=name, size=10, md5=MD5,
                        result=result)


def _finalize(store, record):
    store.set_state(record, COMPLETED, expected=(INITIATED,))
    store.set_state(record, FINALIZED, expected=(COMPLETED,))


def test_store_hides_other_users_records_and_detects_account_changes():
    store = UploadStore()
    record = _store_record(store)
    assert store.get(record.handle, USER_A, ("sub-a", "cmr-a")) is record
    with pytest.raises(UploadError) as exc:
        store.get(record.handle, USER_B, ("sub-a", "cmr-a"))
    assert exc.value.code == "upload_not_found"
    with pytest.raises(UploadError) as exc:
        store.get(record.handle, USER_A, ("sub-b", "cmr-b"))
    assert exc.value.code == "cloudmr_account_changed"
    with pytest.raises(UploadError):
        store.get("not-a-handle", USER_A, ("sub-a", "cmr-a"))


def test_store_limits_and_expiry():
    clock = FakeClock()
    store = UploadStore(clock=clock, max_per_user=2)
    _store_record(store), _store_record(store)
    with pytest.raises(UploadError) as exc:
        _store_record(store)
    assert exc.value.status == 429
    _store_record(store, owner=USER_B)                  # other users unaffected
    clock.advance(25 * 3600)
    _store_record(store)                                # expired records purged
    assert len(store) == 1


def test_attach_binds_only_finalized_own_uploads_to_one_message():
    store = UploadStore()
    ident = ("sub-a", "cmr-a")
    done, pending = _store_record(store), _store_record(store, name="noise.dat")
    _finalize(store, done)
    with pytest.raises(UploadError) as exc:
        store.attach(USER_A, ident, "msg-1", [done.handle, pending.handle])
    assert exc.value.code == "upload_not_finished"
    assert store.attach(USER_A, ident, "msg-1", [done.handle, done.handle]) == [done]
    assert store.attachments_for(USER_A, ident, "msg-1") == [done]
    assert store.attachments_for(USER_A, ident, "msg-2") == []
    assert store.attachments_for(USER_B, ident, "msg-1") == []
    assert store.attachments_for(USER_A, ("sub-b", "cmr-b"), "msg-1") == []   # account switched
    assert store.attachments_for(USER_A, ident, None) == []
    with pytest.raises(UploadError):
        store.attach(USER_B, ident, "msg-1", [done.handle])                   # not B's upload
    with pytest.raises(UploadError):
        store.attach(USER_A, ident, "bad id!", [done.handle])
    with pytest.raises(UploadError):
        store.attach(USER_A, ident, "msg-1", [])
    with pytest.raises(UploadError):
        store.attach(USER_A, ident, "msg-1", [done.handle] * 11)


def test_attachment_note_names_files_and_ids():
    store = UploadStore()
    record = _store_record(store)
    note = describe_attachments([record])
    assert NAME in note and record.data_id in note and APP in note


# =============================================================== upload API

def test_uploads_are_off_by_default(api, sm, webui, monkeypatch):
    assert app_state.UPLOADS_ENABLED is False and app_state.upload_client is None
    link_cmr(sm)
    h = auth(webui)
    assert api.get(f"{PREFIX}/status", headers=h).json()["enabled"] is False
    r = start(api, h)
    assert r.status_code == 503 and r.json()["error"]["code"] == "uploads_disabled"


def test_upload_client_needs_the_switch_and_working_sign_in(live):
    from account_linking import CloudMRAuthConfig
    from session_manager import SessionManager
    from account_linking import AccountLinkService
    on = CloudMRAuthConfig(live_enabled=True, api_base_url=BRAIN_URL, uploads_requested=True)
    off = CloudMRAuthConfig(live_enabled=True, api_base_url=BRAIN_URL)
    assert app_state.build_upload_client(off, live) is None
    assert app_state.build_upload_client(on, AccountLinkService(SessionManager(), None, None)) is None
    client = app_state.build_upload_client(on, live)
    assert client is not None and client.agent_calls_enabled is False


@pytest.mark.parametrize("hdrs", [
    {},                                                        # nothing
    {"Cookie": "token=eyJhbGciOiJIUzI1NiJ9.x.c2ln"},           # cookie only: no CSRF path
    {"Authorization": "Bearer not-a-session"},
    {"Authorization": "Basic abc"},
])
def test_upload_api_requires_an_open_webui_bearer_session(api, cloudmr, sm, hdrs):
    link_cmr(sm)
    r = start(api, hdrs)
    assert r.status_code == 401 and r.json()["error"]["code"] == "not_signed_in"
    assert cloudmr.calls == []


def test_open_webui_unreachable_fails_closed(api, cloudmr, sm, webui):
    h = auth(webui)
    webui.mode = "network"
    r = start(api, h)
    assert r.status_code == 503 and cloudmr.calls == []


def test_guard_host_origin_path_and_size(api, cloudmr, sm, webui):
    h = auth(webui)
    assert api.post(PREFIX, json={}, headers={**h, "Host": "evil.example"}).status_code == 400
    r = api.post(PREFIX, json={}, headers={**h, "Origin": "http://evil.example"})
    assert r.status_code == 403
    assert api.get("/v1/models", headers=h).status_code == 404
    big = api.post(PREFIX, content=b"x" * (300 * 1024), headers={**h, "Content-Type": "application/json"})
    assert big.status_code == 413
    ok = api.get(f"{PREFIX}/status", headers={**h, "Origin": PUBLIC})
    assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"


def test_not_linked_asks_to_connect_cloudmr(api, cloudmr, sm, webui):
    h = auth(webui)
    status = api.get(f"{PREFIX}/status", headers=h).json()
    assert status["enabled"] and not status["linked"]
    assert status["linkUrl"].startswith("http://localhost:8002/link/start?code=")
    r = start(api, h)
    assert r.status_code == 403
    err = r.json()["error"]
    assert err["code"] == "cloudmr_auth_required" and "/link/start?code=" in err["linkUrl"]
    assert cloudmr.calls == []


def test_happy_path_initiate_parts_finalize_and_verify(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    r = start(api, h)
    assert r.status_code == 201
    init = r.json()
    assert set(init) == {"uploadId", "name", "size", "partSize", "partUrls"}
    assert len(init["partUrls"]) == 3 and init["partSize"] == PART_SIZE
    # CloudMR got exactly the Brain e2e upload request, with the user's own token.
    method, path, sent = cloudmr.calls[0]
    assert sent == {"filename": NAME, "filetype": "application/octet-stream", "filesize": SIZE,
                    "filemd5": MD5, "cloudapp_name": APP}
    # Browser-supplied Key / uploadId are ignored: the stored ones are used.
    r = api.post(f"{PREFIX}/{init['uploadId']}/complete", headers=h, json={
        "parts": parts_for(3, quoted=False), "Key": "MR Optimum/cmr-mallory/x_evil.dat",
        "uploadId": "attacker-upload"})
    assert r.status_code == 200, r.text
    upload = r.json()["upload"]
    assert upload["state"] == "finalized" and upload["name"] == NAME and upload["size"] == SIZE
    assert upload["fileId"] in cloudmr.records
    assert cloudmr.records[upload["fileId"]]["user_id"] == "cmr-alice"
    final = next(p for _, path, p in cloudmr.calls if path.endswith("/upload_finalize"))
    assert final["parts"] == [{"partNumber": i, "etag": ETAG.lower()} for i in (1, 2, 3)]
    assert "Key" not in upload and "s3" not in json.dumps(upload).lower()
    # Idempotent: completing again neither re-finalizes nor re-lists.
    calls = len(cloudmr.calls)
    again = api.post(f"{PREFIX}/{init['uploadId']}/complete", headers=h, json={"parts": []})
    assert again.json()["upload"] == upload and len(cloudmr.calls) == calls


def test_other_open_webui_user_cannot_use_the_upload(api, cloudmr, sm, webui):
    link_cmr(sm), link_cmr(sm, user=USER_B, cmr="cmr-bob", sub="sub-bob")
    init = start(api, auth(webui)).json()
    hb = auth(webui, USER_B)
    for r in (api.post(f"{PREFIX}/{init['uploadId']}/complete", json={"parts": parts_for(3)}, headers=hb),
              api.delete(f"{PREFIX}/{init['uploadId']}", headers=hb),
              api.post(f"{PREFIX}/attachments", json={"messageId": "m1", "uploadIds": [init["uploadId"]]},
                       headers=hb)):
        assert r.status_code == 404 and r.json()["error"]["code"] == "upload_not_found"
    assert cloudmr.count("/upload_finalize") == 0


def test_relinking_another_cloudmr_account_invalidates_uploads(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    init, upload = upload_ok(api, h)
    link_cmr(sm, cmr="cmr-other", sub="sub-other")
    r = api.post(f"{PREFIX}/attachments", json={"messageId": "m1", "uploadIds": [init["uploadId"]]},
                 headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "cloudmr_account_changed"


@pytest.mark.parametrize("mode", ["other_user", "other_prefix"])
def test_cloudmr_registering_for_another_owner_is_refused(api, cloudmr, sm, webui, mode):
    link_cmr(sm)
    cloudmr.initiate_mode = mode
    r = start(api, auth(webui))
    assert r.status_code == 502 and r.json()["error"]["code"] == "ownership_mismatch"
    assert len(app_state.upload_store) == 0


def test_untrusted_part_urls_are_refused(api, cloudmr, sm, webui):
    link_cmr(sm)
    cloudmr.initiate_mode = "bad_urls"
    r = start(api, auth(webui))
    assert r.status_code == 502 and "partUrls" not in r.text


def test_listing_under_another_owner_fails_the_upload(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    init = start(api, h).json()
    cloudmr.list_mode = "other_owner"
    r = api.post(f"{PREFIX}/{init['uploadId']}/complete", json={"parts": parts_for(3)}, headers=h)
    assert r.status_code == 502 and r.json()["error"]["code"] == "ownership_mismatch"
    r = api.post(f"{PREFIX}/attachments", json={"messageId": "m1", "uploadIds": [init["uploadId"]]},
                 headers=h)
    assert r.status_code == 409


def test_invalid_parts_never_reach_cloudmr(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    init = start(api, h).json()
    r = api.post(f"{PREFIX}/{init['uploadId']}/complete", json={"parts": parts_for(2)}, headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_parts"
    assert cloudmr.count("/upload_finalize") == 0


@pytest.mark.parametrize("payload,code", [
    ({"name": "notes.txt", "size": 10, "md5": MD5}, "unsupported_file_type"),
    ({"name": "../x.dat", "size": 10, "md5": MD5}, "invalid_filename"),
    ({"name": NAME, "size": 0, "md5": MD5}, "invalid_size"),
    ({"name": NAME, "size": 3 * 1024 ** 3, "md5": MD5}, "file_too_large"),
    ({"name": NAME, "size": 10, "md5": "x"}, "invalid_md5"),
])
def test_bad_requests_are_refused_before_cloudmr(api, cloudmr, sm, webui, payload, code):
    link_cmr(sm)
    r = api.post(PREFIX, json=payload, headers=auth(webui))
    assert r.json()["error"]["code"] == code and cloudmr.calls == []


def test_cloudmr_rejecting_the_token_unlinks_and_asks_to_reconnect(api, cloudmr, sm, webui):
    link_cmr(sm)
    cloudmr.initiate_mode = "http_401"
    r = start(api, auth(webui))
    assert r.status_code == 403 and r.json()["error"]["code"] == "cloudmr_auth_required"
    assert not sm.is_authenticated(USER_A)


@pytest.mark.parametrize("mode,code", [("http_500", "cloudmr_unavailable"), ("network", "cloudmr_unavailable"),
                                       ("http_400", "cloudmr_rejected")])
def test_initiate_failures_are_safe_messages(api, cloudmr, sm, webui, mode, code):
    link_cmr(sm)
    cloudmr.initiate_mode = mode
    r = start(api, auth(webui))
    assert r.status_code == 502 and r.json()["error"]["code"] == code
    assert "secret backend detail" not in r.text


def test_finalize_failure_marks_the_upload_failed(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    init = start(api, h).json()
    cloudmr.finalize_mode = "http_500"
    url = f"{PREFIX}/{init['uploadId']}/complete"
    assert api.post(url, json={"parts": parts_for(3)}, headers=h).status_code == 502
    cloudmr.finalize_mode = "ok"
    r = api.post(url, json={"parts": parts_for(3)}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "invalid_state"


def test_unconfirmed_finalize_is_not_trusted(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    init = start(api, h).json()
    cloudmr.finalize_mode = "no_location"
    r = api.post(f"{PREFIX}/{init['uploadId']}/complete", json={"parts": parts_for(3)}, headers=h)
    assert r.status_code == 502 and r.json()["error"]["code"] == "cloudmr_bad_response"


def test_verification_outage_can_be_retried_without_refinalizing(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    init = start(api, h).json()
    url = f"{PREFIX}/{init['uploadId']}/complete"
    cloudmr.list_mode = "network"
    assert api.post(url, json={"parts": parts_for(3)}, headers=h).status_code == 502
    cloudmr.list_mode = "ok"
    r = api.post(url, json={"parts": parts_for(3)}, headers=h)
    assert r.status_code == 200 and r.json()["upload"]["state"] == "finalized"
    assert cloudmr.count("/upload_finalize") == 1


def test_cancel_changes_nothing_in_cloudmr(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    init = start(api, h).json()
    calls = len(cloudmr.calls)
    r = api.delete(f"{PREFIX}/{init['uploadId']}", headers=h)
    assert r.status_code == 200 and r.json()["upload"]["state"] == "cancelled"
    assert len(cloudmr.calls) == calls                       # no CloudMR call, nothing deleted
    r = api.post(f"{PREFIX}/{init['uploadId']}/complete", json={"parts": parts_for(3)}, headers=h)
    assert r.status_code == 409


def test_attach_requires_finished_uploads(api, cloudmr, sm, webui):
    link_cmr(sm)
    h = auth(webui)
    pending = start(api, h).json()
    r = api.post(f"{PREFIX}/attachments", json={"messageId": "m1", "uploadIds": [pending["uploadId"]]},
                 headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "upload_not_finished"
    init, upload = upload_ok(api, h)
    r = api.post(f"{PREFIX}/attachments", json={"messageId": "m1", "uploadIds": [init["uploadId"]]},
                 headers=h)
    assert r.status_code == 200 and r.json()["attached"][0]["fileId"] == upload["fileId"]


def test_logs_never_contain_tokens_urls_or_keys(api, cloudmr, sm, webui, caplog):
    caplog.set_level(logging.INFO)
    link_cmr(sm)
    h = auth(webui)
    init, upload = upload_ok(api, h)
    # The adapter's own log lines (httpx request logging is the test client's,
    # and server.py sets httpx to WARNING in production).
    text = "\n".join(r.getMessage() for r in caplog.records if r.name != "httpx")
    key =json.loads(cloudmr.records[upload["fileId"]]["location"])["Key"]
    for secret in (token_for("cmr-alice"), h["Authorization"].split()[1], init["partUrls"][0],
                   "X-Amz-Signature", key, init["uploadId"], "s3-upload-"):
        assert secret not in text
    assert "cloudmr upload finalized" in text


# ======================================================= chat integration

class FakeBrainChat:
    def __init__(self):
        self.requests = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        self.requests.append(json.loads(request.content))
        return httpx.Response(200, json={"message": "Got it.", "status": "complete", "traceId": "t1",
                                         "citations": [], "actions": [], "data": {}, "toolCalls": []})


@pytest.fixture
def brain(monkeypatch):
    fake = FakeBrainChat()
    monkeypatch.setattr(app_state, "agent_client",
                        BrainClient(BRAIN_URL, transport=fake.transport, agent_calls_enabled=True))
    return fake


def _attach(api, webui, message_id, user=USER_A):
    h = auth(webui, user)
    init, upload = upload_ok(api, h)
    r = api.post(f"{PREFIX}/attachments", json={"messageId": message_id, "uploadIds": [init["uploadId"]]},
                 headers=h)
    assert r.status_code == 200
    return upload


def test_attached_files_reach_brain_as_selected_file_ids(api, cloudmr, sm, webui, brain):
    link_cmr(sm)
    upload = _attach(api, webui, "user-msg-1")
    chat = TestClient(main.app)
    r = chat.post("/v1/chat/completions", json=body("Use this as my signal file."),
                  headers={**headers(), "X-CloudMR-User-Message-Id": "user-msg-1"})
    assert reply_text(r) == "Got it."
    sent = brain.requests[-1]
    assert sent["context"]["selectedFileIds"] == [upload["fileId"]]
    assert sent["message"].startswith("Use this as my signal file.\n\n[CloudMR files attached")
    assert NAME in sent["message"] and upload["fileId"] in sent["message"]


def test_attachment_only_message_is_sent_as_the_note(api, cloudmr, sm, webui, brain):
    link_cmr(sm)
    upload = _attach(api, webui, "user-msg-2")
    TestClient(main.app).post("/v1/chat/completions", json=body(""),
                              headers={**headers(), "X-CloudMR-User-Message-Id": "user-msg-2"})
    assert brain.requests[-1]["message"].startswith("[CloudMR files attached")


@pytest.mark.parametrize("extra", [{}, {"X-CloudMR-User-Message-Id": "other-msg"},
                                   {"X-CloudMR-User-Message-Id": "bad id!"}])
def test_no_or_unknown_message_id_sends_no_files(api, cloudmr, sm, webui, brain, extra):
    link_cmr(sm)
    _attach(api, webui, "user-msg-3")
    TestClient(main.app).post("/v1/chat/completions", json=body("hi"), headers={**headers(), **extra})
    assert "selectedFileIds" not in brain.requests[-1]["context"]
    assert brain.requests[-1]["message"] == "hi"


def test_another_users_message_id_sends_no_files(api, cloudmr, sm, webui, brain):
    link_cmr(sm), link_cmr(sm, user=USER_B, cmr="cmr-bob", sub="sub-bob")
    _attach(api, webui, "shared-msg-id", user=USER_A)
    TestClient(main.app).post("/v1/chat/completions", json=body("hi"),
                              headers={**headers(user=USER_B), "X-CloudMR-User-Message-Id": "shared-msg-id"})
    assert "selectedFileIds" not in brain.requests[-1]["context"]


def test_files_are_dropped_after_switching_cloudmr_account(api, cloudmr, sm, webui, brain):
    link_cmr(sm)
    _attach(api, webui, "user-msg-4")
    link_cmr(sm, cmr="cmr-other", sub="sub-other")
    TestClient(main.app).post("/v1/chat/completions", json=body("hi"),
                              headers={**headers(), "X-CloudMR-User-Message-Id": "user-msg-4"})
    assert "selectedFileIds" not in brain.requests[-1]["context"]


def test_mock_mode_lists_attached_files(api, cloudmr, sm, webui):
    link_cmr(sm)
    _attach(api, webui, "user-msg-5")
    r = TestClient(main.app).post("/v1/chat/completions", json=body("hi"),
                                  headers={**headers(), "X-CloudMR-User-Message-Id": "user-msg-5"})
    assert f"Attached CloudMR files: {NAME}" in reply_text(r)
