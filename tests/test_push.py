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

    with patch.object(push, 'ensure_resources'), \
         patch.object(push, 'watch', side_effect=fake_watch) as watch, \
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


def test_ensure_resources_creates_topic_grants_gmail_and_subscribes():
    puts, policies = [], []

    def fake_put(url, headers, json, timeout):
        puts.append((url.split('/v1/')[1], json))
        return reply(status=409 if 'topics' in url else 200)  # Topic already exists: fine.

    def fake_get(url, headers, timeout, params=None):
        if url.endswith(':getIamPolicy'):
            assert params == {'options.requestedPolicyVersion': 3}
            return reply({'etag': 'e1', 'bindings': [{'role': 'roles/pubsub.publisher', 'members': ['user:x']}]})
        return reply({'topic': 'projects/p/topics/t'})

    def fake_post(url, headers, json, timeout):
        policies.append(json['policy'])
        return reply()

    with patch.object(push, 'token_for', return_value='t'), \
         patch.object(push.requests, 'put', side_effect=fake_put), \
         patch.object(push.requests, 'get', side_effect=fake_get), \
         patch.object(push.requests, 'post', side_effect=fake_post):
        push.ensure_resources(ACCOUNT, 'projects/p/topics/t', SUB)
    assert puts[0] == ('projects/p/topics/t', {})
    assert puts[1] == (SUB, {'topic': 'projects/p/topics/t', 'messageRetentionDuration': '600s'})
    assert policies[0]['etag'] == 'e1'
    assert policies[0]['bindings'][0]['members'] == ['user:x', push.GMAIL_PUBLISHER]


def test_ensure_resources_leaves_policy_alone_when_already_granted():
    granted = {'bindings': [{'role': 'roles/pubsub.publisher', 'members': [push.GMAIL_PUBLISHER]}]}
    with patch.object(push, 'token_for', return_value='t'), \
         patch.object(push.requests, 'put', return_value=reply()), \
         patch.object(push.requests, 'get', side_effect=lambda url, **kw: reply(
             granted if url.endswith(':getIamPolicy') else {'topic': 'projects/p/topics/t'})), \
         patch.object(push.requests, 'post') as post:
        push.ensure_resources(ACCOUNT, 'projects/p/topics/t', SUB)
    assert post.call_count == 0  # Already granted: no setIamPolicy.


def test_ensure_resources_skips_conditional_binding_and_rejects_foreign_subscription():
    conditional = {'version': 3, 'bindings': [{'role': 'roles/pubsub.publisher', 'members': ['user:x'],
                                                'condition': {'expression': 'false'}}]}
    policies = []

    def fake_get(url, headers, timeout, params=None):
        if url.endswith(':getIamPolicy'):
            return reply(conditional)
        return reply({'topic': 'projects/p/topics/other'})

    def fake_post(url, headers, json, timeout):
        policies.append(json['policy'])
        return reply()

    with patch.object(push, 'token_for', return_value='t'), \
         patch.object(push.requests, 'put', return_value=reply(status=409)), \
         patch.object(push.requests, 'get', side_effect=fake_get), \
         patch.object(push.requests, 'post', side_effect=fake_post):
        try:
            push.ensure_resources(ACCOUNT, 'projects/p/topics/t', SUB)
        except RuntimeError:
            pass
        else:
            assert False, 'Expected a subscription on another topic to be rejected'
    bindings = policies[0]['bindings']
    assert bindings[0]['members'] == ['user:x']  # Conditional binding untouched.
    assert bindings[1] == {'role': 'roles/pubsub.publisher', 'members': [push.GMAIL_PUBLISHER]}


def test_reports_working_after_watch_and_failure_reason_after_bad_pull():
    stop = threading.Event()
    reports = []
    denied = requests.HTTPError(response=MagicMock(status_code=403))
    results = iter([denied])

    def fake_pull(account, subscription):
        value = next(results, None)
        if value is None:
            stop.set()
            return 0
        raise value

    with patch.object(push, 'ensure_resources'), patch.object(push, 'watch'), \
         patch.object(push, 'pull', side_effect=fake_pull), patch.object(stop, 'wait'):
        push.run(lambda: [ACCOUNT], 'projects/p/topics/t', SUB, lambda: None, stop, reports.append)
    assert reports[0] == ''  # Watch accepted: working before any mail arrives.
    assert 'refused' in reports[1]  # Then the 403 pull is reported.
