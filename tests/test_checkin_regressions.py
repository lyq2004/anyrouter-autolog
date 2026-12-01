"""Synthetic legacy check-in regressions: no credentials, live HTTP, or browser."""

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
	sys.path.insert(0, str(ROOT))

# checkin imports both dotenv and a module-level notification singleton.
# Block both side effects before importing it; never inspect a real .env file.
_notification_stub = ModuleType('utils.notify')
_notification_stub.notify = MagicMock(name='synthetic notifier')
with patch('dotenv.load_dotenv', return_value=False), patch.dict(sys.modules, {'utils.notify': _notification_stub}):
	checkin = importlib.import_module('checkin')

from utils.config import AccountConfig, AppConfig, ProviderConfig

_DEFAULT_COOKIES = object()


def fake_response(payload=None, *, status=200, text=None, invalid_json=False):
	response = MagicMock(name='synthetic HTTP response')
	response.status_code = status
	response.is_success = 200 <= status < 300
	response.headers = {'content-type': 'text/html' if invalid_json else 'application/json'}
	response.text = text if text is not None else json.dumps(payload)
	if invalid_json:
		response.json.side_effect = json.JSONDecodeError('Synthetic invalid JSON', response.text, 0)
	else:
		response.json.return_value = payload
	return response


def valid_user_response(*, quota=50_000_000, used=5_000_000):
	return fake_response({'success': True, 'data': {'quota': quota, 'used_quota': used}})


def legacy_provider(*, sign_in_path='/api/user/sign_in', waf_cookie_names=None):
	return ProviderConfig(
		name='legacy',
		domain='https://legacy.example.test',
		sign_in_path=sign_in_path,
		bypass_method='waf_cookies' if waf_cookie_names else None,
		waf_cookie_names=waf_cookie_names,
	)


def account(*, cookies=_DEFAULT_COOKIES, provider='legacy'):
	if cookies is _DEFAULT_COOKIES:
		cookies = {'session': 'synthetic-session'}
	return AccountConfig(cookies=cookies, api_user='42', provider=provider, name='Synthetic account')


def app_config(provider):
	return AppConfig(providers={'legacy': provider})


def install_client(monkeypatch, *, get_responses=None, post_response=None):
	client = MagicMock(name='synthetic HTTP client')
	if isinstance(get_responses, list):
		client.get.side_effect = get_responses
	elif get_responses is not None:
		client.get.return_value = get_responses
	if post_response is not None:
		client.post.return_value = post_response
	monkeypatch.setattr(checkin.httpx, 'Client', MagicMock(return_value=client))
	return client


@pytest.fixture(autouse=True)
def forbid_live_io(monkeypatch):
	"""Any accidental real transport, browser, or notifier call fails locally."""
	monkeypatch.setattr(
		checkin.httpx, 'Client', MagicMock(side_effect=AssertionError('Live HTTP is forbidden in regressions'))
	)
	monkeypatch.setattr(
		checkin, 'async_playwright', MagicMock(side_effect=AssertionError('Live browser is forbidden in regressions'))
	)
	monkeypatch.setattr(
		checkin,
		'get_waf_cookies_with_playwright',
		AsyncMock(side_effect=AssertionError('Live WAF acquisition is forbidden in regressions')),
	)
	monkeypatch.setattr(checkin, 'notify', MagicMock(name='synthetic notifier'))


def test_missing_provider_returns_three_item_failure():
	result = asyncio.run(checkin.check_in_account(account(provider='missing'), 1, AppConfig(providers={})))
	assert result == (False, None, None)


@pytest.mark.parametrize(
	'cookies', [None, {}, '', 'not-a-cookie', 123], ids=['none', 'empty-map', 'empty-text', 'invalid-text', 'number']
)
def test_missing_or_unusable_cookies_return_three_item_failure(cookies):
	result = asyncio.run(checkin.check_in_account(account(cookies=cookies), 1, app_config(legacy_provider())))
	assert result == (False, None, None)


def test_waf_failure_returns_three_item_failure(monkeypatch):
	provider = legacy_provider(waf_cookie_names=['acw_tc'])
	waf = AsyncMock(return_value=None)
	monkeypatch.setattr(checkin, 'get_waf_cookies_with_playwright', waf)
	result = asyncio.run(checkin.check_in_account(account(), 1, app_config(provider)))
	assert result == (False, None, None)
	waf.assert_awaited_once()


@pytest.mark.parametrize(
	'bad_response',
	[
		fake_response({'success': False}, status=401),
		fake_response({'success': True}, status=403),
		fake_response({'success': True}, status=500),
		fake_response({'success': False, 'message': 'Synthetic authentication failure'}),
		fake_response({'success': 'false', 'data': {'quota': 1, 'used_quota': 1}}),
		fake_response({'success': True, 'data': {}}),
		fake_response(text='<html>success</html>', invalid_json=True),
	],
	ids=['401', '403', '500', 'explicit-failure', 'string-success', 'missing-balances', 'html'],
)
def test_automatic_user_info_mode_cannot_succeed_on_bad_response(monkeypatch, bad_response):
	provider = legacy_provider(sign_in_path=None)
	client = install_client(monkeypatch, get_responses=bad_response)
	result = asyncio.run(checkin.check_in_account(account(), 1, app_config(provider)))
	assert isinstance(result, tuple) and len(result) == 3
	assert result[0] is False
	client.post.assert_not_called()
	client.close.assert_called_once()


@pytest.mark.parametrize('bad_first', [False, True], ids=['bad-after', 'bad-before'])
def test_automatic_user_info_mode_requires_both_reads_to_succeed(monkeypatch, bad_first):
	good = valid_user_response()
	bad = fake_response({'success': False}, status=401)
	responses = [bad, good] if bad_first else [good, bad]
	client = install_client(monkeypatch, get_responses=responses)
	result = asyncio.run(checkin.check_in_account(account(), 1, app_config(legacy_provider(sign_in_path=None))))
	assert isinstance(result, tuple) and len(result) == 3
	assert result[0] is False
	client.post.assert_not_called()
	client.close.assert_called_once()


@pytest.mark.parametrize(
	'text',
	['<html>success</html>', '<html>unsuccessful</html>', '<script>const success = true</script>'],
	ids=['html-success', 'html-unsuccessful', 'script-success'],
)
def test_non_json_success_words_are_not_checkin_success(text):
	client = MagicMock()
	client.post.return_value = fake_response(text=text, invalid_json=True)
	assert checkin.execute_check_in(client, 'Synthetic account', legacy_provider(), {}) is False


@pytest.mark.parametrize(
	'payload',
	[
		{'success': False, 'code': 0, 'message': 'Synthetic denial'},
		{'success': False, 'ret': 1, 'message': 'Synthetic denial'},
		{'success': 'false'},
		{'success': 'true'},
		{'success': 1},
		{'code': False},
		{'ret': True},
		None,
		[],
		['success'],
		'success',
		True,
		{},
		{'success': False, 'message': None},
		{'success': False, 'message': 123},
		{'success': False, 'message': {}},
		{'success': False, 'message': []},
		{'success': False, 'msg': None},
	],
	ids=[
		'explicit-false-code-zero',
		'explicit-false-ret-one',
		'string-false',
		'string-true',
		'integer-success',
		'boolean-code',
		'boolean-ret',
		'json-null',
		'empty-array',
		'array',
		'json-string',
		'json-boolean',
		'empty-object',
		'null-message',
		'numeric-message',
		'object-message',
		'array-message',
		'null-msg',
	],
)
def test_malformed_or_contradictory_checkin_json_fails_closed(payload):
	client = MagicMock()
	client.post.return_value = fake_response(payload)
	assert checkin.execute_check_in(client, 'Synthetic account', legacy_provider(), {}) is False


@pytest.mark.parametrize('status', [201, 302, 401, 403, 500])
def test_non_200_checkin_response_is_failure_even_with_success_marker(status):
	client = MagicMock()
	client.post.return_value = fake_response({'success': True}, status=status)
	assert checkin.execute_check_in(client, 'Synthetic account', legacy_provider(), {}) is False


@pytest.mark.parametrize(
	'payload',
	[
		{'success': True},
		{'ret': 1},
		{'code': 0},
		{'success': False, 'message': 'Already checked in today'},
		{'success': False, 'message': 'already signed in today'},
		{'success': False, 'message': '已经签到'},
		{'success': False, 'message': '今日已签到'},
		{'success': False, 'message': '重复签到'},
	],
	ids=[
		'success',
		'ret-one',
		'code-zero',
		'already-checked',
		'already-signed',
		'already-cn',
		'today-cn',
		'duplicate-cn',
	],
)
def test_legacy_success_and_already_checked_in_remain_successful(payload):
	client = MagicMock()
	client.post.return_value = fake_response(payload)
	headers = {'new-api-user': '42', 'Accept': 'application/json'}
	url = 'https://legacy.example.test/api/user/sign_in'
	assert checkin.execute_check_in(client, 'Synthetic account', legacy_provider(), headers) is True
	args, kwargs = client.post.call_args
	assert args == (url,)
	assert kwargs['headers']['new-api-user'] == '42'
	assert kwargs['headers']['Content-Type'] == 'application/json'
	assert kwargs['headers']['X-Requested-With'] == 'XMLHttpRequest'
	assert kwargs['timeout'] == 30
	assert headers == {'new-api-user': '42', 'Accept': 'application/json'}


_BAD_USER_PAYLOADS = [
	pytest.param(None, id='json-null'),
	pytest.param([], id='json-array'),
	pytest.param('success', id='json-string'),
	pytest.param({}, id='missing-success'),
	pytest.param({'success': 'false', 'data': {'quota': 1, 'used_quota': 1}}, id='string-false'),
	pytest.param({'success': 'true', 'data': {'quota': 1, 'used_quota': 1}}, id='string-true'),
	pytest.param({'success': 1, 'data': {'quota': 1, 'used_quota': 1}}, id='integer-success'),
	pytest.param({'success': True}, id='missing-data'),
	pytest.param({'success': True, 'data': None}, id='null-data'),
	pytest.param({'success': True, 'data': []}, id='array-data'),
	pytest.param({'success': True, 'data': {}}, id='missing-balances'),
	pytest.param({'success': True, 'data': {'used_quota': 1}}, id='missing-quota'),
	pytest.param({'success': True, 'data': {'quota': 1}}, id='missing-used-quota'),
]
for _field in ('quota', 'used_quota'):
	for _bad_value, _value_id in [
		(None, 'null'),
		('1', 'string'),
		(True, 'true'),
		(False, 'false'),
		(float('nan'), 'nan'),
		(float('inf'), 'infinity'),
		(float('-inf'), 'negative-infinity'),
	]:
		_balances = {'quota': 1, 'used_quota': 1}
		_balances[_field] = _bad_value
		_BAD_USER_PAYLOADS.append(pytest.param({'success': True, 'data': _balances}, id=f'{_field}-{_value_id}'))


@pytest.mark.parametrize('payload', _BAD_USER_PAYLOADS)
def test_invalid_user_info_does_not_default_to_a_successful_zero_balance(payload):
	client = MagicMock()
	client.get.return_value = fake_response(payload)
	info = checkin.get_user_info(client, {}, 'https://legacy.example.test/api/user/self')
	assert isinstance(info, dict)
	assert info.get('success') is False
	assert 'quota' not in info
	assert 'used_quota' not in info


@pytest.mark.parametrize(
	'quota, used, expected_quota, expected_used',
	[(0, 0, 0, 0), (500_000, 1_000_000, 1, 2), (235_000, 125_000, 0.47, 0.25)],
)
def test_valid_user_info_including_zero_balances_is_preserved(quota, used, expected_quota, expected_used):
	client = MagicMock()
	client.get.return_value = valid_user_response(quota=quota, used=used)
	info = checkin.get_user_info(client, {}, 'https://legacy.example.test/api/user/self')
	assert info['success'] is True
	assert info['quota'] == expected_quota
	assert info['used_quota'] == expected_used


def test_user_info_transport_error_is_not_success():
	client = MagicMock()
	client.get.side_effect = RuntimeError('Synthetic transport failure')
	info = checkin.get_user_info(client, {}, 'https://legacy.example.test/api/user/self')
	assert info['success'] is False


def test_fresh_waf_cookies_override_stale_account_values_without_mutation(monkeypatch):
	provider = legacy_provider(waf_cookie_names=['acw_tc', 'cdn_sec_tc'])
	fresh = {'acw_tc': 'synthetic-fresh-waf', 'cdn_sec_tc': 'synthetic-fresh-cdn'}
	user = {'session': 'synthetic-session', 'acw_tc': 'synthetic-stale-waf', 'cdn_sec_tc': 'synthetic-stale-cdn'}
	original = dict(user)
	waf = AsyncMock(return_value=fresh)
	monkeypatch.setattr(checkin, 'get_waf_cookies_with_playwright', waf)
	merged = asyncio.run(checkin.prepare_cookies('Synthetic account', provider, user))
	assert merged == {**original, **fresh}
	assert user == original
	waf.assert_awaited_once_with(
		'Synthetic account', f'{provider.domain}{provider.login_path}', provider.waf_cookie_names
	)


def test_non_waf_provider_preserves_user_cookies():
	user = {'session': 'synthetic-session', 'preference': 'synthetic-value'}
	merged = asyncio.run(checkin.prepare_cookies('Synthetic account', legacy_provider(), user))
	assert merged == user
	checkin.get_waf_cookies_with_playwright.assert_not_awaited()


def test_legacy_account_still_posts_checkin_and_returns_three_items(monkeypatch):
	provider = legacy_provider()
	client = install_client(
		monkeypatch,
		get_responses=[valid_user_response(), valid_user_response(quota=62_500_000)],
		post_response=fake_response({'success': True}),
	)
	result = asyncio.run(checkin.check_in_account(account(), 1, app_config(provider)))
	assert isinstance(result, tuple) and len(result) == 3
	assert result[0] is True
	assert result[1]['quota'] == 100
	assert result[2]['quota'] == 125
	assert client.post.call_args.args[0] == f'{provider.domain}{provider.sign_in_path}'
	assert client.post.call_args.kwargs['headers']['new-api-user'] == '42'
	client.close.assert_called_once()


@pytest.mark.parametrize(
	'cookies',
	[{'session': 'synthetic=a'}, 'session=synthetic=a', 'session=synthetic=a; preference=synthetic-value'],
)
def test_legacy_cookie_formats_remain_usable(cookies):
	parsed = checkin.parse_cookies(cookies)
	assert parsed['session'] == 'synthetic=a'
