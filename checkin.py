#!/usr/bin/env python3
"""
AnyRouter.top 自动签到脚本
"""

import asyncio
import hashlib
import json
import os
import sys
from datetime import datetime
from time import monotonic
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from playwright.async_api import async_playwright

from utils.browser_checkin import browser_check_in
from utils.checkin_protocol import parse_user_info, valid_quota
from utils.config import AccountConfig, AppConfig, load_accounts_config
from utils.notify import notify

load_dotenv()

BALANCE_HASH_FILE = 'balance_hash.txt'
# Start-to-start spacing per origin; never retry blocked login submissions.
BROWSER_LOGIN_INTERVAL_SECONDS = 60.0


def load_balance_hash():
	"""加载余额hash"""
	try:
		if os.path.exists(BALANCE_HASH_FILE):
			with open(BALANCE_HASH_FILE, 'r', encoding='utf-8') as f:
				return f.read().strip()
	except Exception:  # nosec B110
		pass
	return None


def save_balance_hash(balance_hash):
	"""保存余额hash"""
	try:
		with open(BALANCE_HASH_FILE, 'w', encoding='utf-8') as f:
			f.write(balance_hash)
	except Exception as e:
		print(f'Warning: Failed to save balance hash: {e}')


def generate_balance_hash(balances):
	"""生成余额数据的hash"""
	# 将包含 quota 和 used 的结构转换为简单的 quota 值用于 hash 计算
	simple_balances = {k: v['quota'] for k, v in balances.items()} if balances else {}
	balance_json = json.dumps(simple_balances, sort_keys=True, separators=(',', ':'))
	return hashlib.sha256(balance_json.encode('utf-8')).hexdigest()[:16]


def parse_cookies(cookies_data):
	"""Parse usable legacy cookies without mutating account configuration."""
	if isinstance(cookies_data, dict):
		if not all(
			isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip() for k, v in cookies_data.items()
		):
			return {}
		return dict(cookies_data)
	if not isinstance(cookies_data, str):
		return {}
	cookies = {}
	for item in cookies_data.split(';'):
		if '=' not in item:
			continue
		name, value = item.strip().split('=', 1)
		if name.strip() and value.strip():
			cookies[name.strip()] = value.strip()
	return cookies


async def get_waf_cookies_with_playwright(account_name: str, login_url: str, required_cookies: list[str]):
	"""使用 Playwright 获取 WAF cookies（隐私模式）"""
	print(f'[PROCESSING] {account_name}: Starting browser to get WAF cookies...')

	async with async_playwright() as p:
		import tempfile

		with tempfile.TemporaryDirectory() as temp_dir:
			context = await p.chromium.launch_persistent_context(
				user_data_dir=temp_dir,
				headless=False,
				user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
				viewport={'width': 1920, 'height': 1080},
				args=[
					'--disable-blink-features=AutomationControlled',
					'--disable-dev-shm-usage',
					'--disable-web-security',
					'--disable-features=VizDisplayCompositor',
					'--no-sandbox',
				],
			)

			page = await context.new_page()

			try:
				print(f'[PROCESSING] {account_name}: Access login page to get initial cookies...')

				await page.goto(login_url, wait_until='networkidle')

				try:
					await page.wait_for_function('document.readyState === "complete"', timeout=5000)
				except Exception:
					await page.wait_for_timeout(3000)

				cookies = await page.context.cookies()

				waf_cookies = {}
				for cookie in cookies:
					cookie_name = cookie.get('name')
					cookie_value = cookie.get('value')
					if cookie_name in required_cookies and cookie_value is not None:
						waf_cookies[cookie_name] = cookie_value

				print(f'[INFO] {account_name}: Got {len(waf_cookies)} WAF cookies')

				missing_cookies = [c for c in required_cookies if c not in waf_cookies]

				if missing_cookies:
					print(f'[FAILED] {account_name}: Missing WAF cookies: {missing_cookies}')
					await context.close()
					return None

				print(f'[SUCCESS] {account_name}: Successfully got all WAF cookies')

				await context.close()

				return waf_cookies

			except Exception as e:
				print(f'[FAILED] {account_name}: Error occurred while getting WAF cookies: {e}')
				await context.close()
				return None


def get_user_info(client, headers, user_info_url: str):
	"""Return validated balances; missing data must not become a zero balance."""
	try:
		response = client.get(user_info_url, headers=headers, timeout=30)
		if response.status_code != 200:
			return {'success': False, 'error': f'User information HTTP {response.status_code}'}
		info = parse_user_info(response.json())
		if info.get('success') is True:
			info['display'] = f':money: Current balance: ${info["quota"]}, Used: ${info["used_quota"]}'
		return info
	except Exception as error:
		return {'success': False, 'error': f'User information failed ({type(error).__name__})'}


async def prepare_cookies(account_name: str, provider_config, user_cookies: dict) -> dict | None:
	"""准备请求所需的 cookies（可能包含 WAF cookies）"""
	waf_cookies = {}

	if provider_config.needs_waf_cookies():
		login_url = f'{provider_config.domain}{provider_config.login_path}'
		waf_cookies = await get_waf_cookies_with_playwright(account_name, login_url, provider_config.waf_cookie_names)
		if not waf_cookies:
			print(f'[FAILED] {account_name}: Unable to get WAF cookies')
			return None
	else:
		print(f'[INFO] {account_name}: Bypass WAF not required, using user cookies directly')

	return {**user_cookies, **waf_cookies}


def execute_check_in(client, account_name: str, provider_config, headers: dict):
	"""Validate legacy JSON protocols, never HTML success keywords."""
	sign_in_headers = {**headers, 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}
	try:
		response = client.post(
			provider_config.domain + provider_config.sign_in_path, headers=sign_in_headers, timeout=30
		)
		if response.status_code != 200:
			print(f'[FAILED] {account_name}: Check-in HTTP {response.status_code}')
			return False
		result = response.json()
	except Exception as error:
		print(f'[FAILED] {account_name}: Check-in failed ({type(error).__name__})')
		return False
	if not isinstance(result, dict):
		return False
	if 'success' in result and not isinstance(result['success'], bool):
		return False
	message = result.get('message', result.get('msg', ''))
	if not isinstance(message, str):
		return False
	if result.get('success') is True:
		return True
	already_messages = {
		'already checked in today',
		'already signed in today',
		'already checked in',
		'already signed in',
		'已经签到',
		'今日已签到',
		'已签到',
		'重复签到',
	}
	if message.strip().lower().rstrip(' .!。！') in already_messages:
		return True
	if result.get('success') is False:
		return False
	return (type(result.get('code')) in (int, float) and result['code'] == 0) or (
		type(result.get('ret')) in (int, float) and result['ret'] == 1
	)


def format_check_in_notification(detail: dict) -> str:
	"""Keep receipt-confirmed rewards separate from balance changes."""
	lines = [
		f'[CHECK-IN] {detail["name"]}',
		'  ━━━━━━━━━━━━━━━━━━━━',
		'  📍 签到前',
		f'     💵 余额: ${detail["before_quota"]:.2f}  |  📊 累计消耗: ${detail["before_used"]:.2f}',
		'  📍 签到后',
		f'     💵 余额: ${detail["after_quota"]:.2f}  |  📊 累计消耗: ${detail["after_used"]:.2f}',
		'  ━━━━━━━━━━━━━━━━━━━━',
	]
	if detail.get('checkin_status') == 'already_checked_in':
		lines.append('  ℹ️  今日签到已确认，本轮不计新增奖励')
	elif detail['check_in_reward'] > 0:
		lines.append(f'  🎁 签到获得: +${detail["check_in_reward"]:.2f}')
	else:
		lines.append('  ℹ️  操作已完成，未观察到可归因的新增签到奖励')
	if detail['usage_increase'] != 0:
		lines.append(f'  📉 期间消耗: ${detail["usage_increase"]:.2f}')
	if detail['balance_change'] != 0:
		symbol = '+' if detail['balance_change'] > 0 else ''
		lines.append(f'  📊 余额变化: {symbol}${detail["balance_change"]:.2f}')
	return '\n'.join(lines)


async def check_in_account(account: AccountConfig, account_index: int, app_config: AppConfig):
	"""为单个账号执行签到操作"""
	account_name = account.get_display_name(account_index)
	print(f'\n[PROCESSING] Starting to process {account_name}')

	provider_config = app_config.get_provider(account.provider)
	if not provider_config:
		print(f'[FAILED] {account_name}: Provider "{account.provider}" not found in configuration')
		return False, None, None

	print(f'[INFO] {account_name}: Using provider "{account.provider}"')

	if getattr(provider_config, 'checkin_mode', 'legacy') == 'browser':
		return await browser_check_in(account, provider_config, account_name)

	user_cookies = parse_cookies(account.cookies)
	if not user_cookies:
		print(f'[FAILED] {account_name}: Invalid configuration format')
		return False, None, None

	all_cookies = await prepare_cookies(account_name, provider_config, user_cookies)
	if not all_cookies:
		return False, None, None

	client = httpx.Client(http2=True, timeout=30.0)

	try:
		client.cookies.update(all_cookies)

		headers = {
			'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
			'Accept': 'application/json, text/plain, */*',
			'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
			'Accept-Encoding': 'gzip, deflate, br, zstd',
			'Referer': provider_config.domain,
			'Origin': provider_config.domain,
			'Connection': 'keep-alive',
			'Sec-Fetch-Dest': 'empty',
			'Sec-Fetch-Mode': 'cors',
			'Sec-Fetch-Site': 'same-origin',
			provider_config.api_user_key: account.api_user,
		}

		user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
		user_info_before = get_user_info(client, headers, user_info_url)
		if user_info_before and user_info_before.get('success'):
			print(user_info_before['display'])
		elif user_info_before:
			print(user_info_before.get('error', 'Unknown error'))

		if provider_config.needs_manual_check_in():
			success = execute_check_in(client, account_name, provider_config, headers)
			# 签到后再次获取用户信息，用于计算签到收益
			user_info_after = get_user_info(client, headers, user_info_url)
			return success, user_info_before, user_info_after
		else:
			user_info_after = get_user_info(client, headers, user_info_url)
			automatic_success = (
				isinstance(user_info_before, dict)
				and user_info_before.get('success') is True
				and isinstance(user_info_after, dict)
				and user_info_after.get('success') is True
			)
			if automatic_success:
				print(f'[INFO] {account_name}: Legacy automatic provider user information verified')
			else:
				print(f'[FAILED] {account_name}: Automatic provider user information verification failed')
			return automatic_success, user_info_before, user_info_after

	except Exception as e:
		print(f'[FAILED] {account_name}: Check-in process failed ({type(e).__name__})')
		return False, None, None
	finally:
		client.close()


async def main():
	"""主函数"""
	print('[SYSTEM] AnyRouter.top multi-account auto check-in script started (using Playwright)')
	print(f'[TIME] Execution time: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}')

	app_config = AppConfig.load_from_env()
	print(f'[INFO] Loaded {len(app_config.providers)} provider configuration(s)')

	accounts = load_accounts_config()
	if not accounts:
		print('[FAILED] Unable to load account configuration, program exits')
		sys.exit(1)

	print(f'[INFO] Found {len(accounts)} account configurations')

	last_balance_hash = load_balance_hash()

	success_count = 0
	total_count = len(accounts)
	notification_content = []
	current_balances = {}
	account_check_in_details = {}  # 存储每个账号的签到详情
	need_notify = False  # 是否需要发送通知
	balance_changed = False  # 余额是否有变化

	login_started: dict[str, float] = {}
	blocked_origins: set[str] = set()
	for i, account in enumerate(accounts):
		account_key = f'account_{i + 1}'
		try:
			provider = app_config.get_provider(account.provider)
			origin = None
			if provider is not None and provider.checkin_mode == 'browser':
				parts = urlsplit(provider.domain)
				origin = f'{parts.scheme.lower()}://{parts.hostname}:{parts.port or (443 if parts.scheme == "https" else 80)}'
			if origin in blocked_origins:
				print(f'[SKIPPED] {account.get_display_name(i)}: same-origin HTTP 403/429 block; no login submitted')
				success, user_info_before, user_info_after = False, None, None
			else:
				if origin is not None:
					if origin in login_started:
						delay = max(0.0, BROWSER_LOGIN_INTERVAL_SECONDS - (monotonic() - login_started[origin]))
						if delay:
							print(f'[INFO] Waiting {delay:.0f}s before next same-origin browser login')
							await asyncio.sleep(delay)
					login_started[origin] = monotonic()
				success, user_info_before, user_info_after = await check_in_account(account, i, app_config)
				if origin is not None and user_info_after and user_info_after.get('failure_reason') == 'origin_blocked':
					blocked_origins.add(origin)
			should_notify_this_account = False

			if not success:
				should_notify_this_account = True
				need_notify = True
				account_name = account.get_display_name(i)
				print(f'[NOTIFY] {account_name} failed, will send notification')

			# 存储签到前后的余额信息
			if user_info_after and user_info_after.get('success'):
				current_quota = user_info_after['quota']
				current_used = user_info_after['used_quota']
				current_balances[account_key] = {'quota': current_quota, 'used': current_used}

				# 计算签到收益
				if user_info_before and user_info_before.get('success'):
					before_quota = user_info_before['quota']
					before_used = user_info_before['used_quota']
					after_quota = user_info_after['quota']
					after_used = user_info_after['used_quota']

					# 计算总额度（余额 + 历史消耗）
					total_before = before_quota + before_used
					total_after = after_quota + after_used

					# 签到获得的额度 = 总额度增加量
					check_in_reward = total_after - total_before
					if 'checkin_status' in user_info_after:
						# A recovered/already state is not proof of a new reward from this POST.
						receipt_reward = user_info_after.get('reward')
						check_in_reward = (
							float(receipt_reward)
							if user_info_after.get('checkin_status') == 'checked_in'
							and valid_quota(receipt_reward, positive=True)
							else 0
						)

					# 本次消耗 = 历史消耗增加量
					usage_increase = after_used - before_used

					# 余额变化
					balance_change = after_quota - before_quota

					account_check_in_details[account_key] = {
						'name': account.get_display_name(i),
						'before_quota': before_quota,
						'before_used': before_used,
						'after_quota': after_quota,
						'after_used': after_used,
						'check_in_reward': check_in_reward,
						'checkin_status': user_info_after.get('checkin_status'),  # 签到获得
						'usage_increase': usage_increase,  # 本次消耗
						'balance_change': balance_change,  # 余额变化
						'success': success,
					}

			if should_notify_this_account:
				account_name = account.get_display_name(i)
				status = '[SUCCESS]' if success else '[FAIL]'
				account_result = f'{status} {account_name}'
				if user_info_after and user_info_after.get('success'):
					account_result += f'\n{user_info_after["display"]}'
				elif user_info_after:
					account_result += f'\n{user_info_after.get("error", "Unknown error")}'
				notification_content.append(account_result)

			# Late processing exceptions must not count as successful accounts.
			if success:
				success_count += 1

		except Exception as e:
			account_name = account.get_display_name(i)
			print(f'[FAILED] {account_name} processing exception ({type(e).__name__})')
			need_notify = True  # 异常也需要通知
			notification_content.append(f'[FAIL] {account_name} processing exception ({type(e).__name__})')

	# 检查余额变化
	current_balance_hash = generate_balance_hash(current_balances) if current_balances else None
	if current_balance_hash:
		if last_balance_hash is None:
			# 首次运行
			balance_changed = True
			need_notify = True
			print('[NOTIFY] First run detected, will send notification with current balances')
		elif current_balance_hash != last_balance_hash:
			# 余额有变化
			balance_changed = True
			need_notify = True
			print('[NOTIFY] Balance changes detected, will send notification')
		else:
			print('[INFO] No balance changes detected')

	# 为有余额变化的情况添加所有成功账号到通知内容
	if balance_changed:
		for i, account in enumerate(accounts):
			account_key = f'account_{i + 1}'
			if account_key in account_check_in_details:
				detail = account_check_in_details[account_key]
				account_name = detail['name']

				# 使用格式化函数生成通知消息
				account_result = format_check_in_notification(detail)

				# 检查是否已经在通知内容中（避免重复）
				if not any(account_name in item for item in notification_content):
					notification_content.append(account_result)

	# 保存当前余额hash
	if current_balance_hash:
		save_balance_hash(current_balance_hash)

	if need_notify and notification_content:
		# 构建通知内容
		summary = [
			'[STATS] Check-in result statistics:',
			f'[SUCCESS] Success: {success_count}/{total_count}',
			f'[FAIL] Failed: {total_count - success_count}/{total_count}',
		]

		if success_count == total_count:
			summary.append('[SUCCESS] All accounts check-in successful!')
		elif success_count > 0:
			summary.append('[WARN] Some accounts check-in successful')
		else:
			summary.append('[ERROR] All accounts check-in failed')

		time_info = f'[TIME] Execution time: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'

		notify_content = '\n\n'.join([time_info, '\n'.join(notification_content), '\n'.join(summary)])

		print(notify_content)
		notify.push_message('AnyRouter Check-in Alert', notify_content, msg_type='text')
		print('[NOTIFY] Notification sent due to failures or balance changes')
	else:
		print('[INFO] All accounts successful and no balance changes detected, notification skipped')

	# 设置退出码
	sys.exit(0 if success_count == total_count else 1)


def run_main():
	"""运行主函数的包装函数"""
	try:
		asyncio.run(main())
	except KeyboardInterrupt:
		print('\n[WARNING] Program interrupted by user')
		sys.exit(1)
	except Exception as e:
		print(f'\n[FAILED] Program execution failed ({type(e).__name__})')
		sys.exit(1)


if __name__ == '__main__':
	run_main()
