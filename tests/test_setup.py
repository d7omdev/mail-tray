import threading
import time
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pytest
import requests

from mailtray import __main__ as cli, auth, secret_store, setup_service, storage
from mailtray.setup_web import make_server


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))  # Never the real tray status.
    monkeypatch.setattr(secret_store.keyring, 'get_password', lambda service, key: None)  # Never the real keyring.
    server = make_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    yield server, base
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


def post(base, server, path, data, headers=None):
    return requests.post(base + path, data=data, timeout=5, headers={
        'X-Setup-Token': server.state.csrf,
        'Content-Type': 'application/x-www-form-urlencoded', **(headers or {})
    })


def test_setup_page_shows_exact_links_and_existing_status(wizard):
    server, base = wizard
    page = requests.get(base, timeout=5)
    assert page.status_code == 200
    assert 'console.cloud.google.com/apis/library/gmail.googleapis.com' in page.text
    assert 'console.cloud.google.com/auth/audience' in page.text
    assert 'console.cloud.google.com/auth/clients' in page.text
    assert 'http://127.0.0.1:8765/callback' in page.text
    assert 'X-Setup-Token' in page.text
    assert 'no-store' == page.headers['Cache-Control']
    assert 'frame-ancestors' in page.headers['Content-Security-Policy']
    assert requests.get(base + '/status', timeout=5).json()['accounts'] == []
    for name in ('gmail', 'zoho', 'mail-tray'):
        assert requests.get(base + f'/icons/{name}.png', timeout=5).headers['Content-Type'] == 'image/png'


def test_setup_rejects_cross_origin_missing_csrf_and_invalid_input(wizard):
    server, base = wizard
    form = {'provider': 'gmail', 'region': 'com', 'client_id': 'desktop-id'}
    assert requests.post(base + '/connect', data=form, timeout=5).status_code == 403
    assert post(base, server, '/connect', form, {'Origin': 'https://evil.example'}).status_code == 403
    assert requests.get(base, headers={'Host': 'evil.example'}, timeout=5).status_code == 403
    assert post(base, server, '/connect', {**form, 'provider': 'bad'}).status_code == 400
    assert post(base, server, '/connect', {**form, 'client_id': ''}).status_code == 400
    assert post(base, server, '/connect', {**form, 'client_id': 'x' * 5000}).status_code == 400
    assert server.state.snapshot()['stage'] == 'ready'


def test_browser_setup_succeeds_without_exposing_credentials(wizard):
    server, base = wizard
    secret = 'private-client-secret'
    def connect(provider, client_id, client_secret, region, select):
        assert (provider, client_id, client_secret, region) == ('gmail', 'my-id', secret, 'com')
        storage.save(storage.config_dir() / 'accounts.json', {'accounts': [
            {'id': 'gmail:google:me@example.com', 'provider': 'gmail', 'email': 'me@example.com'}
        ]})
        return {'email': 'me@example.com'}
    with patch('mailtray.setup_web.connect_account', side_effect=connect):
        response = post(base, server, '/connect', {'provider': 'gmail', 'client_id': 'my-id',
                                                   'client_secret': secret, 'region': 'com'})
        assert response.status_code == 202
        for _ in range(100):
            status = requests.get(base + '/status', timeout=5).json()
            if status['stage'] == 'connected':
                break
            time.sleep(.01)
        assert status['stage'] == 'connected'
        assert status['accounts'] == [{'id': 'gmail:google:me@example.com', 'provider': 'gmail', 'email': 'me@example.com', 'client_id': '', 'region': 'com', 'signed_in': False, 'health': None}]
        assert 'within a minute' in status['message']
        assert secret not in response.text + str(status) + requests.get(base, timeout=5).text
    assert post(base, server, '/close', {}).status_code == 200


def test_setup_reports_provider_error_without_claiming_success(wizard):
    server, base = wizard
    with patch('mailtray.setup_web.connect_account', side_effect=RuntimeError(
            'Gmail refused access (403). Enable the Gmail API.')):
        assert post(base, server, '/connect', {'provider': 'gmail', 'client_id': 'id',
               'client_secret': '', 'region': 'com'}).status_code == 202
        for _ in range(100):
            status = requests.get(base + '/status', timeout=5).json()
            if status['stage'] == 'error':
                break
            time.sleep(.01)
        assert status['stage'] == 'error'
        assert 'Enable the Gmail API' in status['message']
        assert status['accounts'] == []


def test_zoho_multiple_mailboxes_requires_valid_selection(wizard):
    server, base = wizard
    def connect(provider, client_id, client_secret, region, select):
        selected = select([{'primaryEmailAddress': 'first@example.com'},
                           {'primaryEmailAddress': 'second@example.com'}])
        assert selected == 1
        return {'email': 'second@example.com'}
    with patch('mailtray.setup_web.connect_account', side_effect=connect):
        assert post(base, server, '/connect', {'provider': 'zoho', 'client_id': 'id',
               'client_secret': 'secret', 'region': 'eu'}).status_code == 202
        for _ in range(100):
            status = requests.get(base + '/status', timeout=5).json()
            if status['stage'] == 'choosing':
                break
            time.sleep(.01)
        assert status['mailboxes'] == ['first@example.com', 'second@example.com']
        assert post(base, server, '/select', {'index': '2'}).status_code == 400
        assert post(base, server, '/close', {}).status_code == 409
        assert post(base, server, '/select', {'index': '1'}).status_code == 200
        for _ in range(100):
            if server.state.snapshot()['stage'] == 'connected':
                break
            time.sleep(.01)
        assert server.state.snapshot()['stage'] == 'connected'


def test_guided_setup_oauth_callback_to_final_account_status(wizard):
    server, base = wizard
    callback_page = []

    def open_browser(url):
        params = parse_qs(urlsplit(url).query)
        redirect = params['redirect_uri'][0]
        def callback():
            response = requests.get(redirect, params={'state': params['state'][0], 'code': 'mock-code'}, timeout=5)
            callback_page.append(response.text)
        threading.Thread(target=callback, daemon=True).start()
        return True

    class Response:
        status_code = 200
        def raise_for_status(self):
            pass
        def json(self):
            return {'access_token': 'private-access', 'refresh_token': 'private-refresh', 'expires_in': 3600}

    real_post = requests.post
    def fake_post(url, *args, **kwargs):
        return Response() if url == auth.GOOGLE_TOKEN else real_post(url, *args, **kwargs)

    with patch.object(auth.webbrowser, 'open', side_effect=open_browser), \
         patch.object(auth.requests, 'post', side_effect=fake_post), \
         patch.object(setup_service, 'get', return_value={'emailAddress': 'user@example.com'}), \
         patch.object(setup_service, 'secret_set') as secret_set:
        assert post(base, server, '/connect', {'provider': 'gmail', 'region': 'com',
               'client_id': 'desktop-id', 'client_secret': 'secret'}).status_code == 202
        for _ in range(100):
            status = requests.get(base + '/status', timeout=5).json()
            if status['stage'] == 'connected':
                break
            time.sleep(.01)
        assert status['stage'] == 'connected'
        assert status['accounts'] == [{'id': 'gmail:google:user@example.com', 'email': 'user@example.com',
                                       'provider': 'gmail', 'client_id': 'desktop-id', 'region': 'com',
                                       'signed_in': False, 'health': None}]
        assert callback_page and 'Return to Mail Tray setup' in callback_page[0]
        assert 'private-access' not in str(status)
        secret_set.assert_called_once()


def test_gmail_profile_denied_is_not_mistaken_for_connected(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    response = requests.Response()
    response.status_code = 403
    error = requests.HTTPError(response=response)
    with patch.object(setup_service, 'authorize', return_value={'access_token': 'private'}), \
         patch.object(setup_service, 'get', side_effect=error), \
         patch.object(setup_service, 'secret_set') as secret_set:
        with pytest.raises(RuntimeError, match='Enable the Gmail API'):
            setup_service.connect_account('gmail', 'id', 'secret')
    secret_set.assert_not_called()
    assert storage.accounts() == []


def test_remove_account_clears_only_selected_credentials_and_seen_state(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path))
    first = {'id': 'gmail:google:first@example.com', 'email': 'first@example.com', 'provider': 'gmail'}
    second = {'id': 'zoho:eu:second@example.com', 'email': 'second@example.com', 'provider': 'zoho',
              'region': 'eu', 'account_id': '123'}
    storage.save(storage.config_dir() / 'accounts.json', {'accounts': [first, second]})
    storage.save(storage.state_dir() / 'seen.json', {first['id']: {'ids': ['a']},
                                                   second['id']: {'ids': ['b']}})
    with patch.object(setup_service.keyring, 'get_password', return_value='token'), \
         patch.object(setup_service.keyring, 'delete_password') as delete:
        result = setup_service.remove_account(first['id'])
    assert result == {'email': first['email'], 'state_cleared': True}
    delete.assert_called_once_with('mail-tray', first['id'])
    assert storage.accounts() == [second]
    assert storage.load(storage.state_dir() / 'seen.json', {}) == {second['id']: {'ids': ['b']}}


def test_remove_account_refuses_unknown_or_locked_keyring(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    first = {'id': 'gmail:google:first@example.com', 'email': 'first@example.com', 'provider': 'gmail'}
    storage.save(storage.config_dir() / 'accounts.json', {'accounts': [first]})
    with pytest.raises(ValueError, match='not connected'):
        setup_service.remove_account('gmail:google:unknown@example.com')
    with patch.object(setup_service.keyring, 'get_password', return_value='token'), \
         patch.object(setup_service.keyring, 'delete_password',
                      side_effect=setup_service.keyring.errors.KeyringError('locked')):
        with pytest.raises(RuntimeError, match='keyring'):
            setup_service.remove_account(first['id'])
    assert storage.accounts() == [first]


def test_remove_account_via_loopback_requires_csrf_and_updates_status(wizard):
    server, base = wizard
    account = {'id': 'gmail:google:me@example.com', 'email': 'me@example.com', 'provider': 'gmail'}
    storage.save(storage.config_dir() / 'accounts.json', {'accounts': [account]})
    assert requests.post(base + '/remove', data={'id': account['id']}, timeout=5).status_code == 403
    assert post(base, server, '/remove', {'id': account['id']},
                {'Origin': 'https://bad.example'}).status_code == 403
    with patch('mailtray.setup_web.remove_account', return_value={'email': account['email'],
                                                                  'state_cleared': True}) as remove:
        response = post(base, server, '/remove', {'id': account['id']})
        assert response.status_code == 200
        remove.assert_called_once_with(account['id'])
    assert server.state.snapshot()['stage'] == 'removed'
    assert 'me@example.com' in server.state.snapshot()['message']


def test_loopback_remove_deletes_real_records_and_rejects_busy_state(wizard, monkeypatch, tmp_path):
    server, base = wizard
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path))
    account = {'id': 'zoho:eu:me@example.com', 'email': 'me@example.com', 'provider': 'zoho',
               'region': 'eu', 'account_id': '123'}
    storage.save(storage.config_dir() / 'accounts.json', {'accounts': [account]})
    storage.save(storage.state_dir() / 'seen.json', {account['id']: {'ids': ['message']}})
    server.state.stage = 'authorizing'
    assert post(base, server, '/remove', {'id': account['id']}).status_code == 409
    assert storage.accounts() == [account]
    server.state.stage = 'ready'
    with patch.object(setup_service.keyring, 'get_password', side_effect=setup_service.keyring.errors.KeyringError('locked')):
        blocked = post(base, server, '/remove', {'id': account['id']})
    assert blocked.status_code == 409
    assert 'keyring' in blocked.text
    assert storage.accounts() == [account]
    with patch.object(setup_service.keyring, 'get_password', return_value='token'), \
         patch.object(setup_service.keyring, 'delete_password') as delete:
        assert post(base, server, '/remove', {'id': account['id']}).status_code == 200
    delete.assert_called_once_with('mail-tray', account['id'])
    assert storage.accounts() == []
    assert storage.load(storage.state_dir() / 'seen.json', {}) == {}
    assert post(base, server, '/remove', {'id': account['id']}).status_code == 404


def test_terminal_setup_remains_available(monkeypatch):
    monkeypatch.setattr('sys.argv', ['mail-tray', 'setup', 'gmail'])
    with patch('builtins.input', return_value='desktop-id'), \
         patch.object(cli.getpass, 'getpass', return_value=''), \
         patch.object(cli, 'connect_account', return_value={'email': 'user@example.com'}) as connect:
        cli.main()
    connect.assert_called_once()
    assert connect.call_args.args[:4] == ('gmail', 'desktop-id', '', 'com')


def test_terminal_and_browser_share_validation_and_storage(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    credentials = {'access_token': 'private-token', 'refresh_token': 'private-refresh'}
    with patch.object(setup_service, 'authorize', return_value=credentials), \
         patch.object(setup_service, 'get', return_value={'emailAddress': 'me@example.com'}), \
         patch.object(setup_service, 'secret_set') as save_secret:
        account = setup_service.connect_account('gmail', ' id ', ' secret ')
    assert account['email'] == 'me@example.com'
    assert storage.accounts() == [account]
    save_secret.assert_called_once_with(account['id'], credentials)
    assert 'private-token' not in (tmp_path / 'mail-tray' / 'accounts.json').read_text()
    with pytest.raises(ValueError):
        setup_service.connect_account('zoho', 'id', '', 'com')


def test_push_can_be_turned_on_and_off_from_setup(wizard):
    server, base = wizard
    assert requests.get(base + '/status', timeout=5).json()['push'] == {'enabled': False, 'project': '', 'error': '', 'working': None}
    assert post(base, server, '/push', {'project': 'My Project'}).status_code == 400
    assert post(base, server, '/push', {'project': 'p/../x'}).status_code == 400
    assert requests.post(base + '/push', data={'project': 'my-proj-1'}, timeout=5).status_code == 403  # No CSRF.
    assert post(base, server, '/push', {'project': 'my-proj-1'}).status_code == 200
    assert requests.get(base + '/status', timeout=5).json()['push']['project'] == 'my-proj-1'
    from mailtray.settings import load_settings
    assert load_settings().push_subscription == 'projects/my-proj-1/subscriptions/mail-tray'
    assert post(base, server, '/push', {'project': ''}).status_code == 200
    assert requests.get(base + '/status', timeout=5).json()['push']['enabled'] is False


def test_status_flags_accounts_whose_sign_in_is_missing(wizard):
    server, base = wizard
    storage.save(storage.config_dir() / 'accounts.json', {'accounts': [
        {'id': 'gmail:google:a@x.com', 'provider': 'gmail', 'email': 'a@x.com'},
        {'id': 'gmail:google:b@x.com', 'provider': 'gmail', 'email': 'b@x.com'}]})
    stored = {'gmail:google:a@x.com': '{"access_token": "private-access"}'}
    with patch.object(secret_store.keyring, 'get_password', side_effect=lambda service, key: stored.get(key)):
        status = requests.get(base + '/status', timeout=5).json()
    assert [a['signed_in'] for a in status['accounts']] == [True, False]
    assert 'private-access' not in str(status)


def test_gmail_sign_in_without_pubsub_warns_when_push_is_on(wizard):
    from mailtray.settings import save_push
    server, base = wizard
    save_push('projects/p1/topics/mail-tray', 'projects/p1/subscriptions/mail-tray')
    account = {'id': 'gmail:google:me@example.com', 'provider': 'gmail', 'email': 'me@example.com'}
    for granted, warned in (('https://www.googleapis.com/auth/gmail.readonly', True),
                            ('https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/pubsub', False)):
        with patch('mailtray.setup_web.connect_account', return_value=account), \
             patch('mailtray.setup_web.secret_get', return_value={'scope': granted}):
            server.state._connect('gmail', 'id', '', 'com')
        status = server.state.snapshot()
        assert ('Pub/Sub access wasn' in status['message']) is warned
        assert status['stage'] == ('error' if warned else 'connected')


def test_status_reports_tray_health_and_detects_stopped_tray(wizard, monkeypatch):
    import time as clock
    server, base = wizard
    account = {'id': 'gmail:google:a@x.com', 'provider': 'gmail', 'email': 'a@x.com'}
    storage.save(storage.config_dir() / 'accounts.json', {'accounts': [account]})
    health_file = storage.state_dir() / 'health.json'
    status = requests.get(base + '/status', timeout=5).json()
    assert status['tray_running'] is False and status['accounts'][0]['health'] is None
    storage.save(health_file, {'updated': clock.time(), 'push': '',
                               'accounts': {account['id']: {'ok': False, 'message': 'Sign-in missing.'}}})
    status = requests.get(base + '/status', timeout=5).json()
    assert status['tray_running'] is True
    assert status['accounts'][0]['health'] == {'ok': False, 'message': 'Sign-in missing.'}
    assert status['push']['working'] == ''
    storage.save(health_file, {'updated': clock.time() - 600, 'accounts': {}, 'push': None})
    assert requests.get(base + '/status', timeout=5).json()['tray_running'] is False  # Stale: tray stopped.
    health_file.write_text('{broken')
    assert requests.get(base + '/status', timeout=5).json()['tray_running'] is False


def test_sign_in_again_reuses_saved_client_or_asks_only_for_the_secret(wizard):
    server, base = wizard
    account = {'id': 'zoho:eu:a@x.com', 'provider': 'zoho', 'email': 'a@x.com',
               'client_id': 'zoho-client', 'region': 'eu', 'account_id': '1'}
    storage.save(storage.config_dir() / 'accounts.json', {'accounts': [account]})
    assert requests.post(base + '/reconnect', data={'id': account['id']}, timeout=5).status_code == 403  # CSRF.
    assert post(base, server, '/reconnect', {'id': 'nope'}).status_code == 404
    with patch('mailtray.setup_web.secret_get', side_effect=RuntimeError('No saved OAuth credentials')), \
         patch.object(server.state, 'start') as start:
        assert post(base, server, '/reconnect', {'id': account['id']}).status_code == 428
    start.assert_not_called()
    status = requests.get(base + '/status', timeout=5).json()
    assert (status['accounts'][0]['client_id'], status['accounts'][0]['region']) == ('zoho-client', 'eu')
    assert 'client_secret' not in str(status)
    with patch('mailtray.setup_web.secret_get', return_value={'client_id': 'zoho-client', 'client_secret': 's'}), \
         patch.object(server.state, 'start', return_value=True) as start:
        assert post(base, server, '/reconnect', {'id': account['id']}).status_code == 202
    start.assert_called_once_with('zoho', 'zoho-client', 's', 'eu')
