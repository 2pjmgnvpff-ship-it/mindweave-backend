"""Composition-root runtime wiring for AppContainer ports (`gateway`, `safety`, `job_queue`, `push_provider`)."""

from __future__ import annotations

from mindweave.ai.gateway import ModelGateway
from mindweave.ai.ports import ModelGatewayPort, SafetyServicePort
from mindweave.core.dependencies import AppContainer
from mindweave.modules.identity.domain.ports import EmailOtpSenderPort
from mindweave.modules.identity.infra.apple_verifier import NoopEmailOtpSender
from mindweave.modules.identity.infra.email_sender import SmtpEmailOtpSender
from mindweave.modules.reminders.infra.push import build_push_dispatcher
from mindweave.modules.safety.application.service import SafetyService
from mindweave.workers.ports import JobQueuePort
from mindweave.workers.queue import PostgresJobQueue


def resolve_email_otp_sender(container: AppContainer) -> EmailOtpSenderPort:
    """Resolve and validate the runtime Email OTP sender with non-dev startup fail-fast (MW-007)."""
    settings = container.settings
    is_local_dev = settings.environment in ("dev", "test")

    existing_sender: EmailOtpSenderPort | None = container.extras.get("otp_sender")
    if existing_sender is not None:
        if not is_local_dev and isinstance(existing_sender, NoopEmailOtpSender):
            raise RuntimeError(
                f"NoopEmailOtpSender is forbidden in environment={settings.environment!r}; "
                "configure MINDWEAVE_SMTP_HOST or register a production EmailOtpSenderPort."
            )
        return existing_sender

    if settings.smtp_host.strip():
        sender: EmailOtpSenderPort = SmtpEmailOtpSender(
            host=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_user,
            password=settings.smtp_password,
            from_addr=settings.smtp_from,
            use_tls=settings.smtp_use_tls,
            use_ssl=settings.smtp_use_ssl,
            timeout_seconds=settings.smtp_timeout_seconds,
        )
        container.extras["otp_sender"] = sender
        return sender

    if is_local_dev:
        noop_sender: EmailOtpSenderPort = NoopEmailOtpSender()
        container.extras["otp_sender"] = noop_sender
        return noop_sender

    raise RuntimeError(
        f"Email OTP sender is required in environment={settings.environment!r}: "
        "set MINDWEAVE_SMTP_HOST (and credentials) or inject container.extras['otp_sender']."
    )


def wire_container_services(container: AppContainer) -> AppContainer:
    """Populate `container.extras` with concrete adapter singletons while respecting test overrides."""
    existing_gateway: ModelGatewayPort | None = (
        container.extras.get("gateway")
        or container.extras.get("model_gateway")
        or container.extras.get("ai_gateway")
    )
    gateway: ModelGatewayPort = existing_gateway or ModelGateway(
        container.settings,
        clock=container.clock,
    )
    container.extras["gateway"] = gateway
    container.extras["model_gateway"] = gateway

    existing_safety: SafetyServicePort | None = container.extras.get(
        "safety"
    ) or container.extras.get("safety_service")
    safety: SafetyServicePort = existing_safety or SafetyService(
        gateway,
        timeout_seconds=container.settings.safety_timeout_seconds,
    )
    container.extras["safety"] = safety
    container.extras["safety_service"] = safety

    existing_queue: JobQueuePort | None = container.extras.get("job_queue") or container.extras.get(
        "queue"
    )
    queue: JobQueuePort = existing_queue or PostgresJobQueue(clock=container.clock)
    container.extras["job_queue"] = queue

    if "push_provider" not in container.extras and "push" not in container.extras:
        container.extras["push_provider"] = build_push_dispatcher(container.settings)
    elif "push_provider" not in container.extras and "push" in container.extras:
        container.extras["push_provider"] = container.extras["push"]

    resolve_email_otp_sender(container)

    return container
