"""易支付（YiPay）网关客户端。

支持常见的 ``mapi.php`` 创建收款与 ``api.php?act=order`` 查询订单两种接口。
HTTP 通过可注入的 ``http_get`` 进行，便于测试；默认使用 aiohttp。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

from .config import PAY_TYPE_AUTO, PaymentConfig
from .constants import parse_pay_type
from .models import Order

HttpGetter = Callable[[str, float], Awaitable[Mapping[str, Any]]]
HttpPoster = Callable[[str, Mapping[str, Any], float], Awaitable[Mapping[str, Any]]]


class PaymentError(Exception):
    """支付网关调用失败。"""


@dataclass
class CreatePaymentResult:
    ok: bool
    qr_url: str = ""
    message: str = ""
    raw: dict | None = None


@dataclass
class PaymentStatusResult:
    paid: bool = False
    trade_no: str = ""
    message: str = ""
    raw: dict | None = None


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _parse_json_response(text: str) -> dict:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise PaymentError(f"支付网关返回非 JSON 内容：{text[:120]}") from exc
    if not isinstance(data, dict):
        raise PaymentError(f"支付网关返回格式异常：{text[:120]}")
    return data


class YiPayClient:
    def __init__(
        self,
        cfg: PaymentConfig,
        http_get: HttpGetter | None = None,
        http_post: HttpPoster | None = None,
    ) -> None:
        self.cfg = cfg
        self._http_get = http_get
        self._http_post = http_post
        self._create_url_override: str | None = None
        self._query_url_override: str | None = None

    # ------------------------------------------------------------------
    # 地址（可被回调中转的正向代理覆盖）
    # ------------------------------------------------------------------
    def set_url_overrides(
        self, create_url: str | None = None, query_url: str | None = None
    ) -> None:
        """把创建/查询接口指向中转服务（本地或公网地址）。"""
        if create_url:
            self._create_url_override = create_url
        if query_url:
            self._query_url_override = query_url

    def create_url(self) -> str:
        return self._create_url_override or self.cfg.create_url()

    def query_url(self) -> str:
        return self._query_url_override or self.cfg.query_url()

    # ------------------------------------------------------------------
    # 签名
    # ------------------------------------------------------------------
    def _sign(self, params: Mapping[str, Any]) -> str:
        items = [
            (str(k), "" if v is None else str(v))
            for k, v in params.items()
            if str(k) not in ("sign", "sign_type") and v is not None and str(v) != ""
        ]
        items.sort(key=lambda kv: kv[0])
        if self.cfg.sign_urlencode:
            query = urllib.parse.urlencode(items)
        else:
            query = "&".join(f"{k}={v}" for k, v in items)
        return _md5(query + self.cfg.key)

    def verify_sign(self, params: Mapping[str, Any]) -> bool:
        """校验网关回调（异步通知）的 MD5 签名。"""
        sign = str(params.get("sign") or "").strip().lower()
        if not sign or not self.cfg.key:
            return False
        return hmac.compare_digest(self._sign(params), sign)

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    async def _get_json(self, url: str, timeout: float) -> dict:
        if self._http_get is not None:
            data = await self._http_get(url, timeout)
            return data if isinstance(data, dict) else {"_raw": data}
        return await self._aiohttp_get_json(url, timeout)

    async def _aiohttp_get_json(self, url: str, timeout: float) -> dict:
        try:
            import aiohttp
        except ImportError as exc:  # pragma: no cover - 依赖缺失
            raise PaymentError("未安装 aiohttp，无法调用支付网关") from exc
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=timeout)
                ) as resp:
                    text = await resp.text()
        except Exception as exc:  # noqa: BLE001
            raise PaymentError(f"请求支付网关失败：{exc}") from exc
        return _parse_json_response(text)

    async def _post_json(self, url: str, data: Mapping[str, Any], timeout: float) -> dict:
        if self._http_post is not None:
            result = await self._http_post(url, data, timeout)
            return result if isinstance(result, dict) else {"_raw": result}
        try:
            import aiohttp
        except ImportError as exc:  # pragma: no cover - 依赖缺失
            raise PaymentError("未安装 aiohttp，无法调用支付网关") from exc
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url,
                    data=dict(data),
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    text = await resp.text()
        except Exception as exc:  # noqa: BLE001
            raise PaymentError(f"请求支付网关失败：{exc}") from exc
        return _parse_json_response(text)

    @staticmethod
    def _build_url(base: str, params: Mapping[str, Any]) -> str:
        cleaned = {str(k): str(v) for k, v in params.items() if v is not None and str(v) != ""}
        query = urllib.parse.urlencode(cleaned)
        return f"{base}?{query}" if query else base

    # ------------------------------------------------------------------
    # 创建收款
    # ------------------------------------------------------------------
    def _create_params(
        self,
        order: Order,
        shop_name: str,
        pay_type: str | None = None,
        notify_url: str | None = None,
        return_url: str | None = None,
    ) -> dict:
        name = f"{shop_name}-{order.order_id}"[:64]
        method = str(pay_type or self.cfg.pay_type or PAY_TYPE_AUTO).strip()
        parsed = parse_pay_type(method)
        if parsed:
            method = parsed
        params = {
            "pid": self.cfg.pid,
            "out_trade_no": order.order_id,
            "money": f"{order.total:.2f}",
            "name": name,
            "notify_url": self.cfg.notify_url if notify_url is None else notify_url,
            "return_url": self.cfg.return_url if return_url is None else return_url,
            "param": f"sam|{order.order_id}",
        }
        # auto（不限）时不传 type：网关会跳转收银台，让买家自选支付方式。
        if method and method != PAY_TYPE_AUTO:
            params["type"] = method
        return {k: v for k, v in params.items() if v not in (None, "")}

    async def create_payment(
        self,
        order: Order,
        shop_name: str = "山姆代购",
        pay_type: str | None = None,
        notify_url: str | None = None,
        return_url: str | None = None,
    ) -> CreatePaymentResult:
        if not self.cfg.configured:
            return CreatePaymentResult(ok=False, message="未配置易支付网关（gateway/pid/key）")
        params = self._create_params(order, shop_name, pay_type, notify_url, return_url)
        params["sign"] = self._sign(params)
        params["sign_type"] = self.cfg.sign_type
        if self.cfg.api_token:
            # 令牌只用于中转鉴权，不参与签名
            params["token"] = self.cfg.api_token
        url = self._build_url(self.cfg.create_url(), params)
        try:
            data = await self._get_json(url, self.cfg.create_timeout)
        except PaymentError as exc:
            return CreatePaymentResult(ok=False, message=str(exc))

        qr_url = self._extract_qr_url(data)
        code = data.get("code")
        ok_codes = {1, "1"}
        if qr_url:
            return CreatePaymentResult(ok=True, qr_url=qr_url, raw=data)
        if code not in ok_codes and qr_url is None:
            msg = str(data.get("msg") or data.get("message") or "未知错误")
            return CreatePaymentResult(ok=False, message=f"生成收款码失败：{msg}", raw=data)
        return CreatePaymentResult(ok=False, message="生成收款码失败：网关未返回二维码地址", raw=data)

    @staticmethod
    def _extract_qr_url(data: Mapping[str, Any]) -> str:
        for key in ("qrcode", "payurl", "code_url", "qr", "url"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    # ------------------------------------------------------------------
    # 查询支付状态
    # ------------------------------------------------------------------
    def _query_params(self, order: Order) -> dict:
        params: dict[str, Any] = {
            "pid": self.cfg.pid,
            "out_trade_no": order.order_id,
        }
        if self.cfg.query_act:
            params["act"] = self.cfg.query_act
        if self.cfg.query_auth == "key":
            params["key"] = self.cfg.key
        else:
            params["sign"] = self._sign(params)
            params["sign_type"] = self.cfg.sign_type
        if self.cfg.api_token:
            # 令牌只用于中转鉴权，不参与签名
            params["token"] = self.cfg.api_token
        return params

    # ------------------------------------------------------------------
    # 正向转发：由本机中转服务调用，密钥不离开本机
    # ------------------------------------------------------------------
    def sign_forwarded(self, params: Mapping[str, Any]) -> dict:
        """给中转过来的业务参数补上 pid 与签名（不带密钥）。"""
        clean = {
            str(k): v
            for k, v in params.items()
            if str(k) not in ("sign", "sign_type", "key") and v is not None and str(v) != ""
        }
        clean["pid"] = self.cfg.pid
        clean["sign"] = self._sign(clean)
        clean["sign_type"] = self.cfg.sign_type
        return clean

    async def forward_create(self, params: Mapping[str, Any]) -> dict:
        """中转收到创建收款请求后：签名并 POST 到网关。"""
        if not self.cfg.configured:
            return {"code": -1, "msg": "未配置易支付网关（gateway/pid/key）"}
        data = self.sign_forwarded(params)
        try:
            return await self._post_json(self.cfg.create_url(), data, self.cfg.create_timeout)
        except PaymentError as exc:
            return {"code": -1, "msg": str(exc)}

    async def forward_query(self, params: Mapping[str, Any]) -> dict:
        """中转收到查单请求后：按配置的鉴权方式签名并查询。"""
        if not self.cfg.configured:
            return {"code": -1, "msg": "未配置易支付网关"}
        data = dict(params)
        data.pop("sign", None)
        data.pop("sign_type", None)
        data["pid"] = self.cfg.pid
        if self.cfg.query_act:
            data["act"] = self.cfg.query_act
        if self.cfg.query_auth == "key":
            data["key"] = self.cfg.key
            try:
                url = self._build_url(self.cfg.query_url(), data)
                return await self._get_json(url, self.cfg.query_timeout)
            except PaymentError as exc:
                return {"code": -1, "msg": str(exc)}
        data["sign"] = self._sign(data)
        data["sign_type"] = self.cfg.sign_type
        try:
            url = self._build_url(self.cfg.query_url(), data)
            return await self._get_json(url, self.cfg.query_timeout)
        except PaymentError as exc:
            return {"code": -1, "msg": str(exc)}

    async def query_payment(self, order: Order) -> PaymentStatusResult:
        if not self.cfg.configured:
            return PaymentStatusResult(paid=False, message="未配置易支付网关")
        url = self._build_url(self.cfg.query_url(), self._query_params(order))
        try:
            data = await self._get_json(url, self.cfg.query_timeout)
        except PaymentError as exc:
            return PaymentStatusResult(paid=False, message=str(exc))

        code = data.get("code")
        if code is not None and code not in (1, "1", 0, "0", 200, "200"):
            msg = str(data.get("msg") or data.get("message") or "查询失败")
            return PaymentStatusResult(paid=False, message=f"查询订单失败：{msg}", raw=data)

        paid = self._is_paid(data)
        trade_no = str(data.get("trade_no") or data.get("trade_no_") or "")
        if paid:
            return PaymentStatusResult(paid=True, trade_no=trade_no, raw=data)
        return PaymentStatusResult(paid=False, trade_no=trade_no, raw=data)

    def _is_paid(self, data: Mapping[str, Any]) -> bool:
        trade_status = str(data.get("trade_status") or "").strip().upper()
        if trade_status and trade_status in self.cfg.paid_trade_status:
            return True
        status = data.get("status")
        if status is not None:
            try:
                if int(status) in self.cfg.paid_status_values:
                    return True
            except (TypeError, ValueError):
                pass
            if str(status).strip().upper() in self.cfg.paid_trade_status:
                return True
        if data.get("paid") is True:
            return True
        return False
