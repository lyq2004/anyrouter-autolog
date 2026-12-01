"""Strict validators shared by legacy and browser check-in flows."""

from datetime import date
from math import isfinite
from typing import Any, TypeGuard

QUOTA_PER_DOLLAR = 500_000


def valid_quota(value: Any, *, positive: bool = False) -> TypeGuard[int | float]:
	if isinstance(value, bool) or not isinstance(value, (int, float)):
		return False
	try:
		return isfinite(value) and (value > 0 if positive else value >= 0)
	except (OverflowError, TypeError, ValueError):
		return False


def parse_user_info(payload: Any) -> dict:
	failure = {'success': False, 'error': 'Invalid user information response'}
	if not isinstance(payload, dict) or payload.get('success') is not True:
		return failure
	data = payload.get('data')
	if not isinstance(data, dict):
		return failure
	quota, used = data.get('quota'), data.get('used_quota')
	if not valid_quota(quota) or not valid_quota(used) or not valid_quota(quota + used):
		return failure
	return {
		'success': True,
		'quota': round(quota / QUOTA_PER_DOLLAR, 2),
		'used_quota': round(used / QUOTA_PER_DOLLAR, 2),
		'remaining_quota': round(quota / QUOTA_PER_DOLLAR, 2),
		'total_quota': round((quota + used) / QUOTA_PER_DOLLAR, 2),
	}


def parse_checkin_receipt(payload: Any, expected_date: str) -> dict | None:
	if not isinstance(payload, dict) or payload.get('success') is not True:
		return None
	data = payload.get('data')
	if not isinstance(data, dict):
		return None
	checkin_date, awarded = data.get('checkin_date'), data.get('quota_awarded')
	if not isinstance(checkin_date, str) or checkin_date != expected_date:
		return None
	try:
		if date.fromisoformat(checkin_date).isoformat() != checkin_date:
			return None
	except ValueError:
		return None
	if not valid_quota(awarded, positive=True):
		return None
	return {'checkin_date': checkin_date, 'quota_awarded': awarded / QUOTA_PER_DOLLAR}


def is_checked_in_today(payload: Any, expected_date: str) -> bool:
	if not isinstance(payload, dict) or payload.get('success') is not True:
		return False
	data = payload.get('data')
	if not isinstance(data, dict) or data.get('enabled') is not True:
		return False
	stats = data.get('stats')
	if not isinstance(stats, dict) or stats.get('checked_in_today') is not True:
		return False
	records = stats.get('records')
	if not isinstance(records, list):
		return False
	return any(
		parse_checkin_receipt({'success': True, 'data': record}, expected_date) is not None for record in records
	)
