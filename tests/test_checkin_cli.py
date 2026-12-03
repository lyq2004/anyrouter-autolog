"""Synthetic CLI status and reward attribution: never read credentials or notify."""

import asyncio
import importlib
import sys
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_notification = ModuleType('utils.notify')
_notification.notify = MagicMock()
with patch('dotenv.load_dotenv', return_value=False), patch.dict(sys.modules, {'utils.notify': _notification}):
	checkin = importlib.import_module('checkin')

from utils.checkin_protocol import parse_user_info
from utils.config import AccountConfig, AppConfig, ProviderConfig


@pytest.fixture
def isolated_main(monkeypatch):
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: AppConfig(providers={}))
	monkeypatch.setattr(checkin, 'load_balance_hash', lambda: None)
	monkeypatch.setattr(checkin, 'save_balance_hash', MagicMock())
	monkeypatch.setattr(checkin, 'generate_balance_hash', lambda _: 'synthetic-hash')
	monkeypatch.setattr(checkin, 'notify', MagicMock())
	monkeypatch.setattr(checkin.httpx, 'Client', MagicMock(side_effect=AssertionError('No live HTTP')))
	monkeypatch.setattr(checkin, 'async_playwright', MagicMock(side_effect=AssertionError('No live browser')))
	formatter = MagicMock(wraps=checkin.format_check_in_notification)
	monkeypatch.setattr(checkin, 'format_check_in_notification', formatter)
	return formatter


def run_main(monkeypatch, results):
	accounts = [
		AccountConfig(name=f'Synthetic {i + 1}', username='synthetic', password='synthetic')
		for i in range(len(results))
	]
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: accounts)
	attempts = AsyncMock(side_effect=results)
	monkeypatch.setattr(checkin, 'check_in_account', attempts)
	with pytest.raises(SystemExit) as error:
		asyncio.run(checkin.main())
	return error.value.code, attempts


@pytest.mark.parametrize(('statuses', 'code'), [([True, True], 0), ([True, False], 1), ([False, False], 1)])
def test_every_account_must_succeed_for_zero_exit(monkeypatch, isolated_main, statuses, code):
	actual, attempts = run_main(monkeypatch, [(ok, None, None) for ok in statuses])
	assert actual == code
	assert attempts.await_count == len(statuses)


def test_empty_account_list_is_failure(monkeypatch, isolated_main):
	actual, attempts = run_main(monkeypatch, [])
	assert actual == 1
	assert attempts.await_count == 0


@pytest.mark.parametrize(
	('status', 'receipt', 'increase', 'expected'),
	[('checked_in', 25, 100, 25), ('already_checked_in', 0, 25, 0), (None, None, 25, 25)],
)
def test_browser_reward_uses_receipt_not_balance_delta(
	monkeypatch, isolated_main, capsys, status, receipt, increase, expected
):
	before = {'success': True, 'quota': 100, 'used_quota': 10}
	after = {'success': True, 'quota': 100 + increase, 'used_quota': 10}
	if status is not None:
		after.update(checkin_status=status, reward=receipt)
	actual, _ = run_main(monkeypatch, [(True, before, after)])
	assert actual == 0
	detail = isolated_main.call_args.args[0]
	assert detail['check_in_reward'] == expected
	output = capsys.readouterr().out
	if status == 'already_checked_in':
		assert '🎁 签到获得' not in output
		assert '本轮不计新增奖励' in output
		assert '余额变化: +$25.00' in output


def test_legacy_zero_delta_does_not_claim_today_was_proven(isolated_main):
	detail = {
		'name': 'Synthetic',
		'before_quota': 10,
		'before_used': 0,
		'after_quota': 10,
		'after_used': 0,
		'check_in_reward': 0,
		'usage_increase': 0,
		'balance_change': 0,
	}
	assert '今日已签到' not in checkin.format_check_in_notification(detail)


def test_overflowing_total_balance_fails_closed():
	assert parse_user_info({'success': True, 'data': {'quota': 1e308, 'used_quota': 1e308}})['success'] is False


@pytest.mark.parametrize(
	'message', ['Already logged in', 'already logged out', 'check-in already failed', 'not already checked in today']
)
def test_unrelated_already_text_is_not_checkin_success(message):
	client = MagicMock()
	client.post.return_value.status_code = 200
	client.post.return_value.json.return_value = {'success': False, 'message': message}
	provider = ProviderConfig(name='legacy', domain='https://legacy.example.test')
	assert checkin.execute_check_in(client, 'Synthetic', provider, {}) is False


def test_late_processing_failure_cannot_leave_zero_exit(monkeypatch, isolated_main, capsys):
	code, _ = run_main(monkeypatch, [(True, None, {'success': True, 'quota': 1})])
	assert code == 1
	assert 'all accounts successful' not in capsys.readouterr().out.lower()


def test_propagated_account_exception_is_sanitized(monkeypatch, isolated_main, capsys):
	secret = 'synthetic-credential-marker'
	code, _ = run_main(monkeypatch, [RuntimeError(secret)])
	assert code == 1
	assert secret not in capsys.readouterr().out
	assert secret not in repr(checkin.notify.mock_calls)


def test_top_level_exception_is_sanitized(monkeypatch, isolated_main, capsys):
	secret = 'synthetic-top-level-credential-marker'
	monkeypatch.setattr(checkin, 'main', lambda: object())
	monkeypatch.setattr(checkin.asyncio, 'run', MagicMock(side_effect=RuntimeError(secret)))
	with pytest.raises(SystemExit) as error:
		checkin.run_main()
	assert error.value.code == 1
	assert secret not in capsys.readouterr().out


def install_browser_config(monkeypatch):
	config = AppConfig(
		providers={
			'anyrouter': ProviderConfig(name='anyrouter', domain='https://synthetic.example', checkin_mode='browser')
		}
	)
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: config)
	monkeypatch.setattr(checkin, 'monotonic', lambda: 0.0)
	sleep = AsyncMock()
	monkeypatch.setattr(checkin.asyncio, 'sleep', sleep)
	return config, sleep


def test_same_origin_browser_accounts_are_paced(monkeypatch, isolated_main):
	_, sleep = install_browser_config(monkeypatch)
	code, attempts = run_main(monkeypatch, [(True, None, None)] * 3)
	assert code == 0 and attempts.await_count == 3
	assert [c.args for c in sleep.await_args_list] == [(60.0,), (60.0,)]


def test_same_origin_spacing_uses_elapsed_monotonic_time(monkeypatch, isolated_main):
	_, sleep = install_browser_config(monkeypatch)
	monkeypatch.setattr(checkin, 'monotonic', MagicMock(side_effect=[0.0, 20.0, 60.0]))
	code, _ = run_main(monkeypatch, [(True, None, None)] * 2)
	assert code == 0
	sleep.assert_awaited_once_with(40.0)


def test_login_block_skips_remaining_origin_and_keeps_nonzero_exit(monkeypatch, isolated_main, capsys):
	_, sleep = install_browser_config(monkeypatch)
	block = (False, None, {'success': False, 'failure_reason': 'origin_blocked', 'error': 'HTTP 403'})
	code, attempts = run_main(monkeypatch, [block, (True, None, None), (True, None, None)])
	assert code == 1 and attempts.await_count == 1
	sleep.assert_not_awaited()
	assert capsys.readouterr().out.count('no login submitted') == 2


@pytest.mark.parametrize('last_provider', ['anyrouter', 'alias'])
def test_block_does_not_skip_other_provider_origins(monkeypatch, isolated_main, last_provider):
	config, sleep = install_browser_config(monkeypatch)
	config.providers['other'] = ProviderConfig(name='other', domain='https://other.example', checkin_mode='browser')
	config.providers['alias'] = ProviderConfig(
		name='alias', domain='https://synthetic.example:443', checkin_mode='browser'
	)
	accounts = [
		AccountConfig(provider=p, username='synthetic', password='synthetic')
		for p in ['anyrouter', 'other', last_provider]
	]
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: accounts)
	attempts = AsyncMock(
		side_effect=[(False, None, {'success': False, 'failure_reason': 'origin_blocked'}), (True, None, None)]
	)
	monkeypatch.setattr(checkin, 'check_in_account', attempts)
	with pytest.raises(SystemExit) as error:
		asyncio.run(checkin.main())
	assert error.value.code == 1 and attempts.await_count == 2
	sleep.assert_not_awaited()
