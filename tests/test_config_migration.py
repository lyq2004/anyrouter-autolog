"""Pure configuration migration tests; never load dotenv or real account secrets."""

import importlib
import json
import sys
from types import ModuleType

import pytest

from utils.config import AccountConfig, AppConfig, ProviderConfig, load_accounts_config


@pytest.fixture(autouse=True)
def synthetic_environment(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('ANYROUTER_ACCOUNTS', raising=False)


def load_synthetic_accounts(monkeypatch, data):
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps(data))
	return load_accounts_config()


def test_default_anyrouter_uses_browser_and_current_routes():
	provider = AppConfig.load_from_env().get_provider('anyrouter')
	assert provider.checkin_mode == 'browser'
	assert provider.login_path == '/sign-in'
	assert provider.sign_in_path == '/api/user/checkin'
	assert provider.checkin_page == '/profile'
	assert provider.checkin_timezone == 'Asia/Shanghai'
	assert provider.user_info_path == '/api/user/self'
	assert provider.bypass_method is None
	assert provider.waf_cookie_names == []
	assert not provider.needs_waf_cookies()


def test_agentrouter_and_direct_construction_stay_legacy():
	agent = AppConfig.load_from_env().get_provider('agentrouter')
	assert agent.checkin_mode == 'legacy'
	assert agent.login_path == '/login'
	assert agent.sign_in_path is None
	assert agent.needs_waf_cookies()
	assert agent.waf_cookie_names == ['acw_tc']
	direct = ProviderConfig('anyrouter', 'https://example.invalid')
	assert direct.checkin_mode == 'legacy'
	assert direct.login_path == '/login'
	assert direct.sign_in_path == '/api/user/sign_in'
	assert direct.checkin_page == '/profile'


def test_new_provider_fields_append_to_old_positional_contract():
	provider = ProviderConfig(
		'custom', 'https://example.invalid', '/old-login', None, '/old-self', 'x-api-user', 'waf_cookies', ['waf']
	)
	assert provider.checkin_mode == 'legacy'
	assert provider.checkin_page == '/profile'
	assert provider.login_path == '/old-login'
	assert provider.login_api_path == '/api/user/login'
	assert provider.needs_waf_cookies()


def test_domain_only_override_keeps_anyrouter_migration(monkeypatch):
	monkeypatch.setenv('PROVIDERS', json.dumps({'anyrouter': {'domain': 'https://mirror.example.invalid'}}))
	app = AppConfig.load_from_env()
	provider = app.get_provider('anyrouter')
	assert provider.domain == 'https://mirror.example.invalid'
	assert provider.checkin_mode == 'browser'
	assert provider.login_path == '/sign-in'
	assert provider.sign_in_path == '/api/user/checkin'
	assert provider.checkin_page == '/profile'
	assert not provider.needs_waf_cookies()
	assert provider.checkin_timezone == 'Asia/Shanghai'
	assert app.get_provider('MIRROR.EXAMPLE.INVALID/') is provider
	assert app.get_provider('https://mirror.example.invalid/') is provider


def test_partial_builtin_override_does_not_require_domain(monkeypatch):
	monkeypatch.setenv('PROVIDERS', json.dumps({'anyrouter': {'checkin_page': '/account/checkin'}}))
	provider = AppConfig.load_from_env().get_provider('anyrouter')
	assert provider.domain == 'https://anyrouter.top'
	assert provider.checkin_page == '/account/checkin'
	assert provider.checkin_mode == 'browser'


def test_agent_domain_override_preserves_legacy_fields(monkeypatch):
	monkeypatch.setenv('PROVIDERS', json.dumps({'agentrouter': {'domain': 'https://agent.example.invalid'}}))
	provider = AppConfig.load_from_env().get_provider('agentrouter')
	assert provider.checkin_mode == 'legacy'
	assert provider.sign_in_path is None
	assert provider.needs_waf_cookies()
	assert provider.waf_cookie_names == ['acw_tc']


def test_explicit_custom_browser_fields_and_unknown_legacy_default(monkeypatch):
	monkeypatch.setenv(
		'PROVIDERS',
		json.dumps(
			{
				'custom': {'domain': 'https://custom.example.invalid'},
				'browser-custom': {
					'domain': 'https://browser.example.invalid',
					'checkin_mode': 'browser',
					'checkin_page': '/user/checkin',
					'checkin_timezone': 'America/New_York',
					'login_path': '/sign-in',
					'sign_in_path': '/api/user/checkin',
				},
			}
		),
	)
	app = AppConfig.load_from_env()
	assert app.get_provider('custom').checkin_mode == 'legacy'
	assert app.get_provider('custom').sign_in_path == '/api/user/sign_in'
	browser = app.get_provider('browser-custom')
	assert browser.checkin_mode == 'browser'
	assert browser.checkin_page == '/user/checkin'
	assert browser.checkin_timezone == 'America/New_York'
	assert browser.login_path == '/sign-in'
	assert browser.sign_in_path == '/api/user/checkin'


@pytest.mark.parametrize('mode', [None, '', 'automatic', 0, True, [], {}])
def test_provider_rejects_invalid_checkin_mode(mode):
	with pytest.raises(ValueError, match='checkin_mode'):
		ProviderConfig.from_dict('custom', {'domain': 'https://example.invalid', 'checkin_mode': mode})


@pytest.mark.parametrize('page', [None, '', ' ', 1, True, [], {}])
def test_provider_rejects_invalid_checkin_page(page):
	with pytest.raises(ValueError, match='checkin_page'):
		ProviderConfig.from_dict('custom', {'domain': 'https://example.invalid', 'checkin_page': page})


@pytest.mark.parametrize('timezone', [None, '', ' ', 1, True, [], {}])
def test_provider_rejects_invalid_timezone_types(timezone):
	with pytest.raises(ValueError, match='checkin_timezone'):
		ProviderConfig.from_dict('custom', {'domain': 'https://example.invalid', 'checkin_timezone': timezone})


def test_timezone_only_override_merges_builtin_fields(monkeypatch):
	monkeypatch.setenv('PROVIDERS', json.dumps({'anyrouter': {'checkin_timezone': 'Europe/London'}}))
	provider = AppConfig.load_from_env().get_provider('anyrouter')
	assert provider.checkin_timezone == 'Europe/London'
	assert provider.domain == 'https://anyrouter.top'
	assert provider.checkin_mode == 'browser'
	assert provider.sign_in_path == '/api/user/checkin'


def test_invalid_provider_override_does_not_erase_builtin_or_leak_values(monkeypatch, capsys):
	secret = 'SYNTHETIC-PROVIDER-SECRET'
	monkeypatch.setenv('PROVIDERS', json.dumps({'anyrouter': {'checkin_mode': {'secret': secret}}, secret: []}))
	provider = AppConfig.load_from_env().get_provider('anyrouter')
	assert provider.checkin_mode == 'browser'
	assert provider.sign_in_path == '/api/user/checkin'
	assert secret not in capsys.readouterr().out


@pytest.mark.parametrize('raw', ['not-json-SYNTHETIC-SECRET', '[1]', 'null', 'true'])
def test_invalid_provider_environment_uses_safe_defaults(monkeypatch, capsys, raw):
	monkeypatch.setenv('PROVIDERS', raw)
	assert AppConfig.load_from_env().get_provider('anyrouter').checkin_mode == 'browser'
	assert 'SYNTHETIC-SECRET' not in capsys.readouterr().out


def test_password_account_needs_no_old_cookie_or_api_user(monkeypatch):
	accounts = load_synthetic_accounts(monkeypatch, [{'username': 'synthetic-user', 'password': 'synthetic-password'}])
	assert len(accounts) == 1
	account = accounts[0]
	assert account.username == 'synthetic-user'
	assert account.password == 'synthetic-password'
	assert account.cookies is None
	assert account.api_user is None
	assert account.provider == 'anyrouter'
	assert account.get_display_name(0) == 'Account 1'


def test_password_and_legacy_accounts_can_load_together(monkeypatch):
	accounts = load_synthetic_accounts(
		monkeypatch,
		[
			{'name': 'Browser', 'username': 'synthetic-user', 'password': 'synthetic-password'},
			{'name': 'Legacy', 'provider': 'agentrouter', 'cookies': {'session': 'synthetic-cookie'}, 'api_user': 12},
		],
	)
	assert [account.name for account in accounts] == ['Browser', 'Legacy']
	assert accounts[1].api_user == '12'
	assert accounts[1].username is None
	assert accounts[1].password is None


@pytest.mark.parametrize('cookies', [{'session': 'synthetic-cookie'}, 'session=synthetic-cookie; other=1', {}])
@pytest.mark.parametrize('api_user, expected', [('12', '12'), (12, '12'), (0, '0')])
def test_legacy_cookie_types_and_integer_user_are_compatible(monkeypatch, cookies, api_user, expected):
	accounts = load_synthetic_accounts(monkeypatch, [{'cookies': cookies, 'api_user': api_user}])
	assert accounts[0].cookies == cookies
	assert accounts[0].api_user == expected


def test_old_account_positional_order_is_unchanged():
	account = AccountConfig({'session': 'synthetic-cookie'}, '12', 'agentrouter', 'Legacy')
	assert account.cookies == {'session': 'synthetic-cookie'}
	assert account.api_user == '12'
	assert account.provider == 'agentrouter'
	assert account.name == 'Legacy'
	assert account.username is None
	assert account.password is None


def test_account_repr_never_contains_authentication_secrets():
	account = AccountConfig(
		cookies={'session': 'SYNTHETIC-COOKIE-SECRET'},
		username='SYNTHETIC-USERNAME-SECRET',
		password='SYNTHETIC-PASSWORD-SECRET',
	)
	representation = repr(account)
	assert 'SYNTHETIC-COOKIE-SECRET' not in representation
	assert 'SYNTHETIC-USERNAME-SECRET' not in representation
	assert 'SYNTHETIC-PASSWORD-SECRET' not in representation


@pytest.mark.parametrize(
	'data',
	[
		{},
		{'username': 'synthetic-user'},
		{'password': 'synthetic-password'},
		{'username': None, 'password': 'synthetic-password'},
		{'username': '', 'password': 'synthetic-password'},
		{'username': ' ', 'password': 'synthetic-password'},
		{'username': True, 'password': 'synthetic-password'},
		{'username': [], 'password': 'synthetic-password'},
		{'username': 'synthetic-user', 'password': None},
		{'username': 'synthetic-user', 'password': ''},
		{'username': 'synthetic-user', 'password': ' '},
		{'username': 'synthetic-user', 'password': 123},
		{'username': 'synthetic-user', 'password': False},
		{'username': 'synthetic-user', 'password': {}},
		{'cookies': None, 'api_user': '12'},
		{'cookies': [], 'api_user': '12'},
		{'cookies': 12, 'api_user': '12'},
		{'cookies': False, 'api_user': '12'},
		{'cookies': {'session': 'synthetic-cookie'}},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': None},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': True},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': False},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': 1.5},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': []},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': ''},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': ' '},
		{'cookies': {'session': 'synthetic-cookie'}, 'api_user': '12', 'username': 'partial'},
	],
)
def test_malformed_credentials_fail_closed_without_secret_output(monkeypatch, capsys, data):
	data = {**data, 'unrelated_secret': 'SYNTHETIC-NOT-TO-LOG'}
	assert load_synthetic_accounts(monkeypatch, [data]) is None
	assert 'SYNTHETIC-NOT-TO-LOG' not in capsys.readouterr().out
	with pytest.raises(ValueError) as caught:
		AccountConfig.from_dict(data, 0)
	assert 'SYNTHETIC-NOT-TO-LOG' not in str(caught.value)


@pytest.mark.parametrize('field', ['provider', 'name'])
@pytest.mark.parametrize('value', [None, '', ' ', True, 12, [], {'secret': 'SYNTHETIC-METADATA-SECRET'}])
def test_provider_and_display_name_types_are_validated(monkeypatch, capsys, field, value):
	data = {'username': 'synthetic-user', 'password': 'SYNTHETIC-PASSWORD-SECRET', field: value}
	assert load_synthetic_accounts(monkeypatch, [data]) is None
	output = capsys.readouterr().out
	assert 'SYNTHETIC-PASSWORD-SECRET' not in output
	assert 'SYNTHETIC-METADATA-SECRET' not in output


@pytest.mark.parametrize('data', [None, {}, True, 12, 'SYNTHETIC-RAW-SECRET', [None], [True], [12], ['secret']])
def test_accounts_top_level_and_entries_are_validated(monkeypatch, capsys, data):
	assert load_synthetic_accounts(monkeypatch, data) is None
	assert 'SYNTHETIC-RAW-SECRET' not in capsys.readouterr().out


def test_invalid_json_never_prints_raw_secret(monkeypatch, capsys):
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', 'SYNTHETIC-INVALID-JSON-SECRET')
	assert load_accounts_config() is None
	assert 'SYNTHETIC-INVALID-JSON-SECRET' not in capsys.readouterr().out


def test_missing_accounts_is_reported_without_reading_files(capsys):
	assert load_accounts_config() is None
	assert 'ANYROUTER_ACCOUNTS' in capsys.readouterr().out


def test_mixed_invalid_account_list_does_not_partially_load(monkeypatch):
	assert (
		load_synthetic_accounts(
			monkeypatch,
			[{'username': 'synthetic-user', 'password': 'synthetic-password'}, {'username': 'missing-password'}],
		)
		is None
	)


def test_valid_password_strings_are_not_modified(monkeypatch):
	accounts = load_synthetic_accounts(
		monkeypatch, [{'username': ' synthetic-user ', 'password': ' synthetic-password ', 'provider': ' anyrouter '}]
	)
	assert accounts[0].username == ' synthetic-user '
	assert accounts[0].password == ' synthetic-password '
	assert accounts[0].provider == 'anyrouter'


def test_config_import_never_calls_dotenv(monkeypatch):
	stub = ModuleType('dotenv')

	def fail_if_called(*args, **kwargs):
		raise AssertionError('configuration import must never read dotenv files')

	stub.load_dotenv = fail_if_called
	monkeypatch.setitem(sys.modules, 'dotenv', stub)
	module = importlib.reload(sys.modules['utils.config'])
	assert callable(module.load_accounts_config)
	assert module.ProviderConfig('direct', 'https://example.invalid').checkin_mode == 'legacy'
