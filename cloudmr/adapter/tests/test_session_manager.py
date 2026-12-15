"""SessionManager unit tests (fake clock, mock tokens only)."""

import threading
import time

import pytest

from conftest import FakeClock, USER_A, USER_B, link
from session_manager import SessionManager, TOKEN_EXPIRY_MARGIN_SECONDS

CHAT_1 = "aaaaaaaa-0000-4000-8000-000000000001"
CHAT_2 = "aaaaaaaa-0000-4000-8000-000000000002"


@pytest.fixture
def mgr(clock):
    return SessionManager(clock=clock)


def test_requires_authentication(mgr):
    with pytest.raises(PermissionError):
        mgr.get_or_create_session(USER_A, CHAT_1)
    assert mgr.session_count() == 0


def test_same_user_same_chat_reuse(mgr, clock):
    link(mgr, clock=clock)
    assert mgr.get_or_create_session(USER_A, CHAT_1) == mgr.get_or_create_session(USER_A, CHAT_1)


def test_same_user_different_chat_isolation(mgr, clock):
    link(mgr, clock=clock)
    assert mgr.get_or_create_session(USER_A, CHAT_1) != mgr.get_or_create_session(USER_A, CHAT_2)


def test_different_user_isolation_same_chat_and_same_account(mgr, clock):
    link(mgr, user=USER_A, account="shared", clock=clock)
    link(mgr, user=USER_B, account="shared", clock=clock)
    assert mgr.get_or_create_session(USER_A, CHAT_1) != mgr.get_or_create_session(USER_B, CHAT_1)
    mgr.logout(USER_A)
    assert mgr.session_count(USER_B) == 1


@pytest.mark.parametrize("user,chat", [("", CHAT_1), (USER_A, ""), (None, CHAT_1), (USER_A, None), (USER_A, "  ")])
def test_missing_ids_rejected(mgr, clock, user, chat):
    link(mgr, clock=clock)
    with pytest.raises(ValueError):
        mgr.get_or_create_session(user, chat)
    assert mgr.session_count() == 0


def test_token_expiration_with_safety_margin(mgr, clock):
    link(mgr, ttl=3600, clock=clock)
    clock.advance(3600 - TOKEN_EXPIRY_MARGIN_SECONDS - 1)
    assert mgr.is_authenticated(USER_A)
    clock.advance(1)  # now inside the margin
    assert not mgr.is_authenticated(USER_A)
    with pytest.raises(PermissionError):
        mgr.get_or_create_session(USER_A, CHAT_1)


@pytest.mark.parametrize("make_expiry", [
    lambda now: now - 1,          # already expired
    lambda now: now,              # expires now
    lambda now: float("nan"),
    lambda now: float("inf"),
    lambda now: "9999999999",
    lambda now: None,
    lambda now: True,
])
def test_set_token_rejects_bad_expiry(mgr, clock, make_expiry):
    with pytest.raises(ValueError):
        mgr.set_token(USER_A, "tok", make_expiry(clock()), "acct", cloudmr_user_id="cmr-test")


def test_set_token_rejects_token_inside_margin(mgr, clock):
    with pytest.raises(ValueError):
        mgr.set_token(USER_A, "tok", clock() + TOKEN_EXPIRY_MARGIN_SECONDS, "acct", cloudmr_user_id="cmr-test")


@pytest.mark.parametrize("args", [("", "tok", "acct"), (USER_A, "", "acct"), (USER_A, "tok", ""), (USER_A, "tok", None)])
def test_set_token_rejects_missing_fields(mgr, clock, args):
    user, tok, acct = args
    with pytest.raises(ValueError) as exc:
        mgr.set_token(user, tok, clock() + 3600, acct, cloudmr_user_id="cmr-test")
    assert "tok" not in str(exc.value).replace("token", "")


def test_logout_clears_token_and_sessions(mgr, clock):
    link(mgr, clock=clock)
    mgr.get_or_create_session(USER_A, CHAT_1)
    mgr.get_or_create_session(USER_A, CHAT_2)
    mgr.logout(USER_A)
    assert not mgr.is_authenticated(USER_A)
    assert mgr.session_count(USER_A) == 0
    link(mgr, clock=clock)  # re-login same account -> fresh session
    assert mgr.session_count(USER_A) == 0


def test_expired_token_cleanup(mgr, clock):
    link(mgr, user=USER_A, ttl=100, clock=clock)
    link(mgr, user=USER_B, ttl=10_000, clock=clock)
    clock.advance(200)
    tokens_removed, _ = mgr.cleanup_expired()
    assert tokens_removed == 1
    assert USER_A not in mgr._tokens and USER_B in mgr._tokens


def test_idle_session_cleanup(clock):
    mgr = SessionManager(clock=clock, session_idle_ttl=100)
    link(mgr, clock=clock, ttl=10_000)
    old = mgr.get_or_create_session(USER_A, CHAT_1)
    clock.advance(101)
    _, sessions_removed = mgr.cleanup_expired()
    assert sessions_removed == 1
    # Idle cleanup frees adapter memory; the chat keeps its CloudMR session ID
    # (stable per user, account and chat) so the agent's conversation memory survives.
    assert mgr.get_or_create_session(USER_A, CHAT_1) == old


def test_idle_session_replaced_on_access_without_cleanup(clock):
    mgr = SessionManager(clock=clock, session_idle_ttl=100)
    link(mgr, clock=clock, ttl=10_000)
    old = mgr.get_or_create_session(USER_A, CHAT_1)
    clock.advance(50)
    assert mgr.get_or_create_session(USER_A, CHAT_1) == old  # touch refreshes
    clock.advance(101)
    assert mgr.get_or_create_session(USER_A, CHAT_1) == old  # stable CloudMR session ID


def test_account_switch_never_reuses_previous_sessions(mgr, clock):
    link(mgr, account="acct-1", clock=clock)
    s1 = mgr.get_or_create_session(USER_A, CHAT_1)
    link(mgr, account="acct-2", clock=clock)
    assert mgr.session_count(USER_A) == 0
    s2 = mgr.get_or_create_session(USER_A, CHAT_1)
    assert s2 != s1
    # Switching back resumes account 1's own session for this chat (as an hourly
    # re-link of the same account must), never account 2's.
    link(mgr, account="acct-1", clock=clock)
    assert mgr.get_or_create_session(USER_A, CHAT_1) == s1 != s2


def test_account_switch_after_token_expiry_never_reuses(mgr, clock):
    link(mgr, account="acct-1", ttl=100, clock=clock)
    s1 = mgr.get_or_create_session(USER_A, CHAT_1)
    clock.advance(200)
    mgr.cleanup_expired()
    link(mgr, account="acct-2", clock=clock)
    assert mgr.get_or_create_session(USER_A, CHAT_1) != s1


def test_token_refresh_same_account_keeps_sessions(mgr, clock):
    link(mgr, account="acct-1", ttl=100, clock=clock)
    s1 = mgr.get_or_create_session(USER_A, CHAT_1)
    link(mgr, account="acct-1", ttl=3600, clock=clock)
    assert mgr.get_or_create_session(USER_A, CHAT_1) == s1


def test_per_user_limit_evicts_least_recently_used(clock):
    mgr = SessionManager(clock=clock, max_sessions_per_user=3)
    link(mgr, clock=clock)
    link(mgr, user=USER_B, clock=clock)
    other = mgr.get_or_create_session(USER_B, CHAT_1)
    chats = [f"aaaaaaaa-0000-4000-8000-00000000000{i}" for i in range(5)]
    ids = []
    for c in chats:
        ids.append(mgr.get_or_create_session(USER_A, c))
        clock.advance(1)
    assert mgr.session_count(USER_A) == 3
    assert mgr.get_or_create_session(USER_A, chats[-1]) == ids[-1]
    assert mgr.get_or_create_session(USER_B, CHAT_1) == other  # other user untouched


def test_global_limit(clock):
    mgr = SessionManager(clock=clock, max_total_sessions=4)
    link(mgr, user=USER_A, clock=clock)
    link(mgr, user=USER_B, clock=clock)
    for i in range(6):
        mgr.get_or_create_session(USER_A if i % 2 else USER_B, f"aaaaaaaa-0000-4000-8000-00000000000{i}")
        clock.advance(1)
    assert mgr.session_count() == 4


def test_concurrent_session_creation_yields_one_session():
    mgr = SessionManager()
    link(mgr)
    results, barrier = [], threading.Barrier(32)

    def worker():
        barrier.wait()
        results.append(mgr.get_or_create_session(USER_A, CHAT_1))

    threads = [threading.Thread(target=worker) for _ in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 32 and len(set(results)) == 1
    assert mgr.session_count() == 1


def test_concurrent_mixed_users_and_chats():
    mgr = SessionManager()
    users = [f"user-{i}" for i in range(8)]
    for u in users:
        link(mgr, user=u, account=f"acct-{u}")
    chats = [f"aaaaaaaa-0000-4000-8000-00000000000{i}" for i in range(4)]
    out, lock = {}, threading.Lock()

    def worker(u):
        for _ in range(20):
            for c in chats:
                sid = mgr.get_or_create_session(u, c)
                with lock:
                    out.setdefault((u, c), set()).add(sid)

    threads = [threading.Thread(target=worker, args=(u,)) for u in users for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(len(v) == 1 for v in out.values())
    all_ids = [next(iter(v)) for v in out.values()]
    assert len(all_ids) == len(set(all_ids)) == len(users) * len(chats)


def test_reprs_never_expose_tokens(mgr, clock):
    mgr.set_token(USER_A, "super-secret-mock-token", clock() + 3600, "acct-1", cloudmr_user_id="cmr-test")
    assert "super-secret-mock-token" not in repr(mgr)
    assert "super-secret-mock-token" not in repr(mgr._tokens)
    assert "super-secret-mock-token" not in str(mgr._tokens[USER_A])


# ------------------------------------------------ epochs and atomic snapshots

from session_manager import StaleCredentialsError  # noqa: E402


def test_refresh_token_redacted_and_kept_through_same_account_refresh(mgr, clock):
    mgr.set_token(USER_A, "id-1", clock() + 3600, "acct-1", refresh_token="refresh-secret-1", cloudmr_user_id="cmr-test")
    assert "refresh-secret-1" not in repr(mgr._tokens[USER_A])
    ctx = mgr.get_refresh_context(USER_A)
    assert ctx.refresh_token == "refresh-secret-1" and "refresh-secret-1" not in repr(ctx)


def test_expected_epoch_blocks_stale_link_after_logout(mgr, clock):
    epoch = mgr.current_epoch(USER_A)
    mgr.logout(USER_A)
    with pytest.raises(StaleCredentialsError):
        mgr.set_token(USER_A, "tok", clock() + 3600, "acct-1", expected_epoch=epoch, cloudmr_user_id="cmr-test")
    assert not mgr.is_authenticated(USER_A)


def test_expected_epoch_blocks_stale_link_after_switch(mgr, clock):
    epoch = mgr.current_epoch(USER_A)
    mgr.set_token(USER_A, "tok-b", clock() + 3600, "acct-b", cloudmr_user_id="cmr-test")
    with pytest.raises(StaleCredentialsError):
        mgr.set_token(USER_A, "tok-a", clock() + 3600, "acct-a", expected_epoch=epoch, cloudmr_user_id="cmr-test")
    assert mgr.get_account_id(USER_A) == "acct-b"


def test_session_context_is_atomic_snapshot(mgr, clock):
    mgr.set_token(USER_A, "tok-for-acct-1", clock() + 3600, "acct-1", cloudmr_user_id="cmr-test")
    ctx = mgr.get_session_context(USER_A, CHAT_1)
    assert ctx.token == "tok-for-acct-1" and ctx.account_id == "acct-1"
    assert "tok-for-acct-1" not in repr(ctx)


def test_logout_while_request_in_progress(mgr, clock):
    link(mgr, clock=clock)
    ctx = mgr.get_session_context(USER_A, CHAT_1)      # request starts
    mgr.logout(USER_A)                                  # user logs out meanwhile
    assert not mgr.is_current(USER_A, ctx.epoch)        # request must discard its result
    with pytest.raises(PermissionError):
        mgr.get_session_context(USER_A, CHAT_1)
    assert mgr.session_count(USER_A) == 0


def test_concurrent_token_retrieval_and_account_switching():
    """Every snapshot pairs a token with a session of the *same* account."""
    mgr = SessionManager()
    stop = threading.Event()
    bad = []

    def switcher():
        i = 0
        while not stop.is_set():
            acct = f"acct-{i % 3}"
            mgr.set_token(USER_A, f"token-of-{acct}", time.time() + 3600, acct, cloudmr_user_id="cmr-test")
            i += 1

    def reader():
        while not stop.is_set():
            try:
                ctx = mgr.get_session_context(USER_A, CHAT_1)
            except PermissionError:
                continue
            key_accounts = {k[1] for k, v in mgr._sessions.items() if v.session_id == ctx.session_id}
            if ctx.token != f"token-of-{ctx.account_id}" or (key_accounts and key_accounts != {ctx.account_id}):
                bad.append(ctx)

    threads = [threading.Thread(target=switcher)] + [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    stop.set()
    for t in threads:
        t.join()
    assert bad == []


def test_expired_token_kept_for_refresh_but_not_authenticated(mgr, clock):
    mgr.set_token(USER_A, "tok", clock() + 3600, "acct", refresh_token="r", cloudmr_user_id="cmr-test")
    clock.advance(3600)
    assert not mgr.is_authenticated(USER_A)
    assert mgr.get_refresh_context(USER_A) is not None
    assert mgr.cleanup_expired()[0] == 0          # refresh still possible
