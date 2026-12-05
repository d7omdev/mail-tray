import threading
from unittest.mock import MagicMock, patch

import requests

from mailtray import push

ACCOUNT = {'id': 'gmail:google:me@gmail.com', 'provider': 'gmail', 'email': 'me@gmail.com'}
SUB = 'projects/p/subscriptions/s'


def reply(data=None, status=200):
    response = MagicMock(status_code=status)
    response.json.return_value = data or {}
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
    return response


def test_watch_subscribes_inbox_to_topic():
    with patch.object(push, 'token_for', return_value='t'), \
         patch.object(push.requests, 'post', return_value=reply()) as post:
        push.watch(ACCOUNT, 'projects/p/topics/t')
    assert post.call_args.args[0].endswith('/users/me/watch')
    assert post.call_args.kwargs['json'] == {'topicName': 'projects/p/topics/t', 'labelIds': ['INBOX'],
                                             'labelFilterBehavior': 'INCLUDE'}


def test_pull_acknowledges_what_it_received():
    responses = [reply({'receivedMessages': [{'ackId': 'a'}, {'ackId': 'b'}]}), reply()]
    with patch.object(push, 'token_for', return_value='t'), \
         patch.object(push.requests, 'post', side_effect=responses) as post:
        assert push.pull(ACCOUNT, SUB) == 2
    assert post.call_args_list[0].args[0].endswith(f'{SUB}:pull')
    assert post.call_args_list[1].kwargs['json'] == {'ackIds': ['a', 'b']}


def test_empty_pull_sends_no_acknowledge():
    with patch.object(push, 'token_for', return_value='t'), \
         patch.object(push.requests, 'post', return_value=reply({})) as post:
        assert push.pull(ACCOUNT, SUB) == 0
    assert post.call_count == 1


OTHER = {'id': 'gmail:google:two@gmail.com', 'provider': 'gmail', 'email': 'two@gmail.com'}


def run_loop(pull_results, accounts=(ACCOUNT,), watch_error=None):
    """Run push.run until pull_results is exhausted; return (wakes, stop waits, watch, pullers)."""
    stop = threading.Event()
    wakes, waits, pullers = [], [], []
    results = iter(pull_results)

    def fake_pull(account, subscription):
        pullers.append(account['email'])
        value = next(results, None)
        if value is None:
            stop.set()
            return 0
        if isinstance(value, Exception):
            raise value
        return value

    def fake_watch(account, topic):
        if watch_error and account is watch_error:
            raise requests.HTTPError(response=MagicMock(status_code=403))

    with patch.object(push, 'watch', side_effect=fake_watch) as watch, \
         patch.object(push, 'pull', side_effect=fake_pull), \
         patch.object(stop, 'wait', side_effect=waits.append):
        push.run(lambda: [*accounts, {'id': 'z', 'provider': 'zoho'}], 'projects/p/topics/t', SUB,
                 lambda: wakes.append(1), stop)
    return len(wakes), waits, watch, pullers


def test_run_wakes_only_when_events_arrive_and_watches_once():
    wakes, _, watch, _ = run_loop([1, 0, 3])
    assert wakes == 2
    assert watch.call_count == 1  # Zoho account ignored; watch not renewed within a day.


def test_run_backs_off_on_errors_and_keeps_going():
    denied = requests.HTTPError(response=MagicMock(status_code=403))
    wakes, waits, _, _ = run_loop([denied, denied, 1])
    assert waits[:2] == [10, 20]
    assert wakes == 1


def test_broken_account_watch_does_not_stop_push():
    wakes, _, watch, _ = run_loop([1, 1], accounts=(ACCOUNT, OTHER), watch_error=OTHER)
    assert wakes == 2
    assert watch.call_count == 2  # Failed watch is not retried every loop pass.


def test_pull_falls_back_to_next_account():
    denied = requests.HTTPError(response=MagicMock(status_code=403))
    wakes, waits, _, pullers = run_loop([denied, 1], accounts=(ACCOUNT, OTHER))
    assert pullers[:2] == ['me@gmail.com', 'two@gmail.com']
    assert wakes == 1 and 10 not in waits


def test_pubsub_scope_only_requested_when_push_is_configured():
    from mailtray import auth, settings
    seen = []
    with patch.object(auth.webbrowser, 'open', side_effect=lambda url: seen.append(url)), \
         patch.object(auth, 'HTTPServer') as server:
        server.return_value.server_port = 1
        server.return_value.handle_request.side_effect = TimeoutError  # Stop right after opening.
        for topic in ('', 'projects/p/topics/t'):
            with patch.object(auth, 'load_settings', return_value=settings.Settings(push_topic=topic)):
                try:
                    auth.authorize('gmail', 'client')
                except TimeoutError:
                    pass
    assert 'pubsub' not in seen[0] and 'pubsub' in seen[1]
