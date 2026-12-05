from unittest.mock import patch

from mailtray import providers


def test_account_inbox_urls_are_provider_specific():
    assert providers.inbox_url({'provider': 'gmail', 'email': 'a+b@example.com'}) == (
        'https://mail.google.com/mail/u/?authuser=a%2Bb%40example.com#inbox'
    )
    assert providers.inbox_url({'provider': 'zoho', 'region': 'eu'}) == (
        'https://mail.zoho.eu/zm/#mail/folder/inbox'
    )


def test_gmail_reads_headers_unread_label_and_thread_url():
    def fake_get(url, token, provider, **params):
        if url.endswith('/messages'):
            assert params['labelIds'] == 'INBOX'
            return {'messages': [{'id': 'a'}]}
        if url.endswith('/labels/INBOX'):
            return {'messagesUnread': 12}
        return {'threadId': 'thread1', 'labelIds': ['INBOX', 'UNREAD'],
                'payload': {'headers': [{'name': 'From', 'value': 'Alice'},
                                        {'name': 'Subject', 'value': 'Hello'}]}}

    with patch.object(providers, 'get', side_effect=fake_get):
        messages, unread = providers.gmail_mail({'email': 'me@gmail.com'}, 'token')
    assert unread == 12
    assert messages[0].sender == 'Alice'
    assert messages[0].unread
    assert '#all/thread1' in messages[0].url


def test_zoho_uses_inbox_and_counts_unread_separately():
    def fake_get(url, token, provider, **params):
        if url.endswith('/folders'):
            return {'data': [{'folderType': 'Inbox', 'path': '/Inbox', 'folderId': '42'}]}
        assert params['folderId'] == '42'
        if params.get('status') == 'unread':
            return {'data': [{'messageId': '5'}]}
        return {'data': [{'messageId': '5', 'fromAddress': 'A &amp; B',
                          'subject': 'Hi &amp; bye', 'status': '0'}]}

    account = {'region': 'eu', 'account_id': '123'}
    with patch.object(providers, 'get', side_effect=fake_get):
        messages, unread = providers.zoho_mail(account, 'token')
    assert unread == 1
    assert messages[0].sender == 'A & B'
    assert messages[0].subject == 'Hi & bye'
    assert messages[0].unread


def test_failed_zoho_status_is_not_silently_accepted():
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {'status': {'code': 401}}
    with patch.object(providers.requests, 'get', return_value=Response()):
        try:
            providers.get('https://mail.zoho.eu/api/accounts', 'token', 'zoho')
        except RuntimeError:
            pass
        else:
            assert False, 'Expected API error'


def test_gmail_only_fetches_metadata_for_new_messages():
    listed = [{'id': 'a'}]
    detail_calls = []

    def fake_get(url, token, provider, **params):
        if url.endswith('/messages'):
            return {'messages': listed}
        if url.endswith('/labels/INBOX'):
            return {'messagesUnread': 1}
        detail_calls.append(url.rsplit('/', 1)[1])
        return {'threadId': 't', 'labelIds': [], 'payload': {'headers': []}}

    account = {'email': 'cache@gmail.com'}
    with patch.object(providers, 'get', side_effect=fake_get):
        providers.gmail_mail(account, 'token')
        listed.insert(0, {'id': 'b'})
        messages, _ = providers.gmail_mail(account, 'token')
    assert detail_calls == ['a', 'b']
    assert [m.id for m in messages] == ['b', 'a']


def test_zoho_looks_up_inbox_folder_once():
    calls = []

    def fake_get(url, token, provider, **params):
        calls.append(url.rsplit('/', 1)[1])
        if url.endswith('/folders'):
            return {'data': [{'folderType': 'Inbox', 'path': '/Inbox', 'folderId': '7'}]}
        return {'data': []}

    account = {'region': 'com', 'account_id': 'once'}
    with patch.object(providers, 'get', side_effect=fake_get):
        providers.zoho_mail(account, 'token')
        providers.zoho_mail(account, 'token')
    assert calls.count('folders') == 1


def test_zoho_refetches_unread_count_only_when_inbox_changes():
    rows = [{'messageId': '1', 'status': '1'}]
    unread_calls = []

    def fake_get(url, token, provider, **params):
        if url.endswith('/folders'):
            return {'data': [{'folderType': 'Inbox', 'path': '/Inbox', 'folderId': '7'}]}
        if params.get('status') == 'unread':
            unread_calls.append(1)
            return {'data': [r for r in rows if r['status'] == '0']}
        return {'data': list(rows)}

    account = {'region': 'com', 'account_id': 'unread-cache'}
    with patch.object(providers, 'get', side_effect=fake_get):
        assert providers.zoho_mail(account, 't')[1] == 0
        assert providers.zoho_mail(account, 't')[1] == 0  # Unchanged: cached count.
        rows.insert(0, {'messageId': '2', 'status': '0'})
        assert providers.zoho_mail(account, 't')[1] == 1  # New mail: refetched.
        rows[0]['status'] = '1'
        assert providers.zoho_mail(account, 't')[1] == 0  # Read elsewhere: refetched.
        with patch.object(providers, 'ZOHO_UNREAD_MAX_AGE', 0):
            providers.zoho_mail(account, 't')  # Stale: refetched.
    assert len(unread_calls) == 4
