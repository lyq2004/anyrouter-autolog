#!/usr/bin/env python3
"""
配置管理模块
"""

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Literal


@dataclass
class ProviderConfig:
	"""Provider 配置"""

	name: str
	domain: str
	login_path: str = '/login'
	sign_in_path: str | None = '/api/user/sign_in'
	user_info_path: str = '/api/user/self'
	api_user_key: str = 'new-api-user'
	bypass_method: Literal['waf_cookies'] | None = None
	waf_cookie_names: List[str] | None = None
	checkin_mode: Literal['legacy', 'browser'] = 'legacy'
	checkin_page: str = '/profile'
	checkin_timezone: str = 'Asia/Shanghai'
	login_api_path: str = '/api/user/login'

	def __post_init__(self):
		if self.checkin_mode not in ('legacy', 'browser'):
			raise ValueError('checkin_mode must be legacy or browser')
		if not isinstance(self.checkin_page, str) or not self.checkin_page.strip():
			raise ValueError('checkin_page must be a non-empty string')
		if not isinstance(self.login_api_path, str) or not self.login_api_path.strip():
			raise ValueError('login_api_path must be a non-empty string')
		if not isinstance(self.checkin_timezone, str) or not self.checkin_timezone.strip():
			raise ValueError('checkin_timezone must be a non-empty string')

		required_waf_cookies = set()
		if self.waf_cookie_names and isinstance(self.waf_cookie_names, List):
			for item in self.waf_cookie_names:
				name = '' if not item or not isinstance(item, str) else item.strip()
				if not name:
					print('[WARNING] Found invalid WAF cookie name, ignoring entry')
					continue

				required_waf_cookies.add(name)

		if not required_waf_cookies:
			self.bypass_method = None

		self.waf_cookie_names = sorted(required_waf_cookies)

	@classmethod
	def from_dict(cls, name: str, data: dict) -> 'ProviderConfig':
		"""从字典创建 ProviderConfig

		配置格式:
		- 基础: {"domain": "https://example.com"}
		- 完整: {"domain": "https://example.com", "login_path": "/login", "api_user_key": "x-api-user", "bypass_method": "waf_cookies", ...}
		"""
		if not isinstance(name, str) or not name.strip():
			raise ValueError('provider name must be a non-empty string')
		if not isinstance(data, dict):
			raise ValueError('provider configuration must be an object')
		if not isinstance(data.get('domain'), str) or not data['domain'].strip():
			raise ValueError('provider domain must be a non-empty string')

		return cls(
			name=name.strip(),
			domain=data['domain'],
			login_path=data.get('login_path', '/login'),
			sign_in_path=data.get('sign_in_path', '/api/user/sign_in'),
			user_info_path=data.get('user_info_path', '/api/user/self'),
			login_api_path=data.get('login_api_path', '/api/user/login'),
			api_user_key=data.get('api_user_key', 'new-api-user'),
			bypass_method=data.get('bypass_method'),
			waf_cookie_names=data.get('waf_cookie_names'),
			checkin_mode=data.get('checkin_mode', 'legacy'),
			checkin_page=data.get('checkin_page', '/profile'),
			checkin_timezone=data.get('checkin_timezone', 'Asia/Shanghai'),
		)

	def needs_waf_cookies(self) -> bool:
		"""判断是否需要获取 WAF cookies"""
		return self.bypass_method == 'waf_cookies'

	def needs_manual_check_in(self) -> bool:
		"""判断是否需要手动调用签到接口"""
		return self.sign_in_path is not None


@dataclass
class AppConfig:
	"""应用配置"""

	providers: Dict[str, ProviderConfig]

	@classmethod
	def load_from_env(cls) -> 'AppConfig':
		"""从环境变量加载配置"""
		providers = {
			'anyrouter': ProviderConfig(
				name='anyrouter',
				domain='https://anyrouter.top',
				login_path='/sign-in',
				sign_in_path='/api/user/checkin',
				user_info_path='/api/user/self',
				login_api_path='/api/user/login',
				api_user_key='new-api-user',
				bypass_method=None,
				checkin_mode='browser',
				checkin_page='/profile',
			),
			'agentrouter': ProviderConfig(
				name='agentrouter',
				domain='https://agentrouter.org',
				login_path='/login',
				sign_in_path=None,  # 无需签到接口，查询用户信息时自动完成签到
				user_info_path='/api/user/self',
				api_user_key='new-api-user',
				bypass_method='waf_cookies',
				waf_cookie_names=['acw_tc'],
			),
		}

		# 尝试从环境变量加载自定义 providers
		providers_str = os.getenv('PROVIDERS')
		if providers_str:
			try:
				providers_data = json.loads(providers_str)

				if not isinstance(providers_data, dict):
					print('[WARNING] PROVIDERS must be a JSON object, ignoring custom providers')
					return cls(providers=providers)

				# 内置 provider 按字段合并，未知 provider 保留 legacy 默认值。
				loaded = 0
				for name, provider_data in providers_data.items():
					try:
						if not isinstance(name, str) or not name.strip() or not isinstance(provider_data, dict):
							raise ValueError('invalid provider configuration')
						provider_name = name.strip()
						base = asdict(providers[provider_name]) if provider_name in providers else {}
						providers[provider_name] = ProviderConfig.from_dict(provider_name, {**base, **provider_data})
						loaded += 1
					except (TypeError, ValueError, KeyError):
						print('[WARNING] Invalid custom provider configuration, skipping entry')
						continue

				print(f'[INFO] Loaded {loaded} custom provider(s) from PROVIDERS environment variable')
			except json.JSONDecodeError:
				print('[WARNING] Failed to parse PROVIDERS environment variable, using default configuration only')
			except (TypeError, ValueError):
				print('[WARNING] Error loading PROVIDERS, using default configuration only')

		return cls(providers=providers)

	def get_provider(self, name: str) -> ProviderConfig | None:
		"""获取指定 provider 配置

		支持以下格式匹配:
		- 精确名称: "anyrouter", "agentrouter"
		- 域名格式: "anyrouter.top", "agentrouter.org"
		- 完整URL: "https://anyrouter.top"
		"""
		if not isinstance(name, str) or not name.strip():
			return None
		name = name.strip()

		# 1. 精确匹配
		provider = self.providers.get(name)
		if provider:
			return provider

		# 2. 域名/URL 模糊匹配
		normalized = name.lower().strip()
		# 移除协议前缀
		for prefix in ('https://', 'http://'):
			if normalized.startswith(prefix):
				normalized = normalized[len(prefix) :]
				break
		# 移除尾部斜杠
		normalized = normalized.rstrip('/')

		for provider in self.providers.values():
			domain = provider.domain.lower()
			for prefix in ('https://', 'http://'):
				if domain.startswith(prefix):
					domain = domain[len(prefix) :]
					break
			domain = domain.rstrip('/')
			if domain == normalized:
				return provider

		return None


@dataclass
class AccountConfig:
	"""账号配置"""

	cookies: dict | str | None = field(default=None, repr=False)
	api_user: str | None = None
	provider: str = 'anyrouter'
	name: str | None = None
	username: str | None = field(default=None, repr=False)
	password: str | None = field(default=None, repr=False)

	@classmethod
	def from_dict(cls, data: dict, index: int) -> 'AccountConfig':
		"""加载完整用户名密码，或兼容旧 cookies + api_user 配置；错误不包含配置原值。"""
		if not isinstance(data, dict):
			raise ValueError('account configuration must be an object')

		provider = data.get('provider', 'anyrouter')
		name = data.get('name', f'Account {index + 1}')
		if not isinstance(provider, str) or not provider.strip():
			raise ValueError('provider must be a non-empty string')
		if not isinstance(name, str) or not name.strip():
			raise ValueError('name must be a non-empty string')

		password_mode = 'username' in data or 'password' in data
		username = data.get('username')
		password = data.get('password')
		if password_mode:
			if not isinstance(username, str) or not username.strip():
				raise ValueError('username must be a non-empty string')
			if not isinstance(password, str) or not password.strip():
				raise ValueError('password must be a non-empty string')

		cookies = data.get('cookies')
		if cookies is not None and not isinstance(cookies, (dict, str)):
			raise ValueError('cookies must be an object or a string')
		if not password_mode and cookies is None:
			raise ValueError('provide username and password, or cookies and api_user')

		api_user = data.get('api_user')
		if isinstance(api_user, int) and not isinstance(api_user, bool):
			api_user = str(api_user)
		elif api_user is not None and (not isinstance(api_user, str) or not api_user.strip()):
			raise ValueError('api_user must be a non-empty string or an integer')
		if not password_mode and api_user is None:
			raise ValueError('provide username and password, or cookies and api_user')

		return cls(
			cookies=cookies,
			api_user=api_user,
			provider=provider.strip(),
			name=name,
			username=username,
			password=password,
		)

	def get_display_name(self, index: int) -> str:
		"""获取显示名称"""
		return self.name if self.name else f'Account {index + 1}'


def load_accounts_config() -> list[AccountConfig] | None:
	"""从环境变量加载账号配置"""
	accounts_str = os.getenv('ANYROUTER_ACCOUNTS')
	if not accounts_str:
		print('ERROR: ANYROUTER_ACCOUNTS environment variable not found')
		return None

	try:
		accounts_data = json.loads(accounts_str)

		if not isinstance(accounts_data, list):
			print('ERROR: Account configuration must use array format [{}]')
			return None

		accounts = []
		for i, account_dict in enumerate(accounts_data):
			if not isinstance(account_dict, dict):
				print(f'ERROR: Account {i + 1} configuration format is incorrect')
				return None

			try:
				accounts.append(AccountConfig.from_dict(account_dict, i))
			except (TypeError, ValueError, KeyError) as error:
				print(f'ERROR: Account {i + 1} configuration is invalid: {error}')
				return None

		return accounts
	except (json.JSONDecodeError, TypeError, ValueError):
		print('ERROR: Account configuration format is incorrect')
		return None
