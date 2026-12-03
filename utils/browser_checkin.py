"""Visible-browser check-in, with server receipts rather than login-only success."""

import asyncio
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from utils.checkin_protocol import is_checked_in_today, parse_checkin_receipt, parse_user_info

CheckinResult = tuple[bool, dict | None, dict | None]
_REQUEST_TIMEOUT = 30000
_NAVIGATION_TIMEOUT = 60000
# The check-in record can lag the POST receipt; re-read read-only instead of
# failing a genuinely successful check-in, and never click again.
_VERIFY_ATTEMPTS = 6
_VERIFY_DELAY = 5.0
_VERIFY_BUDGET = 90.0
_FAILURE: CheckinResult = (False, None, None)


class _ProtocolFailure(Exception):
	"""A definite, invalid HTTP or payload result; never contains server data."""


class _HttpFailure(_ProtocolFailure):
	def __init__(self, status: int):
		self.status = status


class _VerificationPending(_ProtocolFailure):
	"""Valid reads did not yet prove the receipt business day."""


def _failure_stage(stage: str, error: Exception) -> str:
	if isinstance(error, _HttpFailure):
		return f'{stage} (HTTP {error.status})'
	if isinstance(error, (TimeoutError, PlaywrightTimeoutError)):
		return f'{stage} (read timeout)'
	if isinstance(error, _VerificationPending):
		return f'{stage} (today record not visible within bounded reads)'
	return f'{stage} (invalid response or navigation)'


def _origin(url: str) -> tuple[str, str, int] | None:
	try:
		parts = urlsplit(url)
		if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
			return None
		return parts.scheme.lower(), parts.hostname.lower(), parts.port or (443 if parts.scheme == 'https' else 80)
	except (TypeError, ValueError):
		return None


def _url(provider: Any, path: str) -> str:
	domain = provider.domain
	if not isinstance(domain, str) or _origin(domain) is None:
		raise _ProtocolFailure()
	base = urlsplit(domain)
	if base.path not in ('', '/') or base.query or base.fragment:
		raise _ProtocolFailure()
	if not isinstance(path, str) or not path.startswith('/') or path.startswith('//'):
		raise _ProtocolFailure()
	parts = urlsplit(path)
	if parts.scheme or parts.netloc or parts.fragment:
		raise _ProtocolFailure()
	return domain.rstrip('/') + path


def _targets(provider: Any) -> tuple[str, str, str, str]:
	if getattr(provider, 'checkin_mode', None) != 'browser':
		raise _ProtocolFailure()
	if urlsplit(provider.sign_in_path or '').path == '/api/user/sign_in':
		raise _ProtocolFailure()
	return (
		_url(provider, provider.login_path),
		_url(provider, provider.checkin_page),
		_url(provider, provider.user_info_path),
		_url(provider, provider.sign_in_path),
	)


def _same_page(actual: str, expected: str) -> bool:
	return _origin(actual) == _origin(expected) and urlsplit(actual).path == urlsplit(expected).path


def _matches(response: Any, endpoint: str, method: str) -> bool:
	try:
		return _same_page(response.url, endpoint) and response.request.method == method
	except (AttributeError, TypeError, ValueError):
		return False


def _today(provider: Any) -> str:
	return datetime.now(ZoneInfo(provider.checkin_timezone)).date().isoformat()


def _response_date(response: Any, provider: Any) -> str:
	"""Use this response's HTTP UTC date, not a date cached before login."""
	try:
		header = response.headers.get('date')
		if isinstance(header, str) and header.rstrip().upper().endswith(' GMT'):
			instant = parsedate_to_datetime(header)
			if instant.tzinfo is not None:
				return instant.astimezone(ZoneInfo(provider.checkin_timezone)).date().isoformat()
	except (AttributeError, TypeError, ValueError, OverflowError):
		return _today(provider)
	return _today(provider)


def _failed(account_name: str, stage: str, error: Exception | None = None) -> CheckinResult:
	# Do not include exception text: Playwright call logs can contain filled credentials.
	if error is not None:
		stage = _failure_stage(stage, error)
	print(f'[FAILED] {account_name}: Browser check-in failed at {stage}')
	if isinstance(error, _HttpFailure) and error.status in (403, 429):
		return False, None, {'success': False, 'failure_reason': 'origin_blocked', 'error': f'HTTP {error.status}'}
	return _FAILURE


async def _payload(response: Any) -> Any:
	if response.status != 200:
		raise _HttpFailure(response.status)
	try:
		return await response.json()
	except (TimeoutError, PlaywrightTimeoutError):
		raise
	except Exception:
		raise _ProtocolFailure() from None


def _available(payload: Any) -> bool:
	if not isinstance(payload, dict) or payload.get('success') is not True:
		return False
	data = payload.get('data')
	if not isinstance(data, dict) or data.get('enabled') is not True:
		return False
	stats = data.get('stats')
	return (
		isinstance(stats, dict)
		and isinstance(stats.get('checked_in_today'), bool)
		and isinstance(stats.get('records'), list)
	)


async def _profile_state(page: Any, provider: Any) -> tuple[dict, dict, str]:
	_, profile_url, user_url, checkin_url = _targets(provider)
	async with (
		page.expect_response(
			lambda response: _matches(response, user_url, 'GET'), timeout=_REQUEST_TIMEOUT
		) as user_pending,
		page.expect_response(
			lambda response: _matches(response, checkin_url, 'GET'), timeout=_REQUEST_TIMEOUT
		) as stats_pending,
	):
		navigation = await page.goto(profile_url, wait_until='domcontentloaded', timeout=_NAVIGATION_TIMEOUT)
		if navigation is None or not _same_page(page.url, profile_url):
			raise _ProtocolFailure()
		if navigation.status != 200:
			raise _HttpFailure(navigation.status)
	user_response = await user_pending.value
	stats_response = await stats_pending.value
	user_info = parse_user_info(await _payload(user_response))
	stats = await _payload(stats_response)
	if user_info.get('success') is not True or not _available(stats):
		raise _ProtocolFailure()
	return user_info, stats, _response_date(stats_response, provider)


async def _fresh_api_reads(page: Any, provider: Any) -> None:
	"""Routing disables browser HTTP caching, without extracting auth credentials."""
	_, _, user_url, checkin_url = _targets(provider)

	async def route_request(route: Any) -> None:
		request = route.request
		if request.method == 'GET' and (_same_page(request.url, user_url) or _same_page(request.url, checkin_url)):
			await route.continue_(headers={**request.headers, 'cache-control': 'no-cache', 'pragma': 'no-cache'})
		else:
			await route.continue_()

	await page.route('**/*', route_request)


async def _verified_profile(
	page: Any, provider: Any, *, expected_date: str | None = None, require_today: bool = False
) -> tuple[dict, dict, str]:
	# One wall-clock budget covers sleeps, navigation, response waits and body reads.
	async with asyncio.timeout(_VERIFY_BUDGET):
		return await _profile_reads(page, provider, expected_date=expected_date, require_today=require_today)


async def _profile_reads(
	page: Any, provider: Any, *, expected_date: str | None = None, require_today: bool = False
) -> tuple[dict, dict, str]:
	"""Retry only read timeouts/5xx/stale records, never auth blocks or invalid JSON."""
	attempts = _VERIFY_ATTEMPTS if expected_date is not None or require_today else 3
	for attempt in range(attempts):
		if attempt or expected_date is not None or require_today:
			await asyncio.sleep(_VERIFY_DELAY)
		try:
			state = await _profile_state(page, provider)
		except (TimeoutError, PlaywrightTimeoutError):
			if attempt == attempts - 1:
				raise
			continue
		except _HttpFailure as error:
			if error.status not in (500, 502, 503, 504) or attempt == attempts - 1:
				raise
			continue
		date_to_prove = expected_date or state[2]
		if expected_date is not None or require_today:
			if state[2] == date_to_prove and is_checked_in_today(state[1], date_to_prove):
				return state
		elif state[1]['data']['stats']['checked_in_today'] is False or is_checked_in_today(state[1], state[2]):
			return state
	raise _VerificationPending()


def _already(info: dict, expected_date: str) -> dict:
	return {
		**info,
		'checkin_status': 'already_checked_in',
		'checkin_date': expected_date,
		'reward': 0,
	}


async def _recover_unknown(page: Any, provider: Any, account_name: str, before: dict) -> CheckinResult:
	"""Bounded read-only confirmation after uncertain submission; never click again."""
	try:
		after, stats, expected_date = await _verified_profile(page, provider, require_today=True)
		if not is_checked_in_today(stats, expected_date):
			return _failed(account_name, 'uncertain POST verification')
		print(f"[SUCCESS] {account_name}: Today's check-in verified after uncertain POST; no new reward claimed")
		return True, before, _already(after, expected_date)
	except Exception as error:
		return _failed(account_name, 'uncertain POST verification', error)


async def check_in_page(page: Any, provider: Any, account_name: str) -> CheckinResult:
	"""Check a caller-owned logged-in page; never close it or save its session."""
	try:
		before, stats, expected_date = await _verified_profile(page, provider)
		if is_checked_in_today(stats, expected_date):
			print(f"[SUCCESS] {account_name}: Today's check-in already verified")
			return True, before, _already(before, expected_date)
		if stats['data']['stats']['checked_in_today'] is not False or any(
			isinstance(record, dict) and record.get('checkin_date') == expected_date
			for record in stats['data']['stats']['records']
		):
			return _failed(account_name, 'inconsistent check-in status')
		_, _, _, checkin_url = _targets(provider)
	except Exception as error:
		return _failed(account_name, 'initial profile verification', error)

	try:
		async with page.expect_response(
			lambda response: _matches(response, checkin_url, 'POST'), timeout=_REQUEST_TIMEOUT
		) as pending:
			await page.get_by_role('button', name='立即签到', exact=True).click(timeout=_REQUEST_TIMEOUT)
		post_response = await pending.value
	except Exception:
		return await _recover_unknown(page, provider, account_name, before)

	try:
		expected_date = _response_date(post_response, provider)
		receipt = parse_checkin_receipt(await _payload(post_response), expected_date)
		if receipt is None:
			return _failed(account_name, 'check-in receipt verification')
	except Exception as error:
		return _failed(account_name, 'check-in receipt verification', error)

	try:
		after, _, _ = await _verified_profile(page, provider, expected_date=expected_date)
		after = {
			**after,
			'checkin_status': 'checked_in',
			'checkin_date': expected_date,
			'reward': receipt['quota_awarded'],
		}
		print(f"[SUCCESS] {account_name}: Check-in receipt and today's record verified")
		return True, before, after
	except Exception as error:
		return _failed(account_name, 'post-check-in profile verification', error)


async def _close(resource: Any) -> None:
	if resource is not None:
		try:
			await resource.close()
		except Exception:
			# Attempt all remaining cleanup without leaking browser exception text.
			return


async def browser_check_in(account: Any, provider: Any, account_name: str) -> CheckinResult:
	"""Log in through a fresh, visible Chromium context, then verify real check-in."""
	username = getattr(account, 'username', None)
	password = getattr(account, 'password', None)
	if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password.strip():
		return _failed(account_name, 'missing username/password configuration')

	stage = 'provider validation'
	try:
		login_url, _, _, _ = _targets(provider)
		ZoneInfo(provider.checkin_timezone)  # Validate IANA data without caching the business date.
		async with async_playwright() as playwright:
			browser = None
			context = None
			try:
				stage = 'visible browser startup'
				browser = await playwright.chromium.launch(headless=False)
				context = await browser.new_context(
					locale='zh-CN',
					timezone_id=provider.checkin_timezone,
					viewport={'width': 1280, 'height': 900},
					service_workers='block',
				)
				page = await context.new_page()
				await _fresh_api_reads(page, provider)
				stage = 'sign-in navigation'
				navigation = await page.goto(login_url, wait_until='domcontentloaded', timeout=_NAVIGATION_TIMEOUT)
				if navigation is None or not _same_page(page.url, login_url):
					raise _ProtocolFailure()
				if navigation.status != 200:
					raise _HttpFailure(navigation.status)
				stage = 'sign-in form'
				await page.locator('input[name="username"]').fill(username, timeout=_REQUEST_TIMEOUT)
				await page.locator('input[name="password"]').fill(password, timeout=_REQUEST_TIMEOUT)
				stage = 'login authentication verification'
				# The app no longer loads /api/user/self on login; only the login API
				# confirms credentials here, and the profile page proves the session.
				login_api = _url(provider, provider.login_api_path)
				async with page.expect_response(
					lambda response: _matches(response, login_api, 'POST'), timeout=_NAVIGATION_TIMEOUT
				) as pending:
					await page.locator('form button[type="submit"]').click(timeout=_REQUEST_TIMEOUT)
				login_response = await pending.value
				if login_response.status in (403, 429):
					stage = 'login rate limit or WAF block'
					raise _HttpFailure(login_response.status)
				login_payload = await _payload(login_response)
				if not isinstance(login_payload, dict) or login_payload.get('success') is not True:
					raise _ProtocolFailure()
				await page.wait_for_url(
					lambda url: _origin(str(url)) == _origin(login_url) and not _same_page(str(url), login_url),
					timeout=_NAVIGATION_TIMEOUT,
				)
				return await check_in_page(page, provider, account_name)
			finally:
				await _close(context)
				await _close(browser)
	except Exception as error:
		return _failed(account_name, stage, error)
