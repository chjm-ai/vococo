"""飞书本地拒绝的结构化回执；不改写飞书服务端的原始错误。"""
from __future__ import annotations

import json


class LarkError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.scope_receipt: dict | None = None

    def payload(self) -> dict:
        result = {'ok': False}
        if self.scope_receipt:
            result['scope_receipt'] = self.scope_receipt
        return {**result, 'error': {'code': self.code, 'message': str(self)}}


def error_info(output: str) -> dict:
    try:
        payload = json.loads(output)
        error = payload.get('error')
    except (ValueError, TypeError, AttributeError):
        return {}
    if payload.get('ok') is False and isinstance(error, dict) and isinstance(error.get('code'), str):
        return error
    return {}


SCOPE_CONFIRMATION = frozenset({'goal_scope_missing', 'goal_write_intent_unconfirmed'})


def scope_receipt(output: str) -> dict | None:
    # 宿主把短回执放在正文前面，列表正文被截断时也不丢范围证明。
    prefix = next((p for p in ('{"ok": true, "scope_receipt": ', '{"ok": false, "scope_receipt": ')
                   if output.startswith(p)), '')
    if not prefix:
        return None
    try:
        receipt, _ = json.JSONDecoder().raw_decode(output, len(prefix))
    except ValueError:
        return None
    return receipt if isinstance(receipt, dict) else None
