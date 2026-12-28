from __future__ import annotations

import asyncio
from typing import Protocol

# Official Jellyfin clients (jellyfin-web, Tizen, WebOS, Desktop, Android, Android TV)
# ignore custom TimeoutMs durations and display toasts for a fixed ~3.3s–3.5s window.
# Re-sending the message at 3.5s intervals keeps the toast seamlessly visible for the
# requested duration while also remaining exact on clients that honor TimeoutMs.
TOAST_PULSE_MS = 3500
MIN_EXTRA_PULSE_MS = 1000


class MessageSender(Protocol):
    async def send_message(
        self,
        token: str,
        session_id: str,
        header: str,
        text: str,
        timeout_ms: int = 12000,
    ) -> None: ...


def build_pulse_schedule(
    timeout_ms: int,
    pulse_ms: int = TOAST_PULSE_MS,
    min_extra_ms: int = MIN_EXTRA_PULSE_MS,
) -> list[int]:
    """Split a requested display duration into sequential toast pulses (in ms).

    Returns ``[0]`` for persistent modal dialogs (no TimeoutMs sent).
    """
    if timeout_ms <= 0:
        return [0]
    if timeout_ms <= pulse_ms:
        return [timeout_ms]

    pulses: list[int] = []
    remaining = timeout_ms
    while remaining > pulse_ms:
        pulses.append(pulse_ms)
        remaining -= pulse_ms

    effective_min = min(min_extra_ms, pulse_ms)
    if remaining >= effective_min:
        pulses.append(remaining)
    elif pulses:
        pulses[-1] += remaining
    else:
        pulses.append(remaining)
    return pulses


class MessageDispatcher:
    """Dispatches Jellyfin session messages and maintains timed toasts across client limits."""

    def __init__(self, pulse_ms: int = TOAST_PULSE_MS) -> None:
        self.pulse_ms = pulse_ms
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def cancel(self, session_id: str) -> None:
        task = self._tasks.pop(session_id, None)
        if task and not task.done():
            task.cancel()

    async def cancel_all(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def send(
        self,
        client: MessageSender,
        token: str,
        session_id: str,
        header: str,
        text: str,
        timeout_ms: int,
    ) -> int:
        """Send immediately and schedule follow-up pulses if needed. Returns total planned pulses."""
        self.cancel(session_id)
        pulses = build_pulse_schedule(timeout_ms, pulse_ms=self.pulse_ms)

        # Send the first pulse synchronously so errors surface immediately to the caller
        await client.send_message(
            token=token,
            session_id=session_id,
            header=header,
            text=text,
            timeout_ms=pulses[0],
        )

        if len(pulses) > 1:
            delay_seconds = self.pulse_ms / 1000.0
            remaining_pulses = pulses[1:]

            async def _relay() -> None:
                current = asyncio.current_task()
                try:
                    for pulse_timeout in remaining_pulses:
                        await asyncio.sleep(delay_seconds)
                        await client.send_message(
                            token=token,
                            session_id=session_id,
                            header=header,
                            text=text,
                            timeout_ms=pulse_timeout,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Stop gracefully if the client session closed mid-display
                    return
                finally:
                    if self._tasks.get(session_id) is current:
                        self._tasks.pop(session_id, None)

            self._tasks[session_id] = asyncio.create_task(_relay())

        return len(pulses)
