from mailtray.core import Message, SeenState, reconcile


def msg(identifier, unread=True):
    return Message(identifier, "sender", "subject", "https://example.com", unread)


def test_initial_poll_is_silent_and_next_poll_only_reports_new_ids():
    state = SeenState()
    assert reconcile(state, [msg("old"), msg("older")]) == []
    assert reconcile(state, [msg("new"), msg("old")]) == [msg("new")]
    assert reconcile(state, [msg("new"), msg("old")]) == []


def test_read_new_message_still_notifies_and_state_survives_restart():
    state = SeenState()
    reconcile(state, [msg("old")])
    assert reconcile(state, [msg("read", False), msg("old")]) == [msg("read", False)]
    restored = SeenState.from_dict(state.to_dict())
    assert reconcile(restored, [msg("read", False), msg("old")]) == []


def test_window_rollover_does_not_renotify_known_message():
    state = SeenState()
    reconcile(state, [msg(str(i)) for i in range(50)])
    reconcile(state, [msg("incoming")])
    assert reconcile(state, [msg("0")]) == []


def test_find_code():
    from mailtray.core import find_code
    def m(subject, snippet=""):
        return Message("1", "s", subject, "u", snippet=snippet)
    assert find_code(m("Your verification code is 482913")) == "482913"
    assert find_code(m("Sign in to GitHub", "Your code: 123-456. It expires")) == "123456"
    assert find_code(m("G-551234 is your Google verification code")) == "551234"
    assert find_code(m("رمز التحقق 7788")) == "7788"
    assert find_code(m("Invoice 2025 for order 99812")) is None
    assert find_code(m("Meeting notes")) is None
    assert find_code(m("Security alert", "call 555-123-4567")) is None
