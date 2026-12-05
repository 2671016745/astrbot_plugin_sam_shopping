"""支付回调中转服务。

易支付类网关要求商户提供**公网可访问**的 ``notify_url``（异步通知）与
``return_url``（支付后回跳）。本机通常没有公网 IP/域名，所以这里做两件事：

1. 在本机起一个小型 HTTP 服务，接收异步通知与买家回跳；
2. 可选地用 ``cloudflared`` 快速隧道把它暴露成公网 https 地址。

路由：

- ``GET /pay/notify``  网关异步通知：验签 + 金额校验 → 标记订单已支付 → 回 ``success``
- ``GET /pay/return``  买家支付完成后的页面回跳：展示「下单成功，等待处理」
- ``GET /pay/<id>``    订单支付页（金额 + 二维码跳转），供买家在浏览器里打开
- ``GET /healthz``     健康检查

无公网地址时（``relay.tunnel`` 为 ``none`` 且未手填 ``public_base_url``）服务照常
启动，但只能本机访问——此时轮询仍然兜底。
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping

from .config import RelayConfig
from .models import ORDER_PAID, ORDER_PENDING, Order

NOTIFY_OK = "success"
"""网关文档要求：收到异步通知后返回 success。"""

_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


@dataclass
class NotifyInfo:
    order_id: str = ""
    trade_no: str = ""
    money: str = ""
    trade_status: str = ""
    raw: dict | None = None


def parse_notify(params: Mapping[str, Any]) -> NotifyInfo:
    """从网关通知参数里取出我们需要的字段。"""
    data = {str(k): ("" if v is None else str(v)) for k, v in params.items()}
    order_id = (data.get("out_trade_no") or "").strip()
    if not order_id:
        # 兼容把订单号放在 param 里的网关
        param = data.get("param") or ""
        if "|" in param:
            order_id = param.split("|", 1)[1].strip()
    return NotifyInfo(
        order_id=order_id,
        trade_no=(data.get("trade_no") or "").strip(),
        money=(data.get("money") or "").strip(),
        trade_status=(data.get("trade_status") or "").strip().upper(),
        raw=data,
    )


def money_matches(notify_money: str, order_total: Any) -> bool:
    """回调金额与订单金额是否一致（容忍 1 分钱误差）。"""
    try:
        paid = Decimal(str(notify_money))
        expected = Decimal(str(order_total))
    except (InvalidOperation, ValueError, TypeError):
        return False
    return abs(paid - expected) <= Decimal("0.01")


def evaluate_notify(
    params: Mapping[str, Any],
    *,
    verify_sign: Callable[[Mapping[str, Any]], bool],
    get_order: Callable[[str], Order | None],
) -> tuple[str, int, Order | None, str]:
    """校验异步通知并给出处理结果。

    返回 ``(响应文本, HTTP 状态码, 待标记的订单, 交易号)``。订单为 ``None`` 表示
    无需处理（签名错误、订单不存在、金额不符）。
    """
    if not verify_sign(params):
        return "fail", 403, None, ""
    info = parse_notify(params)
    order = get_order(info.order_id) if info.order_id else None
    if order is None:
        return "fail", 404, None, ""
    if not money_matches(info.money, order.total):
        return "fail", 400, None, ""
    return NOTIFY_OK, 200, order, info.trade_no


def _html_page(title: str, body: str) -> str:
    head = (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{title}</title>"
        "<style>body{font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',"
        "'Microsoft YaHei',sans-serif;background:#f5f6f8;color:#1f2329;margin:0;"
        "padding:24px;display:flex;justify-content:center}"
        ".card{background:#fff;border-radius:12px;max-width:420px;width:100%;"
        "padding:28px 24px;box-shadow:0 2px 12px rgba(0,0,0,.08);text-align:center}"
        ".ok{color:#1a7f37;font-size:22px;font-weight:600;margin:0 0 8px}"
        ".sub{color:#646a73;font-size:14px;line-height:1.7;margin:0 0 16px}"
        ".oid{color:#8f959e;font-size:12px;word-break:break-all}"
        ".amt{font-size:26px;font-weight:700;margin:12px 0 4px}"
        ".btn{display:inline-block;margin-top:16px;background:#ffd100;color:#1f2329;"
        "border-radius:8px;padding:12px 20px;text-decoration:none;font-size:15px}"
        "</style></head><body><div class=\"card\">"
    )
    return head + body + "</div></body></html>"


def build_return_page(order: Order | None, shop_name: str) -> str:
    """买家支付后回跳看到的页面。"""
    if order is None:
        return _html_page(
            "订单不存在",
            "<p class=\"ok\">未找到订单</p>"
            "<p class=\"sub\">请确认订单号，或联系管理员核对。</p>",
        )
    if order.status == ORDER_PAID:
        body = (
            "<p class=\"ok\">支付成功</p>"
            "<p class=\"sub\">下单成功，等待处理。<br>管理员会及时同步进度，请留意消息。</p>"
            f"<div class=\"amt\">{order.total:.2f} 元</div>"
            f"<p class=\"oid\">订单号：{order.order_id}</p>"
        )
    elif order.status == ORDER_PENDING:
        body = (
            "<p class=\"ok\">尚未支付</p>"
            "<p class=\"sub\">订单还在等待支付，请返回购物车重新下单。</p>"
            f"<p class=\"oid\">订单号：{order.order_id}</p>"
        )
    else:
        body = (
            "<p class=\"ok\">订单已关闭</p>"
            f"<p class=\"sub\">该订单状态为「{order.status_label}」，如有疑问请联系管理员。</p>"
            f"<p class=\"oid\">订单号：{order.order_id}</p>"
        )
    return _html_page(f"{shop_name} - 支付结果", body)


def build_pay_page(
    order: Order, shop_name: str, base_url: str = "", qr_path: str = ""
) -> str:
    """订单支付页：展示金额与入口（二维码图片或跳转链接）。"""
    link = f"{base_url.rstrip('/')}/pay/{order.order_id}" if base_url else f"/pay/{order.order_id}"
    body = (
        f"<p class=\"ok\">{shop_name}</p>"
        f"<div class=\"amt\">{order.total:.2f} 元</div>"
        f"<p class=\"oid\">订单号：{order.order_id}</p>"
        f"<p class=\"sub\">请到店自提 / 配送以下单页面为准，扫码完成支付。</p>"
    )
    if qr_path:
        body += f"<img src=\"{qr_path}\" alt=\"收款二维码\" width=\"220\" height=\"220\">"
    else:
        body += f"<a class=\"btn\" href=\"{link}\">打开支付页</a>"
    return _html_page(f"{shop_name} - 支付", body)


class CloudflaredTunnel:
    """用 cloudflared 快速隧道把本地端口暴露到公网。"""

    def __init__(self, binary: str, local_url: str, log: Callable[[str], None]) -> None:
        self.binary = binary
        self.local_url = local_url
        self._log = log
        self._proc: asyncio.subprocess.Process | None = None
        self.url: str = ""

    async def start(self, timeout: float = 40.0) -> str:
        self._proc = await asyncio.create_subprocess_exec(
            self.binary,
            "tunnel",
            "--url",
            self.local_url,
            "--no-autoupdate",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        assert self._proc.stdout is not None
        while loop.time() < deadline:
            try:
                line = await asyncio.wait_for(
                    self._proc.stdout.readline(), timeout=max(1.0, deadline - loop.time())
                )
            except asyncio.TimeoutError:
                break
            if not line:
                break
            text = line.decode("utf-8", "ignore")
            match = _TUNNEL_URL_RE.search(text)
            if match:
                self.url = match.group(0)
                self._log(f"cloudflared 隧道地址：{self.url}")
                # 剩余输出丢弃，避免管道写满
                asyncio.ensure_future(self._drain())
                return self.url
        await self.stop()
        raise RuntimeError("cloudflared 未能在超时时间内给出隧道地址")

    async def _drain(self) -> None:
        if self._proc is None or self._proc.stdout is None:
            return
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                return

    async def stop(self) -> None:
        if self._proc is None:
            return
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._proc.kill()
        self._proc = None


class PayRelayServer:
    """回调中转服务。

    通过回调注入依赖，便于测试与复用：

    - ``verify_sign(params)``：校验网关回调签名
    - ``get_order(order_id)``：取订单
    - ``handle_paid(order, trade_no)``：标记已支付并通知（与轮询共用，幂等）
    """

    def __init__(
        self,
        config: RelayConfig,
        *,
        shop_name: str,
        verify_sign: Callable[[Mapping[str, Any]], bool],
        get_order: Callable[[str], Order | None],
        handle_paid: Callable[[Order, str], Awaitable[None]],
        log: Callable[[str], None] | None = None,
        forward_create: Callable[[Mapping[str, Any]], Awaitable[dict]] | None = None,
        forward_query: Callable[[Mapping[str, Any]], Awaitable[dict]] | None = None,
    ) -> None:
        self.config = config
        self.shop_name = shop_name
        self._verify_sign = verify_sign
        self._get_order = get_order
        self._handle_paid = handle_paid
        self._forward_create = forward_create
        self._forward_query = forward_query
        self._log = log or (lambda _msg: None)
        self._runner: Any = None
        self._tunnel: CloudflaredTunnel | None = None
        self.base_url: str = config.base_url()

    @property
    def notify_url(self) -> str:
        return f"{self.base_url}{self.config.notify_path}" if self.base_url else ""

    @property
    def return_url(self) -> str:
        return f"{self.base_url}{self.config.return_path}" if self.base_url else ""

    async def start(self) -> None:
        if not self.config.enabled:
            return
        try:
            from aiohttp import web
        except ImportError as exc:  # pragma: no cover - 依赖缺失
            raise RuntimeError("未安装 aiohttp，无法启动支付回调中转") from exc

        app = web.Application()
        app.router.add_get(self.config.health_path, self._on_health)
        app.router.add_get(self.config.notify_path, self._on_notify)
        app.router.add_get(self.config.return_path, self._on_return)
        app.router.add_get(f"{self.config.pay_path}/{{order_id}}", self._on_pay_page)
        if self.config.api_enabled:
            app.router.add_route("*", f"{self.config.api_create_path}", self._on_api_create)
            app.router.add_route("*", f"{self.config.api_query_path}", self._on_api_query)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.config.bind, self.config.port)
        await site.start()
        self._log(
            f"支付回调服务已启动：{self.config.bind}:{self.config.port}"
            f"（{self.config.notify_path} / {self.config.return_path}）"
        )

        if self.config.tunnel == "cloudflare":
            local_url = f"http://127.0.0.1:{self.config.port}"
            tunnel = CloudflaredTunnel(self.config.cloudflared_path, local_url, self._log)
            try:
                self.base_url = await tunnel.start()
                self._tunnel = tunnel
            except Exception as exc:  # noqa: BLE001
                self._log(f"cloudflared 隧道启动失败：{exc}")
        if not self.base_url:
            self.base_url = self.config.base_url()
        if self.base_url:
            self._log(f"异步通知地址：{self.notify_url}")
            self._log(f"支付回跳地址：{self.return_url}")
        else:
            self._log("未配置公网地址，回调只能本机访问；支付状态仍由轮询兜底")

    async def stop(self) -> None:
        if self._tunnel is not None:
            await self._tunnel.stop()
            self._tunnel = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------
    async def _on_health(self, request: Any):
        from aiohttp import web

        return web.Response(text="ok")

    async def _read_params(self, request: Any) -> dict:
        """合并 query、表单与 JSON body。"""
        params: dict[str, Any] = {}
        for key, value in request.query.items():
            params[str(key)] = value
        if request.method in ("POST", "PUT", "PATCH"):
            try:
                if request.content_type == "application/json":
                    body = await request.json()
                    if isinstance(body, dict):
                        params.update({str(k): v for k, v in body.items()})
                else:
                    form = await request.post()
                    for key, value in form.items():
                        params[str(key)] = value
            except Exception:  # noqa: BLE001
                pass
        return params

    def _token_ok(self, request: Any) -> bool:
        token = (self.config.api_token or "").strip()
        if not token:
            return False
        header = str(request.headers.get("Authorization") or "")
        if header.lower().startswith("bearer "):
            if header[7:].strip() == token:
                return True
        return request.query.get("token") == token

    async def _on_api_create(self, request: Any):
        from aiohttp import web

        if self._forward_create is None or not self._token_ok(request):
            return web.json_response({"code": -1, "msg": "未授权"}, status=403)
        params = await self._read_params(request)
        try:
            data = await self._forward_create(params)
        except Exception as exc:  # noqa: BLE001
            self._log(f"正向代理创建收款失败：{exc}")
            return web.json_response({"code": -1, "msg": str(exc)}, status=502)
        return web.json_response(data)

    async def _on_api_query(self, request: Any):
        from aiohttp import web

        if self._forward_query is None or not self._token_ok(request):
            return web.json_response({"code": -1, "msg": "未授权"}, status=403)
        params = await self._read_params(request)
        try:
            data = await self._forward_query(params)
        except Exception as exc:  # noqa: BLE001
            self._log(f"正向代理查询订单失败：{exc}")
            return web.json_response({"code": -1, "msg": str(exc)}, status=502)
        return web.json_response(data)

    async def _on_notify(self, request: Any):
        from aiohttp import web

        params = {k: v for k, v in request.query.items()}
        text, status, order, trade_no = evaluate_notify(
            params, verify_sign=self._verify_sign, get_order=self._get_order
        )
        if order is None:
            self._log(f"异步通知被拒绝（HTTP {status}）：{text}")
        else:
            await self._handle_paid(order, trade_no)
        return web.Response(text=text, status=status)

    async def _on_return(self, request: Any):
        from aiohttp import web

        order_id = (request.query.get("out_trade_no") or request.query.get("order_id") or "").strip()
        order = self._get_order(order_id) if order_id else None
        return web.Response(
            text=build_return_page(order, self.shop_name),
            content_type="text/html",
            charset="utf-8",
        )

    async def _on_pay_page(self, request: Any):
        from aiohttp import web

        order_id = str(request.match_info.get("order_id") or "").strip()
        order = self._get_order(order_id)
        if order is None:
            return web.Response(text=build_return_page(None, self.shop_name),
                                content_type="text/html", charset="utf-8")
        return web.Response(
            text=build_pay_page(order, self.shop_name, self.base_url),
            content_type="text/html",
            charset="utf-8",
        )
