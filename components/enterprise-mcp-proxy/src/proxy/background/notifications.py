"""Telling the on-call operator about operations that wait on them.

A sweep over the stored state, not a hook on each change of it. Whatever needs an operator is read
from the operations themselves, so a crash between a change and its notification loses nothing,
and an execution a stop cut off is found too, though no change ever announces it. A notification
is recorded only once the receiver accepted it: one that failed is sent again on the next sweep,
and one that was sent is never sent again, across restarts. A crash between the send and the
record repeats it, so delivery is at least once.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

import anyio
import httpx2
from pydantic import SecretStr

from proxy.core.operation import LONGEST_CALL
from proxy.observability.outbound import outbound_client, traced_request
from proxy.persistence import (
    NOTIFICATION_SWEEP_LOCK,
    Attention,
    AttentionReason,
    AttentionWindow,
    ProxyStore,
)
from proxy.settings import ProxySettings

_logger = logging.getLogger(__name__)
_http_logger = logging.getLogger("httpx2")

SWEEP_INTERVAL_SECONDS = 30.0
# At most this many notifications per sweep; the rest follow on the next ones.
SWEEP_LIMIT = 20
# Between two posts of one sweep. Google Chat takes one request a second per space.
POST_GAP_SECONDS = 1.1
# Approving carries the operation out at once, so an approval nothing claimed for this long was
# one Linear could not take.
UNEXECUTED_GRACE = timedelta(minutes=2)
STUCK_EXECUTION = LONGEST_CALL

# A message the receiver refused is tried again after this long, then twice that, and so on.
REFUSED_MESSAGE_WAIT = timedelta(minutes=1)
REFUSED_MESSAGE_LONGEST_WAIT = timedelta(hours=1)


class _OmitRequestsTo(logging.Filter):
    """Drops the log records that quote one URL."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self._url = str(httpx2.URL(url))

    def filter(self, record: logging.LogRecord) -> bool:
        return self._url not in record.getMessage()


class WebhookNotifier:
    """Posts `{"text": ...}` to an incoming webhook.

    That body is the one Slack incoming webhooks, Mattermost and Google Chat all accept as is. The
    URL is a credential in its own right: anyone who has it can post to the channel. The HTTP
    client logs the full URL of every request at INFO, so those records are dropped here.
    """

    def __init__(self, url: SecretStr, transport: httpx2.BaseTransport | None = None) -> None:
        self._url = url
        self._omit = _OmitRequestsTo(url.get_secret_value())
        _http_logger.addFilter(self._omit)
        self._http = outbound_client(5.0, transport=transport)

    def send(self, text: str) -> None:
        response = traced_request(
            self._http,
            "POST",
            self._url.get_secret_value(),
            span_name="notifications.webhook",
            json={"text": text},
        )
        if not response.is_success:
            raise DeliveryRefused(response.status_code)

    def close(self) -> None:
        self._http.close()
        _http_logger.removeFilter(self._omit)


class DeliveryRefused(Exception):
    """The receiver answered, and not with success."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"receiver answered {status_code}")
        self.status_code = status_code


class Delivery(Enum):
    """What became of one notification, and so whether the next one is worth sending."""

    sent = "sent"
    # What it would have said is no longer so, and nothing was sent.
    outdated = "outdated"
    # The receiver refused this message. Others may well be accepted.
    postponed = "postponed"
    # The receiver could not be reached or is refusing everything. Nothing else is sent now.
    receiver_failed = "receiver_failed"


# Client errors that are about the webhook and not about what was posted to it: its address, its
# credential, or how much it takes.
_ABOUT_THE_RECEIVER = frozenset({401, 403, 404, 405, 407, 408, 410, 425, 429})


def _concerns_one_message(error: Exception) -> bool:
    return (
        isinstance(error, DeliveryRefused)
        and 400 <= error.status_code < 500  # noqa: PLR2004 - the range of HTTP client errors
        and error.status_code not in _ABOUT_THE_RECEIVER
    )


# How an operation of a kind this gateway does not carry out waits, by why it is told.
_WAITING = {
    AttentionReason.awaiting_decision: "awaits a decision",
    AttentionReason.not_executed: "was approved and has not been carried out",
    AttentionReason.needs_reconciliation: "has an outcome nobody knows",
}

# An approval that expired before anything carried it out, whatever its kind.
_EXPIRED = "It expired at {until} and never will be; the agent has to propose it again."


def notification_text(attention: Attention, settings: ProxySettings) -> str:
    """What the operator reads: what waits on them, until when, and where to act.

    Built only from what the gateway itself controls: ids, times, its own address, and the name of
    the operation's kind. A title, description or source case is the agent's text, and in a chat
    channel it could mention everyone or show a link that is not what it says; the operator reads
    those after signing in. An operation of a kind the gateway does not carry out is told as one
    it does nothing with: no retry, decision or settlement here would reach it. An approval of one
    that expired is told as expired, as any is: nothing will carry it out. An approval not carried
    out is told with each reason it may have, since nothing here reads the agent's request; its
    page says whether its text is why.
    """
    approval_id = attention.approval_request_id
    until = attention.expires_at.isoformat() if attention.expires_at else "its expiry"
    if not attention.served:
        what = (
            f"An operation of a kind this gateway does not carry out ({attention.kind}) "
            f"{_WAITING[attention.reason]}. "
        )
        if attention.reason is AttentionReason.not_executed and attention.expired:
            what += _EXPIRED.format(until=until)
        else:
            what += (
                "This gateway neither decides, carries out nor settles it, and does not try it "
                "again; only a gateway that carries out that kind can."
            )
    elif attention.reason is AttentionReason.awaiting_decision:
        what = f"A proposal by caller {attention.caller_id} awaits a decision until {until}."
    elif attention.reason is AttentionReason.not_executed:
        what = "An approved proposal has not been carried out, and no issue was created. "
        if attention.expired:
            what += _EXPIRED.format(until=until)
        else:
            what += (
                "Either Linear could not be called or the proposal no longer matches this "
                "gateway's Linear target, and the gateway keeps trying until it expires at "
                f"{until}; or it holds text this gateway now refuses from agents, and the gateway "
                "never carries it out. An operator can withdraw the approval instead, which "
                "closes its source case."
            )
    else:
        what = (
            "An approved proposal is blocked: whether Linear created its issue is unknown. "
            "Nothing retries it. An operator reconciles it with Linear, or closes it."
        )
    return "\n".join(
        [
            f"Linear gateway: {what}",
            f"Proposal {approval_id}",
            f"{settings.public_base_url}/operator/proposals/{approval_id}",
        ]
    )


@dataclass(frozen=True)
class Wording:
    """What the operator reads, from a gateway that carries out `kinds`, the names of its kinds of
    operation: whether it carries out an operation's kind decides what it is told and under what
    the notice is recorded."""

    settings: ProxySettings
    kinds: frozenset[str]

    def text(self, attention: Attention) -> str:
        return notification_text(attention, self.settings)


class AttentionMonitor:
    """Finds the operations waiting on an operator and tells them, once each."""

    def __init__(
        self,
        *,
        store: ProxyStore,
        notifier: WebhookNotifier,
        wording: Wording,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        post_gap: float = POST_GAP_SECONDS,
    ) -> None:
        self._store = store
        self._notifier = notifier
        self._wording = wording
        self._clock = clock
        self._post_gap = post_gap
        # While the gateway carries out what its last stop cut off, an old approval is not one that
        # nothing carries out. Everything else is told meanwhile.
        self.resuming = False

    def due(self, only: str | None = None) -> list[Attention]:
        now = self._clock()
        never = datetime.min.replace(tzinfo=UTC)
        window = AttentionWindow(
            now=now,
            unexecuted_before=never if self.resuming else now - UNEXECUTED_GRACE,
            stuck_before=now - STUCK_EXECUTION,
        )
        return self._store.list_needing_attention(
            window,
            limit=SWEEP_LIMIT,
            kinds=self._wording.kinds,
            only=only,
        )

    def deliver(self, attention: Attention) -> Delivery:
        """Send one notification, and record that it was sent or when to try it again.

        Looked up once more first: earlier posts of the same sweep take time, and somebody may have
        acted on this operation since.
        """
        if attention not in self.due(only=attention.approval_request_id):
            return Delivery.outdated
        try:
            self._notifier.send(self._wording.text(attention))
        except Exception as exc:  # noqa: BLE001 - a failed webhook is logged, not raised
            # The type and the status say what went wrong. The exception's own text is withheld:
            # an HTTP error quotes the URL, and the URL is the webhook's credential.
            _logger.error(
                "Could not notify the operator reason=%s approval_request_id=%s "
                "exception_type=%s status=%s",
                attention.reason.value,
                attention.approval_request_id,
                type(exc).__name__,
                getattr(exc, "status_code", "-"),
            )
            if not _concerns_one_message(exc):
                return Delivery.receiver_failed
            self._store.postpone_notification(
                attention,
                now=self._clock(),
                first_wait=REFUSED_MESSAGE_WAIT,
                longest=REFUSED_MESSAGE_LONGEST_WAIT,
            )
            return Delivery.postponed
        self._store.record_notification(attention)
        return Delivery.sent

    async def sweep(self) -> int:
        """Notify everything due; return how many were sent.

        One replica sweeps at a time: the others skip their turn while it holds the lock, so an
        operation is not announced by each of them at once. A message the receiver refuses is
        postponed on its own, so that one it will never accept cannot hold up the alerts behind
        it. When the receiver itself fails, the rest wait for the next sweep rather than being sent
        into the same failure. Each send is its own call to a worker thread, so a stop waits for
        one send at most.
        """
        lock = self._store.lock(NOTIFICATION_SWEEP_LOCK)
        if not await anyio.to_thread.run_sync(lock.acquire):
            return 0
        try:
            return await self._sweep()
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(lock.release)

    async def _sweep(self) -> int:
        outcomes: list[Delivery] = []
        for attention in await anyio.to_thread.run_sync(self.due):
            if outcomes and outcomes[-1] is not Delivery.outdated:
                await anyio.sleep(self._post_gap)
            outcomes.append(await anyio.to_thread.run_sync(self.deliver, attention))
            if outcomes[-1] is Delivery.receiver_failed:
                break
        return outcomes.count(Delivery.sent)

    async def watch(self, interval: float = SWEEP_INTERVAL_SECONDS) -> None:
        """Sweep now and every `interval` seconds, until cancelled.

        A sweep that fails, on the database for instance, is logged and the next one tries again:
        an error here must never stop the gateway it runs in.
        """
        while True:
            try:
                await self.sweep()
            except Exception as exc:  # noqa: BLE001 - the loop must outlive a failed sweep
                _logger.error(
                    "Sweep for operations waiting on an operator failed exception_type=%s",
                    type(exc).__name__,
                )
            await anyio.sleep(interval)

    def close(self) -> None:
        self._notifier.close()
