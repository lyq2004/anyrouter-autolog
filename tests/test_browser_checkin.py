"""Synthetic tests: no real browser, credentials, environment files, or HTTP IO."""

import asyncio
import copy
import os
from datetime import datetime as RealDatetime
from datetime import timedelta, tzinfo
from functools import wraps
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from utils import browser_checkin as checkin

_REAL_TODAY = checkin._today
TODAY = '2026-11-30'
DOMAIN = 'https://anyrouter.example'
SECRET = 'synthetic-password-never-log'
USERNAME = 'synthetic-user-never-log'


def run_async(function):
	@wraps(function)
	def run(*args, **kwargs):
		return asyncio.run(function(*args, **kwargs))

	return run


class SyntheticZone(tzinfo):
	"""Only the fixed zones needed by these pure tests; no platform IANA IO."""

	def __init__(self, key):
		if key not in ('Asia/Shanghai', 'UTC'):
			raise ValueError('Unknown synthetic timezone')
		self.key = key
		self.offset = timedelta(hours=8 if key == 'Asia/Shanghai' else 0)

	def utcoffset(self, dt):
		return self.offset

	def dst(self, dt):
		return timedelta(0)

	def tzname(self, dt):
		return self.key


def user_payload(quota=50000000):
	return {'success': True, 'data': {'quota': quota, 'used_quota': 5000000}}


def stats_payload(checked=False, date=TODAY, award=12500000):
	return {
		'success': True,
		'data': {
			'enabled': True,
			'min_quota': 12500000,
			'max_quota': 12500000,
			'stats': {
				'checked_in_today': checked,
				'checkin_count': int(checked),
				'records': [{'checkin_date': date, 'quota_awarded': award}] if checked else [],
				'total_checkins': int(checked),
				'total_quota': award if checked else 0,
			},
		},
	}


def login_payload():
	return {'success': True, 'data': {'access_token': 'synthetic-token', 'token_type': 'Bearer'}}


def receipt_payload(date=TODAY, award=12500000):
	return {'success': True, 'data': {'checkin_date': date, 'quota_awarded': award}}


class Response:
	def __init__(self, path, payload, method='GET', status=200, domain=DOMAIN):
		self.url = domain + path
		self.request = SimpleNamespace(method=method)
		self.status = status
		self.headers = {}
		self.payload = payload

	async def json(self):
		if isinstance(self.payload, Exception):
			raise self.payload
		return copy.deepcopy(self.payload)


class Pending:
	def __init__(self, page, predicate):
		self.page = page
		self.predicate = predicate
		self.response = None

	async def __aenter__(self):
		self.page.pending.append(self)
		return self

	async def __aexit__(self, exc_type, exc, traceback):
		self.page.pending.remove(self)
		if exc_type is None and self.response is None:
			raise TimeoutError(SECRET)
		return False

	@property
	def value(self):
		async def get():
			if self.response is None:
				raise TimeoutError(SECRET)
			return self.response

		return get()


class Locator:
	def __init__(self, page, selector=None, name=None):
		self.page = page
		self.selector = selector
		self.name = name

	async def fill(self, value, **kwargs):
		self.page.fills.append((self.selector, value))
		if self.page.fill_error:
			raise self.page.fill_error

	async def click(self, **kwargs):
		if self.selector == 'form button[type="submit"]':
			self.page.login_clicks += 1
			if self.page.login_error:
				raise self.page.login_error
			self.page.emit(self.page.login_responses)
			self.page.url = DOMAIN + '/dashboard/overview'
			return
		assert self.name == '立即签到'
		self.page.checkin_clicks += 1
		if self.page.post_error:
			raise self.page.post_error
		self.page.emit(self.page.post_responses)


class Page:
	def __init__(self, batches=None, post=None):
		self.url = DOMAIN + '/profile'
		self.batches = list(batches or [])
		self.post_responses = [] if post is None else [post]
		self.login_responses = [Response('/api/user/login', login_payload(), 'POST')]
		self.pending = []
		self.predicates = []
		self.gotos = []
		self.fills = []
		self.checkin_clicks = 0
		self.login_clicks = 0
		self.role_calls = []
		self.login_status = 200
		self.login_redirect = None
		self.login_error = None
		self.post_error = None
		self.fill_error = None
		self.close = AsyncMock()
		self.route = AsyncMock()

	def emit(self, responses):
		for response in responses:
			for pending in list(self.pending):
				if pending.response is None and pending.predicate(response):
					pending.response = response

	def expect_response(self, predicate, **kwargs):
		self.predicates.append(predicate)
		return Pending(self, predicate)

	async def goto(self, url, **kwargs):
		self.gotos.append(url)
		self.url = url
		if urlsplit(url).path == '/sign-in':
			if self.login_redirect:
				self.url = self.login_redirect
			return SimpleNamespace(status=self.login_status)
		assert url == DOMAIN + '/profile'
		if not self.batches:
			return SimpleNamespace(status=200)
		batch = self.batches.pop(0)
		if isinstance(batch, Exception):
			raise batch
		self.emit(batch)
		return SimpleNamespace(status=200)

	def locator(self, selector):
		return Locator(self, selector=selector)

	def get_by_role(self, role, *, name, exact):
		self.role_calls.append((role, name, exact))
		return Locator(self, name=name)

	async def wait_for_url(self, predicate, **kwargs):
		if not predicate(self.url):
			raise TimeoutError(SECRET)


def profile_batch(checked=False, quota=50000000, *, stats=None, info=None):
	return [
		Response('/api/user/self', user_payload(quota) if info is None else info),
		Response('/api/user/checkin', stats_payload(checked) if stats is None else stats),
	]


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
	monkeypatch.setattr(os, 'environ', {})
	monkeypatch.setattr(checkin, '_today', lambda provider: TODAY)
	monkeypatch.setattr(checkin, '_VERIFY_DELAY', 0)
	monkeypatch.setattr(checkin, 'ZoneInfo', SyntheticZone)

	def forbidden():
		raise AssertionError('Real Playwright is forbidden in these tests')

	monkeypatch.setattr(checkin, 'async_playwright', forbidden)


@pytest.fixture
def provider():
	return SimpleNamespace(
		domain=DOMAIN,
		login_path='/sign-in',
		checkin_page='/profile',
		user_info_path='/api/user/self',
		login_api_path='/api/user/login',
		sign_in_path='/api/user/checkin',
		checkin_mode='browser',
		checkin_timezone='Asia/Shanghai',
	)


@pytest.fixture
def account():
	return SimpleNamespace(username=USERNAME, password=SECRET)


def install_engine(monkeypatch, page):
	context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
	browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
	chromium = SimpleNamespace(launch=AsyncMock(return_value=browser))
	engine = SimpleNamespace(chromium=chromium)

	class Manager:
		async def __aenter__(self):
			return engine

		async def __aexit__(self, exc_type, exc, traceback):
			return False

	monkeypatch.setattr(checkin, 'async_playwright', Manager)
	return context, browser, chromium


@run_async
async def test_already_checked_requires_today_record_and_never_clicks(provider):
	page = Page([profile_batch(True)])
	success, before, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True and before['success'] is True
	assert after == {**before, 'checkin_status': 'already_checked_in', 'checkin_date': TODAY, 'reward': 0}
	assert page.checkin_clicks == 0
	assert page.gotos == [DOMAIN + '/profile']
	page.close.assert_not_awaited()


@run_async
async def test_click_once_receipt_and_final_profile_are_both_required(provider):
	page = Page(
		[profile_batch(), profile_batch(True, quota=62500000)],
		Response('/api/user/checkin', receipt_payload(), 'POST'),
	)
	success, before, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True
	assert after['checkin_status'] == 'checked_in' and after['reward'] == 25
	assert after['checkin_date'] == TODAY
	assert after['quota'] > before['quota'] and after['used_quota'] == before['used_quota']
	assert page.checkin_clicks == 1 and len(page.gotos) == 2
	assert page.role_calls == [('button', '立即签到', True)]
	page.close.assert_not_awaited()


@pytest.mark.parametrize(
	'payload',
	[
		None,
		[],
		{'success': False},
		{'success': 'true', 'data': {'quota': 1, 'used_quota': 1}},
		{'success': True, 'data': {}},
		{'success': True, 'data': {'quota': True, 'used_quota': 1}},
		{'success': True, 'data': {'quota': float('nan'), 'used_quota': 1}},
		{'success': True, 'data': {'quota': 1, 'used_quota': float('inf')}},
		ValueError(SECRET),
	],
)
@run_async
async def test_invalid_user_info_fails_before_click(provider, payload):
	page = Page([profile_batch(info=payload)])
	# None is an explicit malformed response, not the helper's default marker.
	page.batches[0][0].payload = payload
	assert await checkin.check_in_page(page, provider, 'Example account') == (False, None, None)
	assert page.checkin_clicks == 0


@pytest.mark.parametrize('status', [401, 403, 500])
@run_async
async def test_non_200_user_info_fails_before_click(provider, status):
	batch = profile_batch()
	batch[0].status = status
	page = Page([batch])
	result = await checkin.check_in_page(page, provider, 'Example account')
	assert result[0] is False
	if status == 403:
		assert result[2]['failure_reason'] == 'origin_blocked'
	assert page.checkin_clicks == 0


@pytest.mark.parametrize(
	'payload',
	[
		None,
		[],
		{'success': False},
		{'success': 'true', 'data': {}},
		{'success': True, 'data': {'enabled': False, 'stats': {'checked_in_today': False, 'records': []}}},
		{'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': 'false', 'records': []}}},
		{'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': False}}},
		stats_payload(True, date='2026-11-29'),
		stats_payload(True, award=0),
		stats_payload(True, award=True),
		{
			'success': True,
			'data': {
				'enabled': True,
				'stats': {'checked_in_today': False, 'records': [{'checkin_date': TODAY, 'quota_awarded': 12500000}]},
			},
		},
		ValueError(SECRET),
	],
)
@run_async
async def test_invalid_or_inconsistent_stats_never_click(provider, payload):
	page = Page([profile_batch()])
	page.batches[0][1].payload = payload
	assert await checkin.check_in_page(page, provider, 'Example account') == (False, None, None)
	assert page.checkin_clicks == 0


@pytest.mark.parametrize(
	'payload',
	[
		None,
		[],
		{'success': False, 'code': 0, 'data': {'checkin_date': TODAY, 'quota_awarded': 12500000}},
		{'success': 'true', 'data': {'checkin_date': TODAY, 'quota_awarded': 12500000}},
		{'success': True, 'data': {}},
		receipt_payload('2026-11-29'),
		receipt_payload(award=0),
		receipt_payload(award=-1),
		receipt_payload(award=True),
		receipt_payload(award='12500000'),
		receipt_payload(award=float('nan')),
		ValueError(SECRET),
	],
)
@run_async
async def test_invalid_post_receipt_is_not_success_or_retried(provider, payload):
	page = Page([profile_batch(), profile_batch(True)], Response('/api/user/checkin', payload, 'POST'))
	assert await checkin.check_in_page(page, provider, 'Example account') == (False, None, None)
	assert page.checkin_clicks == 1 and len(page.gotos) == 1


@pytest.mark.parametrize('status', [401, 403, 404, 500])
@run_async
async def test_non_200_post_receipt_fails(provider, status):
	page = Page([profile_batch()], Response('/api/user/checkin', receipt_payload(), 'POST', status))
	result = await checkin.check_in_page(page, provider, 'Example account')
	assert result[0] is False
	if status == 403:
		assert result[2]['failure_reason'] == 'origin_blocked'
	assert page.checkin_clicks == 1


@run_async
async def test_unknown_post_gets_one_verification_and_never_claims_new_reward(provider):
	page = Page([profile_batch(), profile_batch(True, quota=62500000)])
	success, before, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True and after['checkin_status'] == 'already_checked_in' and after['reward'] == 0
	assert after['quota'] > before['quota']
	assert page.checkin_clicks == 1 and len(page.gotos) == 2


@pytest.mark.parametrize('recovery', [profile_batch(), profile_batch(stats={'success': False}), TimeoutError(SECRET)])
@run_async
async def test_unknown_post_unverified_status_fails_with_bounded_recovery(provider, recovery):
	page = Page([profile_batch(), recovery])
	assert await checkin.check_in_page(page, provider, 'Example account') == (False, None, None)
	assert page.checkin_clicks == 1 and 2 <= len(page.gotos) <= 1 + checkin._VERIFY_ATTEMPTS


@run_async
async def test_uncertain_click_exception_can_only_recover_from_real_today_status(provider):
	page = Page([profile_batch(), profile_batch(True)])
	page.post_error = TimeoutError(SECRET)
	success, _, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True and after['reward'] == 0
	assert page.checkin_clicks == 1 and len(page.gotos) == 2


@run_async
async def test_positive_receipt_without_final_today_status_is_not_success(provider):
	page = Page([profile_batch(), profile_batch()], Response('/api/user/checkin', receipt_payload(), 'POST'))
	assert await checkin.check_in_page(page, provider, 'Example account') == (False, None, None)
	assert page.checkin_clicks == 1 and len(page.gotos) >= 2


@run_async
async def test_lagging_check_in_record_is_re_read_without_second_click(provider):
	page = Page(
		[profile_batch(), profile_batch(), profile_batch(True, quota=62500000)],
		Response('/api/user/checkin', receipt_payload(), 'POST'),
	)
	success, before, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True and after['reward'] == 25 and after['checkin_date'] == TODAY
	assert page.checkin_clicks == 1 and len(page.gotos) == 3


@run_async
async def test_response_matcher_requires_same_origin_exact_path_and_method(provider):
	endpoint = DOMAIN + '/api/user/self'
	assert checkin._matches(Response('/api/user/self?p=1', user_payload()), endpoint, 'GET')
	for response in [
		Response('/api/user/self', user_payload(), domain='https://other.example'),
		Response('/api/user/self', user_payload(), domain='http://anyrouter.example'),
		Response('/api/user/selfish', user_payload()),
		Response('/api/user/self', user_payload(), method='POST'),
	]:
		assert not checkin._matches(response, endpoint, 'GET')


@pytest.mark.parametrize(
	'field,value',
	[
		('username', None),
		('username', ''),
		('username', '  '),
		('username', 12),
		('password', None),
		('password', ''),
		('password', '  '),
		('password', False),
	],
)
@run_async
async def test_wrapper_rejects_missing_credentials_before_browser_start(provider, account, field, value):
	setattr(account, field, value)
	assert await checkin.browser_check_in(account, provider, 'Example account') == (False, None, None)


@run_async
async def test_wrapper_fresh_visible_context_exact_form_and_cleanup(provider, account, monkeypatch):
	page = Page([profile_batch(True)])
	context, browser, chromium = install_engine(monkeypatch, page)
	success, _, after = await checkin.browser_check_in(account, provider, 'Example account')
	assert success is True and after['checkin_status'] == 'already_checked_in'
	chromium.launch.assert_awaited_once_with(headless=False)
	browser.new_context.assert_awaited_once_with(
		locale='zh-CN', timezone_id='Asia/Shanghai', viewport={'width': 1280, 'height': 900}, service_workers='block'
	)
	assert page.fills == [('input[name="username"]', USERNAME), ('input[name="password"]', SECRET)]
	assert page.login_clicks == 1 and page.checkin_clicks == 0
	context.close.assert_awaited_once()
	browser.close.assert_awaited_once()


@run_async
async def test_login_and_self_without_post_or_today_record_is_not_checkin_success(provider, account, monkeypatch):
	page = Page([profile_batch(), profile_batch()])
	context, browser, _ = install_engine(monkeypatch, page)
	assert await checkin.browser_check_in(account, provider, 'Example account') == (False, None, None)
	assert page.login_clicks == 1 and page.checkin_clicks == 1
	context.close.assert_awaited_once()
	browser.close.assert_awaited_once()


@pytest.mark.parametrize(
	'failure', ['403', 'foreign_origin', 'fill', 'mfa', 'login_401', 'login_403', 'login_rejected', 'new_page']
)
@run_async
async def test_wrapper_failure_closes_resources_and_does_not_log_credentials(
	provider, account, monkeypatch, capsys, failure
):
	page = Page([profile_batch(True)])
	context, browser, _ = install_engine(monkeypatch, page)
	if failure == '403':
		page.login_status = 403
	elif failure == 'foreign_origin':
		page.login_redirect = 'https://other.example/sign-in'
	elif failure == 'fill':
		page.fill_error = TimeoutError(SECRET + USERNAME)
	elif failure == 'mfa':
		page.login_responses = []
	elif failure == 'login_401':
		page.login_responses[0].status = 401
	elif failure == 'login_403':
		page.login_responses[0].status = 403
	elif failure == 'login_rejected':
		page.login_responses[0].payload = {'success': False, 'message': 'invalid credentials'}
	elif failure == 'new_page':
		context.new_page.side_effect = RuntimeError(SECRET)
	result = await checkin.browser_check_in(account, provider, 'Example account')
	if failure in ('403', 'login_403'):
		assert result == (False, None, {'success': False, 'failure_reason': 'origin_blocked', 'error': 'HTTP 403'})
	else:
		assert result == (False, None, None)
	context.close.assert_awaited_once()
	browser.close.assert_awaited_once()
	assert page.checkin_clicks == 0
	if failure in ('403', 'foreign_origin'):
		assert not page.fills
	if failure == 'login_403':
		assert 'HTTP 403' in capsys.readouterr().out
	output = capsys.readouterr().out
	assert SECRET not in output and USERNAME not in output


@run_async
async def test_context_cleanup_failure_still_closes_browser(provider, account, monkeypatch, capsys):
	page = Page([profile_batch(True)])
	context, browser, _ = install_engine(monkeypatch, page)
	context.close.side_effect = RuntimeError(SECRET)
	assert (await checkin.browser_check_in(account, provider, 'Example account'))[0] is True
	browser.close.assert_awaited_once()
	assert SECRET not in capsys.readouterr().out


@run_async
async def test_login_stage_requires_login_api_receipt_not_user_info(provider, account, monkeypatch):
	# Regression: the site no longer fires GET /api/user/self on login, so a user-info
	# response alone must not be treated as the login receipt.
	page = Page([profile_batch(True)])
	page.login_responses = [Response('/api/user/self', user_payload(), 'GET')]
	install_engine(monkeypatch, page)
	assert await checkin.browser_check_in(account, provider, 'Example account') == (False, None, None)
	assert page.gotos == [DOMAIN + '/sign-in']
	assert page.checkin_clicks == 0


@run_async
async def test_login_receipt_without_profile_proof_is_not_success(provider, account, monkeypatch):
	page = Page([])
	install_engine(monkeypatch, page)
	assert await checkin.browser_check_in(account, provider, 'Example account') == (False, None, None)


@run_async
async def test_startup_failure_is_safe(provider, account, monkeypatch, capsys):
	_, _, chromium = install_engine(monkeypatch, Page())
	chromium.launch.side_effect = RuntimeError(SECRET)
	assert await checkin.browser_check_in(account, provider, 'Example account') == (False, None, None)
	assert SECRET not in capsys.readouterr().out


@pytest.mark.parametrize(
	'field,value',
	[
		('checkin_mode', 'legacy'),
		('sign_in_path', '/api/user/sign_in'),
		('checkin_page', '//other.example/profile'),
		('checkin_timezone', 'Not/AZone'),
	],
)
@run_async
async def test_invalid_or_legacy_provider_is_not_used_for_new_browser_flow(provider, account, field, value):
	setattr(provider, field, value)
	assert await checkin.browser_check_in(account, provider, 'Example account') == (False, None, None)


def test_today_uses_provider_timezone(provider, monkeypatch):
	seen = []

	class Clock:
		@classmethod
		def now(cls, timezone):
			seen.append(timezone.key)
			return RealDatetime(2026, 11, 30, 0, 1, tzinfo=timezone)

	monkeypatch.setattr(checkin, 'datetime', Clock)
	assert _REAL_TODAY(provider) == TODAY
	assert seen == ['Asia/Shanghai']


@pytest.mark.parametrize(
	'header,expected',
	[
		('Sun, 29 Nov 2026 15:59:59 GMT', '2026-11-29'),
		('Sun, 29 Nov 2026 16:00:00 GMT', TODAY),
		('Mon, 30 Nov 2026 16:00:00 GMT', '2026-12-01'),
	],
)
def test_response_date_converts_http_utc_to_business_timezone(provider, header, expected):
	response = Response('/api/user/checkin', stats_payload())
	response.headers['date'] = header
	assert checkin._response_date(response, provider) == expected


@pytest.mark.parametrize('header', [None, '', 'invalid-date', 'Mon, 30 Nov 2026 16:00:00'])
def test_missing_or_invalid_http_date_uses_clock_at_verification(provider, monkeypatch, header):
	calls = []

	def clock(config):
		calls.append(config.checkin_timezone)
		return '2026-12-01'

	monkeypatch.setattr(checkin, '_today', clock)
	response = Response('/api/user/checkin', stats_payload())
	response.headers['date'] = header
	assert checkin._response_date(response, provider) == '2026-12-01'
	assert calls == ['Asia/Shanghai']


@run_async
async def test_new_response_day_does_not_accept_yesterdays_cached_clock(provider):
	batch = profile_batch(True)
	batch[1].headers['date'] = 'Mon, 30 Nov 2026 16:00:01 GMT'
	page = Page([batch])
	assert await checkin.check_in_page(page, provider, 'Example account') == (False, None, None)
	assert page.checkin_clicks == 0


@run_async
async def test_post_business_day_can_advance_after_initial_get(provider, monkeypatch):
	monkeypatch.setattr(checkin, '_today', lambda config: '2026-11-29')
	initial = profile_batch()
	initial[1].headers['date'] = 'Sun, 29 Nov 2026 15:59:59 GMT'
	final = profile_batch(True, quota=62500000)
	final[1].headers['date'] = 'Sun, 29 Nov 2026 16:00:02 GMT'
	post = Response('/api/user/checkin', receipt_payload(), 'POST')
	post.headers['date'] = 'Sun, 29 Nov 2026 16:00:01 GMT'
	page = Page([initial, final], post)
	success, _, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True and after['checkin_date'] == TODAY and after['reward'] == 25


@run_async
async def test_previous_day_receipt_is_not_reported_as_next_day_success(provider):
	initial = profile_batch()
	initial[1].headers['date'] = 'Sun, 29 Nov 2026 15:59:58 GMT'
	final = profile_batch(True)
	final[1].headers['date'] = 'Sun, 29 Nov 2026 16:00:01 GMT'
	post = Response('/api/user/checkin', receipt_payload(date='2026-11-29'), 'POST')
	post.headers['date'] = 'Sun, 29 Nov 2026 15:59:59 GMT'
	page = Page([initial, final], post)
	assert await checkin.check_in_page(page, provider, 'Example account') == (False, None, None)
	assert page.checkin_clicks == 1 and len(page.gotos) >= 2


@run_async
async def test_unknown_post_recovery_uses_fresh_get_business_day(provider, monkeypatch):
	monkeypatch.setattr(checkin, '_today', lambda config: '2026-11-29')
	initial = profile_batch()
	initial[1].headers['date'] = 'Sun, 29 Nov 2026 15:59:59 GMT'
	final = profile_batch(True)
	final[1].headers['date'] = 'Sun, 29 Nov 2026 16:00:01 GMT'
	page = Page([initial, final])
	success, _, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True and after['checkin_date'] == TODAY and after['reward'] == 0
	assert page.checkin_clicks == 1


@run_async
async def test_missing_dates_recalculate_clock_after_post(provider, monkeypatch):
	business_days = iter([TODAY, '2026-12-01', '2026-12-01'])
	monkeypatch.setattr(checkin, '_today', lambda config: next(business_days))
	final = profile_batch(True, stats=stats_payload(True, date='2026-12-01'))
	post = Response('/api/user/checkin', receipt_payload(date='2026-12-01'), 'POST')
	page = Page([profile_batch(), final], post)
	success, _, after = await checkin.check_in_page(page, provider, 'Example account')
	assert success is True and after['checkin_date'] == '2026-12-01'


@run_async
async def test_initial_profile_timeout_is_retried_before_any_click(provider):
	page = Page([TimeoutError(SECRET), profile_batch(True)])
	success, _, _ = await checkin.check_in_page(page, provider, 'Synthetic')
	assert success is True and page.checkin_clicks == 0 and len(page.gotos) == 2


@pytest.mark.parametrize('transient', ['timeout', '503', 'stale'])
@run_async
async def test_post_verification_transient_read_does_not_abort_retry_loop(provider, transient):
	read = profile_batch()
	if transient == 'timeout':
		read = checkin.PlaywrightTimeoutError(SECRET)
	elif transient == '503':
		read[0].status = 503
	page = Page([profile_batch(), read, profile_batch(True)], Response('/api/user/checkin', receipt_payload(), 'POST'))
	success, _, after = await checkin.check_in_page(page, provider, 'Synthetic')
	assert success is True and after['reward'] == 25
	assert page.checkin_clicks == 1 and len(page.gotos) == 3


@pytest.mark.parametrize('status', [401, 403, 429])
@run_async
async def test_post_profile_auth_or_rate_limit_is_not_retried(provider, status, capsys):
	read = profile_batch(True)
	read[0].status = status
	page = Page([profile_batch(), read, profile_batch(True)], Response('/api/user/checkin', receipt_payload(), 'POST'))
	assert (await checkin.check_in_page(page, provider, 'Synthetic'))[0] is False
	assert page.checkin_clicks == 1 and len(page.gotos) == 2
	assert f'HTTP {status}' in capsys.readouterr().out


@run_async
async def test_stale_record_exhaustion_is_bounded_and_not_success(provider, capsys):
	page = Page(
		[profile_batch()] * (1 + checkin._VERIFY_ATTEMPTS), Response('/api/user/checkin', receipt_payload(), 'POST')
	)
	assert (await checkin.check_in_page(page, provider, 'Synthetic'))[0] is False
	assert page.checkin_clicks == 1 and len(page.gotos) == 1 + checkin._VERIFY_ATTEMPTS
	assert 'today record not visible' in capsys.readouterr().out


@run_async
async def test_timeout_exhaustion_does_not_leak_exception_or_click_again(provider, capsys):
	page = Page(
		[profile_batch()] + [TimeoutError(SECRET)] * checkin._VERIFY_ATTEMPTS,
		Response('/api/user/checkin', receipt_payload(), 'POST'),
	)
	assert (await checkin.check_in_page(page, provider, 'Synthetic'))[0] is False
	assert page.checkin_clicks == 1 and len(page.gotos) == 1 + checkin._VERIFY_ATTEMPTS
	output = capsys.readouterr().out
	assert 'read timeout' in output and SECRET not in output


@run_async
async def test_route_only_changes_same_origin_api_get_and_preserves_auth(provider):
	page = Page()
	await checkin._fresh_api_reads(page, provider)
	pattern, handler = page.route.call_args.args
	assert pattern == '**/*'
	for url, method, changed in [
		(DOMAIN + '/api/user/checkin', 'GET', True),
		(DOMAIN + '/api/user/self', 'GET', True),
		(DOMAIN + '/api/user/checkin', 'POST', False),
		('https://other.example/api/user/self', 'GET', False),
		(DOMAIN + '/api/user/selfish', 'GET', False),
	]:
		headers = {'authorization': 'synthetic-only', 'accept': 'application/json'}
		route = SimpleNamespace(request=SimpleNamespace(url=url, method=method, headers=headers), continue_=AsyncMock())
		await handler(route)
		if changed:
			route.continue_.assert_awaited_once_with(
				headers={**headers, 'cache-control': 'no-cache', 'pragma': 'no-cache'}
			)
		else:
			route.continue_.assert_awaited_once_with()
		assert headers == {'authorization': 'synthetic-only', 'accept': 'application/json'}


@run_async
async def test_login_429_returns_sanitized_origin_block_marker(provider, account, monkeypatch):
	page = Page()
	page.login_responses[0].status = 429
	install_engine(monkeypatch, page)
	success, _, after = await checkin.browser_check_in(account, provider, 'Synthetic')
	assert success is False and after['failure_reason'] == 'origin_blocked'
	assert page.login_clicks == 1 and page.checkin_clicks == 0


@pytest.mark.parametrize('endpoint', [0, 1])
@run_async
async def test_200_profile_body_timeout_is_retried(provider, endpoint):
	read = profile_batch(True)
	read[endpoint].payload = checkin.PlaywrightTimeoutError(SECRET)
	page = Page([profile_batch(), read, profile_batch(True)], Response('/api/user/checkin', receipt_payload(), 'POST'))
	success, _, _ = await checkin.check_in_page(page, provider, 'Synthetic')
	assert success is True and page.checkin_clicks == 1 and len(page.gotos) == 3


@run_async
async def test_first_matching_error_response_cannot_be_overwritten_by_success(provider):
	read = profile_batch(True)
	read.insert(0, Response('/api/user/self', user_payload(), status=401))
	page = Page([read])
	assert (await checkin.check_in_page(page, provider, 'Synthetic'))[0] is False
	assert page.checkin_clicks == 0 and len(page.gotos) == 1


@run_async
async def test_unknown_post_can_recover_delayed_record_without_new_reward(provider):
	page = Page([profile_batch(), TimeoutError(SECRET), profile_batch(), profile_batch(True)])
	success, _, after = await checkin.check_in_page(page, provider, 'Synthetic')
	assert success is True and after['reward'] == 0 and after['checkin_status'] == 'already_checked_in'
	assert page.checkin_clicks == 1 and len(page.gotos) == 4


@run_async
async def test_total_verification_budget_cancels_hanging_read(provider, monkeypatch, capsys):
	page = Page([profile_batch()], Response('/api/user/checkin', receipt_payload(), 'POST'))
	original = checkin._profile_state

	async def read(*args):
		if page.checkin_clicks:
			await asyncio.Event().wait()
		return await original(*args)

	monkeypatch.setattr(checkin, '_profile_state', read)
	monkeypatch.setattr(checkin, '_VERIFY_BUDGET', 0.02)
	assert (await checkin.check_in_page(page, provider, 'Synthetic'))[0] is False
	assert page.checkin_clicks == 1
	assert 'read timeout' in capsys.readouterr().out


@pytest.mark.parametrize('status', [403, 429])
@run_async
async def test_initial_profile_block_propagates_origin_marker(provider, status):
	batch = profile_batch()
	batch[0].status = status
	page = Page([batch])
	success, _, after = await checkin.check_in_page(page, provider, 'Synthetic')
	assert success is False and after['failure_reason'] == 'origin_blocked'
	assert len(page.gotos) == 1 and page.checkin_clicks == 0


@run_async
async def test_initial_true_flag_waits_for_coherent_today_record(provider):
	read = profile_batch(True)
	read[1].payload['data']['stats']['records'] = []
	page = Page([read, profile_batch(True)])
	assert (await checkin.check_in_page(page, provider, 'Synthetic'))[0] is True
	assert page.checkin_clicks == 0 and len(page.gotos) == 2
