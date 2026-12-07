"""A minimal Telegram Bot API client on httpx (docs/specs/week-2.md, PR 9: no bot framework for five calls).

The token is part of every request URL, so no URL ever reaches an error or a log line: errors carry the
method, the HTTP status and Telegram's description only, and are raised `from None` (a chained httpx
exception holds the request and its URL). httpx and httpcore log request lines, URL included, at INFO; they
are held at WARNING here.

Errors are split by what they say about delivery, which is all the sender needs (at-most-once):
- `TelegramNotSent`: no connection was made, so the request never left (connect error/timeout, pool timeout);
- `TelegramAPIError`: Telegram answered with an error status; the status says whether it acted;
- `TelegramTransportError` (any other exception), `TelegramBadResponse`: the request may have been carried
  out.
"""

import logging
from typing import Any

import httpx

for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

TIMEOUT = httpx.Timeout(connect=5, write=5, read=15, pool=5)
# The request certainly never reached Telegram.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class TelegramError(Exception):
    def __init__(self, method: str, message: str) -> None:
        super().__init__(f"{method}: {message}")
        self.method = method


class TelegramAPIError(TelegramError):
    """Telegram answered with an error status (`ok: false`)."""

    def __init__(self, method: str, status: int, description: str, retry_after: int | None = None) -> None:
        super().__init__(method, f"HTTP {status}: {description}")
        self.status = status
        self.description = description
        self.retry_after = retry_after


class TelegramNotSent(TelegramError):
    """No connection was made: the request never left this process."""


class TelegramTransportError(TelegramError):
    """The exchange broke after the request may have been sent (read/write error or timeout, protocol)."""


class TelegramBadResponse(TelegramError):
    """A success status whose body is not a valid Bot API answer."""


class TelegramClient:
    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.telegram.org",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: httpx.Timeout = TIMEOUT,
    ) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def close(self) -> None:
        await self._http.aclose()

    async def call(self, method: str, params: dict[str, Any], *, read_timeout: float | None = None) -> Any:
        """One Bot API call; returns its `result`. `read_timeout` overrides the default (long polling)."""
        url = f"{self._base}/bot{self._token}/{method}"
        base = self._http.timeout
        timeout = (
            base
            if read_timeout is None
            else httpx.Timeout(connect=base.connect, write=base.write, read=read_timeout, pool=base.pool)
        )
        try:
            resp = await self._http.post(url, json=params, timeout=timeout)
        except _NOT_SENT as exc:
            raise TelegramNotSent(method, type(exc).__name__) from None
        except Exception as exc:  # any other failure, httpx's or not, may hold the URL: keep only its class
            raise TelegramTransportError(method, type(exc).__name__) from None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        if resp.is_success:
            if body.get("ok") is not True or "result" not in body:
                raise TelegramBadResponse(method, f"HTTP {resp.status_code} without a result")
            return body["result"]
        params_ = body.get("parameters")
        retry_after = params_.get("retry_after") if isinstance(params_, dict) else None
        raise TelegramAPIError(
            method,
            resp.status_code,
            str(body.get("description") or "")[:300],
            retry_after=retry_after if isinstance(retry_after, int) else None,
        )

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        reply_to: int | None = None,
    ) -> dict[str, Any]:
        """Plain text (no parse mode), link previews off. Returns the sent message."""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        if reply_to is not None:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        result = await self.call("sendMessage", params)
        if not isinstance(result, dict) or not isinstance(result.get("message_id"), int):
            raise TelegramBadResponse("sendMessage", "result without a message_id")
        return result

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *, reply_markup: dict[str, Any]
    ) -> None:
        """Always with the keyboard: an edit without `reply_markup` would remove it."""
        await self.call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "link_preview_options": {"is_disabled": True},
                "reply_markup": reply_markup,
            },
        )

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        params: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            params["text"] = text
        await self.call("answerCallbackQuery", params)

    async def get_updates(
        self, offset: int | None, *, timeout_s: int, read_timeout_s: float, allowed_updates: list[str]
    ) -> list[Any]:
        """Long polling. Calling with `offset` confirms every update below it (Telegram drops them)."""
        params: dict[str, Any] = {"timeout": timeout_s, "allowed_updates": allowed_updates}
        if offset is not None:
            params["offset"] = offset
        result = await self.call("getUpdates", params, read_timeout=read_timeout_s)
        if not isinstance(result, list):
            raise TelegramBadResponse("getUpdates", "result is not a list")
        return result

    async def delete_webhook(self) -> None:
        """Long polling and a webhook exclude each other; pending updates are kept."""
        await self.call("deleteWebhook", {"drop_pending_updates": False})
