"""Production SMTP Email OTP sender adapter with zero-PII logging (MW-007, Invariant I10)."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from typing import Any

from mindweave.core.errors import AppError
from mindweave.core.logging import get_logger
from mindweave.modules.identity.domain.models import OtpPurpose

logger = get_logger(__name__)


class OtpDeliveryError(AppError):
    status_code = 503
    error_code = "otp_delivery_failed"
    title = "Email Delivery Unavailable"


class SmtpEmailOtpSender:
    """Async-safe SMTP email OTP sender using Python stdlib `smtplib` over `asyncio.to_thread`."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 587,
        username: str = "",
        password: str = "",
        from_addr: str = "noreply@mindweave.app",
        use_tls: bool = True,
        use_ssl: bool = False,
        timeout_seconds: float = 10.0,
        smtp_factory: Callable[..., Any] | None = None,
    ) -> None:
        cleaned_host = host.strip()
        cleaned_from = from_addr.strip()
        if not cleaned_host:
            raise ValueError("SMTP host must be non-empty")
        if port <= 0 or port > 65535:
            raise ValueError("SMTP port must be between 1 and 65535")
        if not cleaned_from:
            raise ValueError("SMTP from_addr must be non-empty")
        if timeout_seconds <= 0:
            raise ValueError("SMTP timeout_seconds must be positive")

        self._host = cleaned_host
        self._port = port
        self._username = username.strip()
        self._password = password
        self._from_addr = cleaned_from
        self._use_ssl = use_ssl
        self._use_tls = use_tls and not use_ssl
        self._timeout_seconds = timeout_seconds
        self._smtp_factory = smtp_factory

    def __repr__(self) -> str:
        return (
            f"SmtpEmailOtpSender(host={self._host!r}, port={self._port}, "
            f"from_addr={self._from_addr!r}, use_tls={self._use_tls}, use_ssl={self._use_ssl})"
        )

    async def send_otp(
        self,
        *,
        email: str,
        otp_code: str,
        purpose: OtpPurpose,
        expires_in_seconds: int,
    ) -> None:
        message = self._build_message(
            email=email,
            otp_code=otp_code,
            purpose=purpose,
            expires_in_seconds=expires_in_seconds,
        )
        try:
            await asyncio.to_thread(self._send_sync, message)
        except (OSError, smtplib.SMTPException) as exc:
            # Invariant I10: NEVER log recipient email, OTP code, or SMTP credentials!
            logger.error(
                "auth.otp_email_delivery_failed",
                purpose=purpose.value,
                smtp_host=self._host,
                smtp_port=self._port,
                error_type=type(exc).__name__,
            )
            raise OtpDeliveryError(
                "Unable to deliver verification email at this time. Please try again later."
            ) from exc

        logger.info(
            "auth.otp_email_sent",
            purpose=purpose.value,
            smtp_host=self._host,
            smtp_port=self._port,
        )

    def _build_message(
        self,
        *,
        email: str,
        otp_code: str,
        purpose: OtpPurpose,
        expires_in_seconds: int,
    ) -> EmailMessage:
        ttl_minutes = max(1, (expires_in_seconds + 59) // 60)
        if purpose is OtpPurpose.REAUTH:
            subject = "心络 MindWeave · 安全二次验证码"
            action_line = "你正在进行个人数据导出或账号注销等高敏感操作，本次二次安全验证码为："
        else:
            subject = "心络 MindWeave · 登录验证码"
            action_line = "欢迎回到心络 MindWeave，你的登录验证码为："

        body = (
            f"{action_line}\n\n"
            f"    {otp_code}\n\n"
            f"该验证码在 {ttl_minutes} 分钟内有效，仅限本人使用，请勿向他人泄露。\n"
            "如果这不是你本人的操作，请直接忽略此邮件。\n"
        )
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self._from_addr
        msg["To"] = email
        msg.set_content(body, subtype="plain", charset="utf-8")
        return msg

    def _send_sync(self, message: EmailMessage) -> None:
        ssl_context = ssl.create_default_context()
        if self._smtp_factory is not None:
            client_cm = self._smtp_factory(
                self._host,
                self._port,
                timeout=self._timeout_seconds,
            )
        elif self._use_ssl:
            client_cm = smtplib.SMTP_SSL(
                self._host,
                self._port,
                timeout=self._timeout_seconds,
                context=ssl_context,
            )
        else:
            client_cm = smtplib.SMTP(
                self._host,
                self._port,
                timeout=self._timeout_seconds,
            )

        with client_cm as client:
            client.ehlo()
            if self._use_tls:
                client.starttls(context=ssl_context)
                client.ehlo()
            if self._username:
                client.login(self._username, self._password)
            client.send_message(message)
