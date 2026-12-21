"""The single charging controller: the only code allowed to write the charger.

On/off is expressed through the power setpoint (0x3002): paused means 0,
enabled means the saved positive power. 0x4001 Stop is sent only as a
fallback when a zero setpoint fails to stop a session, after which every
cap/power write is suppressed until an explicit enable, an unplug, or
STOP_FALLBACK_CLEAR_S of quiet (then it is a plain pause).

Work modes: in Plug&Charge the charger opens sessions itself and 0x4001
Start is never sent. In Controlled mode an explicit enable (and nothing
else) may also send 0x4001 Start, after the limits are confirmed, when the
limit writes alone did not open a session. A refused Start is not a failure
and is never answered with a Stop: on some firmware the limit write has
already opened the session and the redundant Start is rejected.

Everything the controller wants the hardware to do is derived from one frozen
``Intent`` record. Each change bumps its revision and is persisted (with a
time bound) before any write is dispatched, except a fault latch, whose
protective zero goes out first. Immediately before every write (under one
lock, with no await in between) the value about to be sent is compared with the value the
*latest* intent derives; if they differ the work is dropped as superseded, so
an older value can never follow a newer one onto the wire.

A write counts as applied only after a fresh read of the register issued
after the write. Status/power evidence comes from fresh reads too and is
validated explicitly: unknown enum values never prove a stop or an unplug.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable

from .const import (
    BLOCK_CONFIG,
    CP_STATUS_MAP,
    LATCH_RANK,
    LITE_MESSAGE_INTERVAL,
    LITE_REPLY_TIMEOUT,
    MAX_POWER_RAW,
    SAVED_POWER_RAW_MAX,
    STATUS_MAP,
    STOP_REASON_MAP,
    REG_ALLOWED_CHARGE_ENERGY,
    REG_ALLOWED_CHARGE_TIME,
    REG_CHARGING_CONTROL,
    REG_DEFAULT_CURRENT,
    REG_FAULT_CODE,
    REG_AUTO_PHASE_SWITCH,
    REG_LOCK_CONTROL,
    REG_LOCK_STATUS,
    REG_MIN_SWITCH_INTERVAL,
    REG_PHASE_SWITCHING,
    REG_MAX_CHARGING_CURRENT,
    REG_MAX_CHARGING_POWER,
    REG_MAX_CURRENT,
    REG_MAX_POWER,
    REG_STATUS_BLOCK_START,
    REG_TIME_VALIDITY,
    REG_WORK_MODE,
    USER_TIME_VALIDITY_RANGE,
    WORK_MODE_MAP,
)

from .protocol import SnapshotReader
from .transport import CommandRefused, TransportError, UnknownOutcome

_LOGGER = logging.getLogger(__name__)

SCHEMA = 1
MIN_ENABLE_POWER_RAW = 14          # 1.4 kW: below this the wire value is 0
MIN_CURRENT_RAW, MAX_CURRENT_RAW = 60, 320
LOW_POWER_RAW = 1                  # measured <= 0.1 kW counts as not drawing
# The firmware reverts setpoints ~60 s after a write even when 0x3005 reports
# a longer validity, so the effective validity is capped here.
FIRMWARE_EXPIRY_S = 60
MAX_REFRESH_S = 30
# A positive cap with no acknowledged write for this long goes protective:
# the 60 s firmware expiry minus margin for one retry and the zero write.
CAP_ACK_LIMIT_S = 45
SAFETY_VALIDITY_S = 60
# Some models (A022KP1) refuse every 0x3005 write and hold their factory 180 s.
MAX_FIXED_VALIDITY_S = 180
MODBUS_ILLEGAL_DATA_VALUE = 3
SAFETY_FALLBACK_CURRENT_RAW = 60   # 6 A
START_COMMAND = 1
STOP_COMMAND = 2
CONTROLLED_MODE = 0                # Work Mode (0x3000) in which Start may be needed
PLUG_AND_CHARGE_MODE = 1           # Work Mode (0x3000) where charger opens sessions itself
# Controlled mode: while an enable waits for its session, Start is re-sent at
# most this often (a refused or lost Start is retried, never compensated).
START_RETRY_S = 15.0
OBSERVATION_GAP_S = 1.0            # pause needs two agreeing reads this far apart
POLL_STEP_S = 0.5
# Ceiling on how long one poll's optional/identity reads may hold the
# controller lock on a slow or failing link (status always still runs).
POLL_BUDGET_S = 8.0
# Lite Wi-Fi mode: refresh spacing while _lite_idle() (nothing to write).
LITE_IDLE_REFRESH_S = 60
# Auto-release of a fault latch (paused, see _note_link_health): after a
# healthy hold of COMMS_LATCH_RELEASE_S (comms) or FAULT_RELEASE_S (fault,
# stop_failed), doubled per release in the current streak, at most
# COMMS_RELEASE_HOLD_MAX_S (comms) or RELEASE_HOLD_MAX_S. A streak ends once
# RELEASE_HOLD_MAX_S passes with no latch.
COMMS_LATCH_RELEASE_S = 120
COMMS_RELEASE_HOLD_MAX_S = 480
FAULT_RELEASE_S = 600
RELEASE_HOLD_MAX_S = 7200
STOP_FALLBACK_CLEAR_S = 300        # quiet 'stopped' becomes a plain pause
# Fault bits that clear by themselves (FAULT_BITS in const.py): over/under
# voltage, port temperature, frequency, CP, external meter comms, ambient temp.
SELF_CLEARING_FAULT_MASK = sum(1 << b for b in (1, 2, 4, 7, 8, 14, 16))

VALID_STATUS = {0, 1, 2, 3, 4, 5, 6, 8, 9}
# Fault (6) and locked (8) with no power are not drawing either; the latch handles faults.
PAUSED_STATUS = {0, 1, 4, 5, 6, 8}  # acceptable after a zero setpoint
STOPPED_STATUS = {0, 1, 5, 6, 8}    # acceptable after 0x4001 Stop
SESSION_STATUS = {2, 3, 4, 9}      # enable succeeded (9 = phase switching)
DRAWING_STATUS = {2, 3}
REFUSING_STATUS = {6, 8}           # fault, locked
FAULT_STATUS = 6
FAULT_OFFSET = REG_FAULT_CODE - REG_STATUS_BLOCK_START
# Both fault registers reading 0xFFFF is the unknown sentinel, like 65535 for
# status and connector: not evidence of a fault (the telemetry grace applies).
UNKNOWN_FAULT_CODE = 0xFFFFFFFF
STATUS_READ_COUNT = 28             # 0x1000..0x101B (fault code at 0x101A)

# (min, max) raw values accepted by async_set_register.
REGISTER_ALLOWLIST: dict[int, tuple[int, int]] = {
    REG_WORK_MODE: (0, 2),
    REG_ALLOWED_CHARGE_TIME: (0, 0xFFFF),
    REG_ALLOWED_CHARGE_ENERGY: (0, 0xFFFF),
    REG_TIME_VALIDITY: (1, 3600),
    REG_DEFAULT_CURRENT: (MIN_CURRENT_RAW, MAX_CURRENT_RAW),
    REG_LOCK_CONTROL: (1, 2),
    REG_AUTO_PHASE_SWITCH: (0, 1),
    REG_MIN_SWITCH_INTERVAL: (5, 30),
    REG_PHASE_SWITCHING: (0, 2),
}

# Bounds accepted when restoring user-chosen safety settings from storage
# (match the number entities: 10-255 s for 0x3005, 6-32 A for 0x3006).
USER_SAFETY_RANGES: dict[int, tuple[int, int]] = {
    REG_TIME_VALIDITY: USER_TIME_VALIDITY_RANGE,
    REG_DEFAULT_CURRENT: (MIN_CURRENT_RAW, MAX_CURRENT_RAW),
}

# Write-only command registers: (status register proving it, expected value).
WRITE_ONLY_CONFIRMATION: dict[int, tuple[int, Callable[[int], int]]] = {
    REG_LOCK_CONTROL: (REG_LOCK_STATUS, lambda v: v - 1),   # 1 unlock -> 0, 2 lock -> 1
}

# Locked (2) never starts a session. Controlled (0) and Plug&Charge (1) are
# both supported; a start that times out in those gets the generic message.
WORK_MODE_ERRORS = {
    2: "Charger Work Mode is Locked, so it will not start charging. "
       "Set the charger Work Mode to Plug&Charge or Controlled.",
}

# Modbus exception codes that will not change on a retry (illegal function,
# address, value); Busy and gateway errors still get the 3 s retry.
_PERMANENT_REFUSALS = frozenset({1, 2, 3})
_REASON_TELEMETRY = "telemetry_uncertain"
_REASON_CAP_ACK = "cap_ack_timeout"
_REASON_SAFETY = "safety_config_unconfirmed"
_DEGRADED_CURRENT = "current_cap_mismatch"


class ControlError(Exception):
    """A command could not be confirmed on the charger."""


class _Superseded(Exception):
    """Newer intent changed the value this work was about to write."""


@dataclass(frozen=True)
class Intent:
    enabled: bool = False
    power_raw: int | None = None
    current_raw: int | None = None
    revision: int = 0
    safety_latched: bool = False
    stop_fallback: bool = False
    latch_cause: str | None = None   # LATCH_RANK key while safety_latched


@dataclass(frozen=True)
class CommandResult:
    outcome: str  # "confirmed" | "staged" | "superseded"
    revision: int
    observed: int | None = None


@dataclass(frozen=True)
class _Evidence:
    status: int | None
    cc_status: int | None
    power_raw: int | None
    lock_status: int | None
    at: float
    fault_code: int | None = None       # None = not read
    cp_status: int | None = None        # reporting only (see _start_failure)
    stop_reason: int | None = None      # reporting only

    @property
    def valid(self) -> bool:
        return (
            self.status in VALID_STATUS
            and self.cc_status in (0, 1)
            and isinstance(self.power_raw, int)
            and isinstance(self.fault_code, int)
            and self.fault_code != UNKNOWN_FAULT_CODE   # unreadable, not "no fault"
            and 0 <= self.power_raw <= MAX_POWER_RAW
        )

    @property
    def drawing(self) -> bool:
        return self.valid and (
            self.status in DRAWING_STATUS or self.power_raw > LOW_POWER_RAW
        )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _faulted(status: Any, fault_code: Any) -> bool:
    return status == FAULT_STATUS or (
        _is_int(fault_code) and fault_code not in (0, UNKNOWN_FAULT_CODE)
    )


def _parse_saved(saved: Any) -> Intent | None:
    """Validated Intent from persisted state, or None if malformed."""
    if not isinstance(saved, dict) or saved.get("schema") != SCHEMA:
        return None
    flags = [saved.get(k) for k in ("enabled", "safety_latched", "stop_fallback")]
    if not all(isinstance(f, bool) for f in flags):
        return None
    power, current, rev = (saved.get(k) for k in ("power_raw", "current_raw", "revision"))
    if power is not None and not (_is_int(power) and 0 <= power <= SAVED_POWER_RAW_MAX):
        return None
    if current is not None and not (
        _is_int(current) and MIN_CURRENT_RAW <= current <= MAX_CURRENT_RAW
    ):
        return None
    if not (_is_int(rev) and rev >= 0):
        return None
    cause = saved.get("latch_cause")
    if not flags[1]:
        cause = None
    elif not isinstance(cause, str) or cause not in LATCH_RANK:   # 3.1.1 saved only comms_latch
        cause = "comms" if saved.get("comms_latch") is True else "hard"  # unclassified: manual only
    return Intent(flags[0], power, current, rev, flags[1], flags[2], cause)


def _parse_releases(saved: dict, wall: float, now: float, latched: bool = False) -> list[float]:
    """Saved release epochs as ``now``-clock times, oldest first. Only finite
    numbers from the last RELEASE_HOLD_MAX_S and at most a minute ahead (a
    wrong clock) count; anything malformed is dropped, never raises. A
    restored latch continues the streak these belong to, so then every finite
    one counts whatever its age, a future one as now."""
    raw = saved.get("latch_releases")
    if not isinstance(raw, list):
        return []
    ages = [wall - t for t in raw if isinstance(t, (int, float))
            and not isinstance(t, bool) and math.isfinite(t)]
    if latched:
        return [now - max(a, 0.0) for a in sorted(ages, reverse=True)][-6:]
    return [now - a for a in sorted(ages, reverse=True) if -60 <= a < RELEASE_HOLD_MAX_S][-6:]


class _PollIO:
    """Poll-only proxy for SnapshotReader.

    Stops further optional/identity reads in the same poll once a transport
    failure (not a Modbus refusal) occurs or the poll budget has elapsed, so a
    failing link cannot stack four sequential 5 s timeouts (~22 s) while
    holding the controller lock.
    """

    def __init__(self, io, clock: Callable[[], float], budget: float) -> None:
        self._io = io
        self._clock = clock
        self._budget = budget
        self._failed = False
        self._reads = 0
        self._deadline = 0.0

    def begin(self) -> None:
        self._failed = False
        self._reads = 0
        self._deadline = self._clock() + self._budget

    async def read(self, address: int, count: int) -> tuple[int, ...]:
        if self._reads > 0 and (self._failed or self._clock() >= self._deadline):
            raise TransportError("poll aborted to release controller lock")
        self._reads += 1
        try:
            return await self._io.read(address, count)
        except CommandRefused:
            raise
        except TransportError:
            self._failed = True
            raise

    async def write(self, address: int, value: int) -> None:
        await self._io.write(address, value)

    async def close(self) -> None:
        await self._io.close()


class ChargingController:
    """Sole writer to the charger. All methods run on the event loop."""

    def __init__(
        self,
        io,
        *,
        persist: Callable[[dict], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        confirmation_timeout: float = 10.0,
        start_confirmation_timeout: float = 45.0,
        starting_timeout: float = 60.0,
        retry_interval: float = 3.0,
        pause_confirmation_timeout: float = 30.0,
        telemetry_grace: float = 20.0,
        persist_timeout: float = 10.0,
        poll_budget: float = POLL_BUDGET_S,
        read_snapshot: Callable[[Any], Awaitable[dict]] | None = None,
    ) -> None:
        self._poll_io: _PollIO | None = None
        if read_snapshot is None:
            self._poll_io = _PollIO(io, clock, poll_budget)
            reader = SnapshotReader(self._poll_io, clock=clock)
            read_snapshot = lambda _io: reader.async_read()  # noqa: E731
        self._io = io
        self._persist = persist
        # A save that hangs must not hold the lock (and the heartbeat) hostage.
        self._persist_timeout = persist_timeout
        self._clock = clock
        self._wall = wall_clock          # only to save release times across restarts
        self._sleep = sleep
        self._timeout = confirmation_timeout
        # Firmware 1.8 takes 11-19 s from the nonzero write to a visible session.
        self._start_timeout = start_confirmation_timeout
        # Status 2 confirms a start but must progress within this bound.
        self._starting_timeout = starting_timeout
        self._starting_since: float | None = None
        self._retry = retry_interval
        # A car may keep drawing for a while after zero power; Stop only after this.
        self._pause_timeout = pause_confirmation_timeout
        # Single lost reads must not interrupt a charge; keep below the ~60 s expiry.
        self._grace = telemetry_grace
        self._bad_since: float | None = None
        self._bad_count = 0
        self._good_first: _Evidence | None = None   # recovery candidate
        self._hold_since: float | None = None       # recovery hold start (_op_refresh)
        self._cap_at: float | None = None           # last acknowledged positive power cap write
        self._next_cap_resend = 0.0                 # see _keep_cap_alive
        self._cap_zero_confirmed = False            # protective cap-ack zero confirmed on wire
        self._next_safety_try = 0.0
        # 0x3005 / 0x3006 values the user set through the number entities;
        # setup re-asserts these and uses 60 s / 6 A only where none was set.
        self._user_safety: dict[int, int] = {}
        self._persisted = True
        # Latest intent not yet durable; retried from the refresh loop.
        self._persist_pending = False
        self._persist_error: str | None = None
        self._saved_revision = -1
        # Pause released by a confirmed unplug: see _track_unplug.
        self._released = False
        self._unplug_first: float | None = None
        self._max_power: int | None = None       # device capability (0x1011)
        self._max_current: int | None = None     # device capability (0x1013)
        # Current limit written for the last enable when none was saved:
        # (raw value, confirmed by read-back). Reporting only.
        self._enable_current: tuple[int, bool] | None = None
        self._work_mode: int | None = None       # last decoded 0x3000, kept across failed reads
        self._mismatch_since: float | None = None
        self._mismatch_count = 0
        self._link_ok_since: float | None = None  # latch release timer
        self._stop_ok_since: float | None = None  # stop fallback clear timer
        self._releases: list[float] = []         # auto-release times of this streak (clock)
        self._wake = asyncio.Event()             # refresh interval shortened
        self._read_snapshot = read_snapshot
        self._intent = Intent()
        self._lock = asyncio.Lock()
        self._protect: set[str] = set()   # reasons forcing wire zero
        self._degraded: set[str] = set()  # visible, not (yet) protective
        self._lite = False                # Lite Wi-Fi mode (set_lite_mode)
        self._normal_timing: tuple[float, float] | None = None
        self._initialized = False
        self._closing = False
        self._busy = 0
        # Session provenance for positive writes (see _note_session).
        self._last_obs: _Evidence | None = None  # latest valid observation
        self._await_plug = False                 # explicit enable staged unplugged
        self._commands = 0                       # explicit commands in flight
        # (power, current, revision) last authorized for background refresh.
        self._authorized: tuple | None = None
        self._tasks: set[asyncio.Task] = set()
        self._correction: asyncio.Task | None = None
        self._loop_task: asyncio.Task | None = None
        self._validity: int | None = None
        self._validity_at: float | None = None   # clock of the last 0x3005 seen
        self._last_refusal: tuple[int, int | None] | None = None
        self._last_error: str | None = None
        self.data: dict = {}
        self._counters = dict.fromkeys(
            (
                "refreshes", "refresh_failures", "confirmations",
                "unknown_outcomes", "refusals", "stop_fallbacks",
                "implicit_resume_corrections", "superseded", "persist_failures",
                "start_commands",
            ),
            0,
        )

    # ── read-only views ──────────────────────────────────────────────────
    @property
    def intent_enabled(self) -> bool:
        return self._intent.enabled

    @property
    def desired_power_raw(self) -> int | None:
        return self._intent.power_raw

    @property
    def desired_current_raw(self) -> int | None:
        return self._intent.current_raw

    @property
    def phase(self) -> str:
        i = self._intent
        if not self._initialized:
            return "initializing"
        if i.safety_latched or _REASON_SAFETY in self._protect:
            return "faulted"
        if i.stop_fallback:
            return "stopped"
        if _REASON_TELEMETRY in self._protect or _REASON_CAP_ACK in self._protect:
            return "uncertain"
        if self._busy:
            return "applying"
        if not i.enabled:
            return "paused"
        if i.power_raw is not None and i.power_raw < MIN_ENABLE_POWER_RAW:
            return "paused_below_minimum"
        return "enabled"

    @property
    def latch_cause(self) -> str | None:
        return self._intent.latch_cause if self._intent.safety_latched else None

    @property
    def needs_human(self) -> bool:
        """Hard latch: it never auto-releases, only an explicit enable helps."""
        return self.latch_cause == "hard"

    def _latch_release_in(self) -> float | None:
        """Healthy seconds still needed before the latch auto-releases; None
        when not latched, hard, or the healthy timer is not running."""
        since = self._link_ok_since
        if since is None or not self._intent.safety_latched or self.needs_human:
            return None
        return max(0.0, self._release_hold(self.latch_cause) - (self._clock() - since))

    @property
    def diagnostics(self) -> dict:
        transport = getattr(self._io, "counters", None)
        return {
            **(dict(transport) if isinstance(transport, dict) else {}),
            **self._counters,
            "phase": self.phase,
            "revision": self._intent.revision,
            "safety_latched": self._intent.safety_latched,
            "latch_cause": self.latch_cause,
            "needs_human": self.needs_human,
            "latch_release_in": self._latch_release_in(),
            "stop_fallback": self._intent.stop_fallback,
            "protective_reasons": sorted(self._protect),
            "degraded_reasons": sorted(self._degraded),
            "authorized": self._authorized,
            "reported_time_validity": self._validity,
            "refresh_interval": self._refresh_interval(),
            "lite_mode": self._lite,
            "last_error": self._last_error,
            "persist_pending": self._persist_pending,
            "persist_error": self._persist_error,
        }

    def _export_state(self, intent: Intent) -> dict:
        wall, now = self._wall(), self._clock()
        return {
            "schema": SCHEMA, "enabled": intent.enabled, "power_raw": intent.power_raw,
            "current_raw": intent.current_raw, "revision": intent.revision,
            "safety_latched": intent.safety_latched, "stop_fallback": intent.stop_fallback,
            "latch_cause": intent.latch_cause,
            # 3.1.1/3.1.2 read only this: without it a rollback keeps a comms latch forever.
            "comms_latch": intent.safety_latched and intent.latch_cause == "comms",
            # Epoch seconds: the monotonic clock restarts with the process.
            "latch_releases": [round(wall - (now - t), 1) for t in self._releases],
            "user_time_validity_s": self._user_safety.get(REG_TIME_VALIDITY),
            "user_default_current_raw": self._user_safety.get(REG_DEFAULT_CURRENT),
        }

    def export_state(self) -> dict:
        return self._export_state(self._intent)

    # ── Lite Wi-Fi mode (experimental) ───────────────────────────────────
    def set_lite_mode(self, on: bool) -> None:
        """Fewer requests and a longer reply wait; may be switched live."""
        if on == self._lite:
            return
        self._lite = on
        set_timing = getattr(self._io, "set_timing", None)
        if set_timing is None:
            return
        if on:
            self._normal_timing = set_timing(LITE_REPLY_TIMEOUT, LITE_MESSAGE_INTERVAL)
        elif self._normal_timing is not None:
            set_timing(*self._normal_timing)

    def _lite_idle(self) -> bool:
        """Nothing to write and nothing can start by itself: the pause was
        released by a confirmed unplug and the charger is in Controlled mode.
        In Plug&Charge (or an unknown mode) a car plugging in starts at once,
        so the normal cadence stays."""
        return (
            self._lite and self._released and self._work_mode == CONTROLLED_MODE
            and not self._intent.safety_latched and not self._protect
            and not self._commands and not self._persist_pending
            and self._bad_count == 0 and self._validity is not None
            and self._last_obs is not None and self._last_obs.cc_status == 0
        )

    # ── derived wire values ──────────────────────────────────────────────
    def _explicit_zero(self) -> bool:
        """Intent itself asks for no charging (as opposed to a protective zero)."""
        i = self._intent
        return (
            not i.enabled
            or i.safety_latched
            or (i.power_raw is not None and i.power_raw < MIN_ENABLE_POWER_RAW)
        )

    def _wire(self) -> tuple[int | None, int | None]:
        """(power, current) the latest intent wants on the wire; None = don't write."""
        i = self._intent
        if i.stop_fallback or self._released:
            return None, None
        if self._explicit_zero() or self._protect:
            return 0, None
        return i.power_raw, i.current_raw

    def _effective_validity(self) -> float:
        v = self._validity
        if _is_int(v) and v > 0:
            return float(min(v, FIRMWARE_EXPIRY_S))
        return float(FIRMWARE_EXPIRY_S)

    def _cap_ack_limit(self) -> float:
        return self._effective_validity() * CAP_ACK_LIMIT_S / FIRMWARE_EXPIRY_S

    def _telemetry_grace(self) -> float:
        return self._grace * self._effective_validity() / FIRMWARE_EXPIRY_S

    def _refresh_interval(self) -> float:
        v = self._validity
        if not _is_int(v) or v <= 0:
            return min(self._retry, MAX_REFRESH_S)
        return min(min(v, FIRMWARE_EXPIRY_S) / 3, MAX_REFRESH_S)

    # ── intent changes ───────────────────────────────────────────────────
    async def _update(self, **changes) -> Intent:
        self._intent = replace(
            self._intent, revision=self._intent.revision + 1, **changes
        )
        self._persisted = await self._save_intent()
        return self._intent

    def _rollback(self, before: Intent, changes: dict[str, Any]) -> None:
        """Put back changed fields if nothing newer has replaced them."""
        undo = {k: getattr(before, k) for k, v in changes.items()
                if getattr(self._intent, k) == v}
        if undo:
            self._intent = replace(self._intent, revision=self._intent.revision + 1, **undo)

    async def _update_positive(self, **changes) -> Intent:
        """``_update`` for a change that may allow more output (enable, higher
        limit). Output-raising changes are persisted *before* publishing to
        ``self._intent``, so the background refresh loop can never observe or
        write an unsaved higher cap or enable. Protective changes use ``_update``."""
        before = self._intent
        candidate = replace(before, revision=before.revision + 1, **changes)
        if not self._raises_output(before, candidate):
            return await self._update(**changes)
        saved = await self._save_state(
            self._export_state(candidate), mark_pending=False
        )
        self._persisted = saved
        if not saved:
            err = self._persist_error or "change could not be saved; not applied"
            # Bump past the failed candidate revision and persist the rolled-back
            # intent (marking pending so the refresh loop retries if storage is
            # still down), ensuring a partial or late-landing write cannot
            # resurrect the rejected enable/increase across a restart.
            self._intent = replace(
                self._intent,
                revision=max(self._intent.revision, candidate.revision) + 1,
            )
            self._persisted = await self._save_intent()
            # A timed-out write may still land after this one: save once more
            # from the refresh loop so the rolled-back intent is written last.
            self._persist_pending = True
            raise ControlError(err)
        if self._intent != before:
            # Something newer (e.g. pause or fault latch) landed while the
            # candidate save was in flight: re-save the newer intent so disk
            # does not hold the stale candidate, and drop this increase.
            self._intent = replace(
                self._intent,
                revision=max(self._intent.revision, candidate.revision) + 1,
            )
            self._persisted = await self._save_intent()
            if self._latched_worse_since(before):
                raise ControlError(self._last_error or "charger fault; output latched to zero")
            raise _Superseded
        self._intent = candidate
        self._saved_revision = max(self._saved_revision, candidate.revision)
        if self._persist_error is not None:
            _LOGGER.info("FoxESS charging intent saving works again")
        self._persist_pending, self._persist_error = False, None
        return self._intent

    @staticmethod
    def _raises_output(before: Intent, after: Intent) -> bool:
        def allowed(i: Intent) -> int:
            if not i.enabled or i.safety_latched or i.stop_fallback or i.power_raw is None:
                return 0
            return i.power_raw if i.power_raw >= MIN_ENABLE_POWER_RAW else 0

        if allowed(after) > allowed(before):
            return True
        if not allowed(after):
            return False
        if _is_int(before.current_raw) and after.current_raw is None:
            return True
        return _is_int(after.current_raw) and _is_int(before.current_raw) \
            and after.current_raw > before.current_raw

    async def _save_state(self, state: dict, *, mark_pending: bool = True) -> bool:
        """Persist ``state``; when ``mark_pending`` is True, failures mark the
        current intent pending so the refresh loop retries. Never blocks
        protective writes."""
        if self._persist is None:
            return True
        rev = state["revision"]
        try:
            await asyncio.wait_for(
                self._persist(state), self._persist_timeout)
        except Exception as err:  # noqa: BLE001 - never block protective writes
            if self._persist_error is None:   # log the first failure, not every retry
                _LOGGER.exception("Could not persist charging intent")
            if mark_pending:
                self._persist_pending = True
            self._persist_error = f"intent revision {rev} not saved: {err}"
            self._counters["persist_failures"] += 1
            return False
        if mark_pending:
            self._saved_revision = max(self._saved_revision, rev)
            if self._saved_revision >= self._intent.revision:
                if self._persist_error is not None:
                    _LOGGER.info("FoxESS charging intent saving works again")
                self._persist_pending, self._persist_error = False, None
        return True

    async def _save_intent(self) -> bool:
        """Persist the current intent; on failure mark it pending so the
        refresh loop keeps retrying. Never blocks protective writes."""
        return await self._save_state(self.export_state(), mark_pending=True)

    def _require_ready(self) -> None:
        if self._closing:
            raise ControlError("controller is closed")
        if not self._initialized:
            raise ControlError("controller is not initialized")

    # ── task ownership ───────────────────────────────────────────────────
    def _spawn(self, factory: Callable[[], Awaitable[Any]]) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(factory())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return task

    def _dec_commands(self) -> None:
        self._commands -= 1

    def _spawn_command(self, factory: Callable[[], Awaitable[Any]]) -> asyncio.Task:
        """Spawn an explicit command, counting it synchronously before yielding
        so queued observations cannot revoke the enable before it starts."""
        self._commands += 1
        started = False

        async def run() -> Any:
            nonlocal started
            started = True
            try:
                return await factory()
            finally:
                self._commands -= 1

        try:
            task = self._spawn(run)
        except BaseException:
            self._commands -= 1
            raise
        task.add_done_callback(lambda _t: None if started else self._dec_commands())
        return task

    async def _run(self, factory: Callable[[], Awaitable[Any]]) -> Any:
        """Run controller work so that cancelling the caller cannot abort it."""
        return await asyncio.shield(self._spawn(factory))

    # ── wire primitives (lock must be held) ──────────────────────────────
    def _check(self, wire: tuple | None) -> None:
        if wire is not None and self._wire() != wire:
            raise _Superseded

    async def _read(self, address: int, count: int = 1) -> tuple[int, ...] | None:
        try:
            regs = await self._io.read(address, count)
        except Exception:  # noqa: BLE001 - any read failure is a missing observation
            return None
        return tuple(regs) if regs is not None and len(regs) >= count else None

    async def _read_status(self) -> _Evidence:
        """One contiguous read of 0x1000..0x101B: status, connector, power,
        lock and the fault code come from the same frame. If the block (and
        with it the fault register) cannot be read, the observation is
        invalid and goes through the telemetry grace like any other."""
        regs = await self._read(REG_STATUS_BLOCK_START, STATUS_READ_COUNT)
        if regs is None:
            return _Evidence(None, None, None, None, self._clock())
        code = regs[FAULT_OFFSET] << 16 | regs[FAULT_OFFSET + 1]
        return _Evidence(
            regs[3], regs[5], regs[14], regs[15], self._clock(), code,
            cp_status=regs[4], stop_reason=regs[2],
        )

    async def _send(self, address: int, value: int, wire: tuple | None) -> bool:
        """Dispatch one write; the latest-intent check is the last step before I/O.
        True if the charger acknowledged it (a normal Modbus reply)."""
        self._check(wire)
        try:
            await self._io.write(address, value)
        except UnknownOutcome:
            self._counters["unknown_outcomes"] += 1
        except asyncio.CancelledError:
            # The write may still have applied; the next operation reads back.
            self._counters["unknown_outcomes"] += 1
            raise
        except CommandRefused as err:
            self._counters["refusals"] += 1
            self._last_refusal = (address, err.code)
        except Exception as err:  # noqa: BLE001 - outcome unknown; read-back decides
            self._last_error = f"write 0x{address:04X}: {err}"
        else:
            if address == REG_MAX_CHARGING_POWER:
                self._cap_at = self._clock() if value else None   # an acked zero cannot lapse
            return True
        return False

    async def _send_setpoint(self, address: int, value: int, wire) -> tuple[bool, bool]:
        """One refresh write: (acknowledged, permanently refused)."""
        refusals = self._counters["refusals"]
        acked = await self._send(address, value, wire)
        refused = (
            self._counters["refusals"] > refusals
            and self._last_refusal is not None
            and self._last_refusal[1] in _PERMANENT_REFUSALS
        )
        return acked, refused

    async def _send_setpoints_lite(self, steps, wire) -> dict[int, tuple]:
        """Lite mode: all writes first, then one read through 0x3005 as the
        read-back of every one of them. {address: (acked, refused, back)};
        ``back`` is None for all if that read fails."""
        sent = {}
        for address, value in steps:
            sent[address] = await self._send_setpoint(address, value, wire)
        first = steps[0][0]
        regs = await self._read(first, REG_TIME_VALIDITY - first + 1)
        if regs is not None:
            self._set_validity(regs[REG_TIME_VALIDITY - first])
        return {
            address: (*result, None if regs is None else regs[address - first:])
            for address, result in sent.items()
        }

    async def _write_once(self, address: int, value: int, wire: tuple | None) -> bool:
        sent = self._clock()
        acked = await self._send(address, value, wire)
        regs = await self._read(address)
        ok = regs is not None and regs[0] == value
        if ok and not acked and address == REG_MAX_CHARGING_POWER:
            # No reply but the read-back shows the value: a zero is in force; a
            # positive starts the cap clock if none runs, never extends one.
            self._cap_at = (self._cap_at or sent) if value else None
        return ok

    async def _write_confirmed(
        self, address: int, value: int, wire: tuple | None, deadline: float
    ) -> None:
        while not await self._write_once(address, value, wire):
            if self._clock() >= deadline:
                raise ControlError(f"0x{address:04X}={value} not confirmed by read-back")
            await self._sleep(min(self._retry, max(0.0, deadline - self._clock())))

    def _note_telemetry(self, ev: _Evidence) -> bool:
        """Track telemetry validity; True if the protective state changed.

        Protective zero starts only after telemetry has been invalid for at
        least ``telemetry_grace`` across two or more consecutive observations.
        It ends only after two consecutive valid observations that agree on
        status and connector, at least OBSERVATION_GAP_S apart: one good
        frame inside an unstable burst is not recovery.
        """
        before = _REASON_TELEMETRY in self._protect
        if ev.valid:
            self._bad_since, self._bad_count = None, 0
            first = self._good_first
            if not before:
                self._good_first = None
            elif (
                first is not None
                and (first.status, first.cc_status) == (ev.status, ev.cc_status)
            ):
                if ev.at - first.at >= OBSERVATION_GAP_S:
                    self._good_first = None
                    self._protect.discard(_REASON_TELEMETRY)
                    self._hold_since = None
            else:
                self._good_first = ev
        else:
            self._good_first = None
            self._bad_count += 1
            if self._bad_since is None:
                self._bad_since = ev.at
            if self._bad_count >= 2 and ev.at - self._bad_since >= self._telemetry_grace():
                self._protect.add(_REASON_TELEMETRY)
        return before != (_REASON_TELEMETRY in self._protect)

    async def _note_fault(self, ev: _Evidence, fault_code: Any = None) -> bool:
        """Latch on a hard fault (status 6 or a known nonzero fault code) and
        put zero on the wire at once. Fault evidence stands on its own: an
        unknown connector or power field in the same frame does not mask it.
        The refresh loop keeps re-sending the zero; clearing the fault does
        not resume charging, only an explicit enable does. True if the latch
        was newly set."""
        if not _faulted(ev.status, fault_code):
            return False
        # Status 6 alone or only self-clearing bits may release; anything else
        # (or an unreadable code) is hard.
        cause = "fault" if _is_int(fault_code) and fault_code != UNKNOWN_FAULT_CODE \
            and not fault_code & ~SELF_CLEARING_FAULT_MASK else "hard"
        if not self._worse(cause):
            return False
        self._last_error = f"charger fault (status {ev.status}, fault code {fault_code})"
        _LOGGER.error("FoxESS %s; output latched to zero", self._last_error)
        await self._latch_fault(cause)
        return True

    def _clear_cap_ack(self) -> None:
        self._protect.discard(_REASON_CAP_ACK)
        self._cap_zero_confirmed = False

    def _latched_worse_since(self, before: Intent) -> bool:
        """True if a new or worse latch landed since ``before``."""
        i = self._intent
        return i.safety_latched and (
            not before.safety_latched
            or LATCH_RANK.get(i.latch_cause, 2) > LATCH_RANK.get(before.latch_cause, 2)
        )

    def _worse(self, cause: str) -> bool:
        """True if latching ``cause`` is new or worse than the current latch."""
        i = self._intent
        return not i.safety_latched or LATCH_RANK[cause] > LATCH_RANK.get(i.latch_cause, 2)

    async def _observe(self) -> _Evidence:
        """Fresh status read on a command path, with the same telemetry-grace
        and fault-latch processing as refresh and polling. A new fault latch
        puts zero on the wire before the command goes any further."""
        ev = await self._read_status()
        self._note_telemetry(ev)
        await self._note_fault(ev, ev.fault_code)
        return ev

    def _abort_if_unsafe(self) -> None:
        """Stop a positive command once a fault latched or the telemetry grace
        ran out; the caller revokes with a confirmed zero."""
        if self._intent.safety_latched:
            raise ControlError(self._last_error or "charger fault; output latched to zero")
        if _REASON_TELEMETRY in self._protect:
            raise ControlError("charger status unreadable for the telemetry grace; enable aborted")

    def _session_active(self, ev: _Evidence | None) -> bool:
        return (
            ev is not None and ev.valid and ev.cc_status == 1
            and ev.status in SESSION_STATUS
        )

    async def _note_session(self, ev: _Evidence) -> bool:
        """Enabled intent ends with the session it authorized.

        A valid non-active observation (finished, idle, unplugged, ...) that
        no explicit command is responsible for revokes the enable: charging
        again needs an explicit enable (or a new session after unplug, see
        _track_unplug). An enable staged while unplugged is applied on plug.
        True if the intent was revoked."""
        if not ev.valid:
            return False
        self._last_obs = ev
        i = self._intent
        if not i.enabled or self._explicit_zero() or i.stop_fallback or self._commands:
            return False
        if self._await_plug:
            if ev.cc_status == 1:
                self._await_plug = False
                self._spawn_command(lambda: self._op_apply(enabling=True))   # the staged explicit enable
            return False
        if self._session_active(ev):
            return False
        self._last_error = f"session ended (status {ev.status}); enable revoked"
        _LOGGER.info("FoxESS %s", self._last_error)
        await self._update(enabled=False)
        return True

    async def _note_starting(self, ev: _Evidence) -> bool:
        """Watchdog (lock held): an enabled session stuck in status 2 without
        reaching charging or drawing power is revoked with a confirmed
        zero. True if revoked."""
        i = self._intent
        if not ev.valid or not i.enabled or self._explicit_zero() or i.stop_fallback:
            if ev.valid:
                self._starting_since = None
            return False
        if ev.status != 2 or ev.power_raw > LOW_POWER_RAW:
            self._starting_since = None
            return False
        if self._starting_since is None:
            self._starting_since = ev.at
            return False
        if ev.at - self._starting_since <= self._starting_timeout:
            return False
        self._starting_since = None
        await self._revoke()
        self._last_error = (
            f"charger stuck starting (status 2) for over {self._starting_timeout:.0f} s; "
            "enable revoked"
        )
        _LOGGER.error("FoxESS %s", self._last_error)
        return True

    async def _track_unplug(self, ev: _Evidence) -> bool:
        """Release a user pause on a confirmed unplug (SPEC 5.2).

        An ordinary user pause (or a Stop fallback, which then becomes one)
        belongs to the vehicle that was plugged in. A fault latch is not
        released this way. Two valid cc_status == 0 observations at least OBSERVATION_GAP_S apart
        release it: intent stays off, but zero is no longer asserted and
        resumes are no longer corrected. The next valid session observed
        after replug (e.g. Plug&Charge/RFID) is adopted as enabled with the
        saved power. Invalid or unknown cc_status never counts as unplugged,
        and while the cable stays plugged a paused intent is never resumed.

        Controlled mode is the exception on replug: there the charger is not
        meant to open a session by itself, so nothing is adopted. The first
        valid cc_status == 1 re-arms the pause (True is returned so the zero
        goes back on the wire now) and only an explicit enable charges.
        """
        i = self._intent
        below_min = i.power_raw is not None and i.power_raw < MIN_ENABLE_POWER_RAW
        user_pause = (
            self._explicit_zero()
            and not i.safety_latched
            and _REASON_SAFETY not in self._protect
        )
        if not user_pause or not self._initialized:
            self._released, self._unplug_first = False, None
            return False
        if below_min:
            # A < 1.4 kW cap is never adopted on replug; keep zero refreshed
            # so 0x3002 cannot expire to rated maximum before a new session.
            if self._released:
                self._released, self._unplug_first = False, None
                return True
            if ev.valid and ev.cc_status == 0 and i.stop_fallback:
                if self._unplug_first is None:
                    self._unplug_first = ev.at
                elif ev.at - self._unplug_first >= OBSERVATION_GAP_S:
                    self._unplug_first = None
                    await self._update(stop_fallback=False)
                    return True
            else:
                self._unplug_first = None
            return False
        if self._released:
            if not (ev.valid and ev.cc_status == 1):
                return False
            if self._work_mode is None:
                regs = await self._read(REG_WORK_MODE)
                if regs is not None and regs[0] in WORK_MODE_MAP:
                    self._work_mode = regs[0]
            if self._work_mode != PLUG_AND_CHARGE_MODE:
                self._released = False
                return True
            if ev.status in SESSION_STATUS:
                power = i.power_raw
                if power is None:
                    if self._max_power is None:
                        regs = await self._read(REG_MAX_POWER)
                        if regs is not None and MIN_ENABLE_POWER_RAW <= regs[0] <= MAX_POWER_RAW:
                            self._max_power = regs[0]
                    live = await self._read(REG_MAX_CHARGING_POWER)
                    cap = live[0] if live is not None else None
                    # Match first-install adoption: require both a known device
                    # maximum and a valid live cap read so an unreadable cap can
                    # never be silently raised to rated maximum.
                    if (
                        self._max_power is not None
                        and _is_int(cap)
                        and MIN_ENABLE_POWER_RAW <= cap <= self._max_power
                    ):
                        power = min(cap, SAVED_POWER_RAW_MAX)
                elif power < MIN_ENABLE_POWER_RAW:
                    power = None
                if self._intent.revision != i.revision or not self._released:
                    # A command (pause, limit change, enable) landed during the
                    # reads above: it owns the wire now, never adopt over it.
                    return False
                self._released = False
                if power is None:
                    return True
                try:
                    await self._update_positive(enabled=True, power_raw=power)
                except (ControlError, _Superseded):
                    return True
                self._spawn(self._op_apply)
            return False
        if ev.valid and ev.cc_status == 0:
            if self._unplug_first is None:
                self._unplug_first = ev.at
            elif ev.at - self._unplug_first >= OBSERVATION_GAP_S:
                self._released, self._unplug_first = True, None
                if i.stop_fallback:
                    await self._update(stop_fallback=False)
        else:
            self._unplug_first = None
        return False

    def _note_readback(self, mismatched: bool) -> None:
        """Track refresh read-back mismatches (the charger ignoring our cap)."""
        if not mismatched:
            self._mismatch_since, self._mismatch_count = None, 0
            return
        self._mismatch_count += 1
        if self._mismatch_since is None:
            self._mismatch_since = self._clock()

    def _mismatch_persistent(self) -> bool:
        window = self._effective_validity()
        return (
            self._mismatch_count >= 2
            and self._clock() - self._mismatch_since >= window
        )

    def _set_validity(self, value: int | None, *, seen: bool = True) -> None:
        """``seen``: the value was read back (or a confirmed write), so the
        refresh may skip its own 0x3005 read for a while."""
        before = self._refresh_interval()
        self._validity = value
        if seen:
            self._validity_at = self._clock()
        if self._refresh_interval() < before:
            self._wake.set()

    async def _await_evidence(self, ok, wire, deadline) -> _Evidence | None:
        """Poll fresh status until ``ok(ev)`` twice, OBSERVATION_GAP_S apart."""
        first: float | None = None
        while True:
            self._check(wire)
            ev = await self._observe()
            if ok(ev):
                if first is not None and ev.at - first >= OBSERVATION_GAP_S:
                    return ev
                first = ev.at if first is None else first
            else:
                first = None
            if self._clock() >= deadline:
                return None
            await self._sleep(POLL_STEP_S)

    # ── operations (each runs as an owned task) ──────────────────────────
    async def _op_apply(
        self,
        revision: int | None = None,
        enabling: bool = False,
        *,
        clear_hard_power: int | None = None,
    ) -> CommandResult:
        """Apply the latest intent. A command passes the revision it created: if
        intent moved on since, the latest intent is still applied (a newer
        staged change may not write anything itself) but the command reports
        superseded, never confirmed for a value it did not request."""
        async with self._lock:
            self._busy += 1
            try:
                overtaken = revision is not None and self._intent.revision != revision
                result = await self._apply_locked(
                    enabling,
                    clear_hard_power=clear_hard_power,
                    overtaken=overtaken,
                )
                if overtaken:
                    self._counters["superseded"] += 1
                    return CommandResult("superseded", self._intent.revision)
                return result
            except _Superseded:
                self._counters["superseded"] += 1
                return CommandResult("superseded", self._intent.revision)
            except ControlError as err:
                self._last_error = str(err)
                raise
            finally:
                self._busy -= 1

    async def _apply_locked(
        self,
        enabling: bool = False,
        *,
        clear_hard_power: int | None = None,
        overtaken: bool = False,
    ) -> CommandResult:
        intent, wire = self._intent, self._wire()
        power, current = wire
        if clear_hard_power is not None:
            if overtaken:
                # Overtaken before preflight confirmed a healthy charger frame:
                # keep the hard latch durable if it is still active.
                if self._intent.safety_latched:
                    self._last_error = (
                        "hard fault latch restored: enable overtaken before charger "
                        "confirmed healthy"
                    )
                    await self._latch_fault("hard")
                else:
                    raise _Superseded
            else:
                try:
                    await self._preflight(
                        None,
                        self._clock() + self._start_timeout,
                        enabling,
                        expected_intent=intent,
                        clearing_hard=True,
                    )
                    if self._intent.revision != intent.revision:
                        raise _Superseded
                except ControlError as err:
                    msg = f"hard fault latch restored: {err}"
                    self._last_error = msg
                    await self._latch_fault("hard")
                    try:
                        await self._revoke()
                    except ControlError as revoke_err:
                        # The latch (and any stop_failed cause) is already in
                        # force; keep both reasons in the error, not just one.
                        msg = f"{msg}; {revoke_err}"
                        self._last_error = msg
                    raise ControlError(msg) from err
                except _Superseded:
                    self._last_error = (
                        "hard fault latch restored: enable overtaken before charger "
                        "confirmed healthy"
                    )
                    await self._latch_fault("hard")
                    raise
                self._released = False
                intent = await self._update_positive(
                    enabled=True,
                    power_raw=clear_hard_power,
                    safety_latched=False,
                    stop_fallback=False,
                    latch_cause=None,
                )
                self._clear_cap_ack()
                wire = self._wire()
                power, current = wire
                if not (power or current):
                    if self._explicit_zero() or intent.stop_fallback or self._released:
                        raise _Superseded
                    raise ControlError("protective hold active; enable not applied")
        if intent.stop_fallback:
            ok = lambda ev: (  # noqa: E731
                ev.valid and ev.status in PAUSED_STATUS and ev.power_raw <= LOW_POWER_RAW
            )
            deadline = self._clock() + self._timeout
            first: float | None = None
            while True:
                self._check(wire)
                ev = await self._observe()
                if ev.drawing:
                    await self._stop_sequence()
                    self._counters["confirmations"] += 1
                    return CommandResult("confirmed", self._intent.revision, None)
                if ok(ev):
                    if first is not None and ev.at - first >= OBSERVATION_GAP_S:
                        self._counters["confirmations"] += 1
                        return CommandResult("confirmed", intent.revision, None)
                    first = ev.at if first is None else first
                else:
                    first = None
                if self._clock() >= deadline:
                    raise ControlError("charger status unreadable; pause not confirmed")
                await self._sleep(POLL_STEP_S)
        want_positive = (
            bool(power or current)
            or (enabling and not self._explicit_zero() and not self._released)
        )
        if clear_hard_power is None and want_positive:
            try:
                await self._preflight(
                    wire if (power or current) else None,
                    self._clock() + self._start_timeout,
                    enabling,
                    expected_intent=intent,
                )
                intent, wire = self._intent, self._wire()
                power, current = wire
                if not (power or current):
                    if self._explicit_zero() or intent.stop_fallback or self._released:
                        raise _Superseded
                    raise ControlError("protective hold active; enable not applied")
            except ControlError:
                await self._revoke()
                raise
        self._enable_current = None
        # Only an explicit enable: later limit changes must not add a write.
        if enabling and power and current is None:
            await self._write_rated_current(wire)
        try:
            # Each register gets its own fresh confirmation_timeout window
            # rather than splitting one between them - a slow transaction on
            # the first write must not eat into the second's confirmation
            # budget too.
            if current is not None:
                await self._write_confirmed(
                    REG_MAX_CHARGING_CURRENT, current, wire, self._clock() + self._timeout)
            if power is not None:
                await self._write_confirmed(
                    REG_MAX_CHARGING_POWER, power, wire, self._clock() + self._timeout)
        except ControlError:
            await self._latch_fault("comms")
            if power == 0:
                await self._stop_if_drawing()
            raise
        if power == 0 and self._explicit_zero():
            ok = lambda ev: (  # noqa: E731
                ev.valid and ev.status in PAUSED_STATUS and ev.power_raw <= LOW_POWER_RAW
            )
            pause_deadline = self._clock() + self._pause_timeout
            if await self._await_evidence(ok, wire, pause_deadline) is None:
                await self._stop_sequence()
                self._clear_cap_ack()
                return CommandResult("confirmed", self._intent.revision, None)
            self._clear_cap_ack()
        elif power or current:     # None = nothing written: never confirm (or Start) a session
            try:
                started = await self._confirm_session(
                    wire, self._clock() + self._start_timeout, enabling
                )
            except ControlError:
                await self._revoke()
                raise
            if not started:
                self._await_plug = True
                return CommandResult("staged", intent.revision, power)  # unplugged
            self._await_plug = False
            self._authorized = (power, current, intent.revision)
            ev = self._last_obs
            if ev is not None and ev.status == 2 and self._starting_since is None:
                self._starting_since = ev.at    # watchdog counts from confirmation
        self._counters["confirmations"] += 1
        return CommandResult("confirmed", intent.revision, power)

    async def _write_rated_current(self, wire) -> None:
        """An enable with no saved current limit still writes 0x3001.

        The protocol document (V1.06, 2.37/2.38) starts a session from the
        connect or finish state once the current limit and the power limit
        have both been set non-zero, so a power write alone may not start
        one. The value written is the charger's own maximum (0x1013), which
        is what 0x3001 holds by default and reverts to anyway: it adds no
        cap and raises nothing. It is not saved as intent and not refreshed.
        Best effort: one attempt, and a failure only shows in the enable's
        own outcome, because no limit the user asked for depends on it."""
        if self._max_current is None:
            regs = await self._read(REG_MAX_CURRENT)
            if regs is not None and MIN_CURRENT_RAW <= regs[0] <= MAX_CURRENT_RAW:
                self._max_current = regs[0]
        if self._max_current is None:
            _LOGGER.warning(
                "FoxESS maximum current (0x1013) unreadable; enabling with the "
                "power limit only")
            return
        confirmed = await self._write_once(
            REG_MAX_CHARGING_CURRENT, self._max_current, wire)
        self._enable_current = (self._max_current, confirmed)
        if not confirmed:
            _LOGGER.warning(
                "FoxESS current limit %.1f A not confirmed by read-back; "
                "continuing with the power limit", self._max_current / 10)

    async def _preflight(
        self,
        wire,
        deadline,
        enabling: bool = True,
        *,
        expected_intent: Intent | None = None,
        clearing_hard: bool = False,
    ) -> None:
        """Before any positive write: a fresh valid, fault-free frame. An
        unplugged cable passes (the enable is then staged); a refusing status,
        a fault, or no valid frame within the telemetry grace raises. When
        telemetry protection is already active on entry, valid frames may
        complete the two-frame recovery before continuing."""
        while True:
            self._check(wire)
            if clearing_hard:
                if (
                    expected_intent is not None
                    and self._intent.revision != expected_intent.revision
                ):
                    raise _Superseded
            elif wire is None and expected_intent is not None:
                i = self._intent
                if (
                    self._explicit_zero()
                    or i.stop_fallback
                    or self._released
                    or (i.power_raw, i.current_raw) != (
                        expected_intent.power_raw, expected_intent.current_raw
                    )
                ):
                    raise _Superseded
            ev = await self._observe()
            if clearing_hard:
                if (
                    expected_intent is not None
                    and self._intent.revision != expected_intent.revision
                ):
                    raise _Superseded
                if _faulted(ev.status, ev.fault_code):
                    raise ControlError(
                        f"charger fault (status {ev.status}, fault code {ev.fault_code})"
                    )
                if not ev.valid and _REASON_TELEMETRY in self._protect:
                    raise ControlError(
                        "charger status unreadable for the telemetry grace; enable aborted"
                    )
            elif self._intent.safety_latched or not ev.valid:
                self._abort_if_unsafe()
            if ev.valid and ev.status in REFUSING_STATUS:
                raise ControlError(f"charger refuses to charge (status {ev.status})")
            # A limit change is not an enable: a positive write to a finished
            # session can reopen it, so it needs the session still active.
            if ev.valid and not enabling and not self._session_active(ev):
                raise ControlError("charging session ended; limit change not applied")
            if ev.valid and _REASON_TELEMETRY not in self._protect:
                return
            if self._clock() >= deadline:
                raise ControlError("no valid charger status; enable not applied")
            await self._sleep(POLL_STEP_S)

    async def _controlled_mode(self) -> bool:
        """Whether the charger is in Controlled mode, from a fresh read of
        0x3000; if that fails, from the last value a poll decoded."""
        regs = await self._read(REG_WORK_MODE)
        if regs is not None and regs[0] in WORK_MODE_MAP:
            self._work_mode = regs[0]
        return self._work_mode == CONTROLLED_MODE

    async def _confirm_session(
        self, wire, deadline, enabling: bool = True,
    ) -> bool:
        """True once a session is seen; False if the cable is definitely unplugged
        (explicit/staged enables only).

        For an explicit enable (or a staged one applied on plug-in) with the
        positive limits already confirmed: in Controlled mode, a valid frame
        showing the cable connected and no session gets 0x4001 Start, re-sent
        every START_RETRY_S while waiting. The outcome of the Start write
        itself is not judged (refused = a session is already opening); only
        the status decides.

        A non-enabling limit change never sends Start and never stages for
        plug-in: if a valid frame shows the session ended or unplugged, it
        raises so the caller revokes instead."""
        controlled = await self._controlled_mode() if enabling else False
        next_start = self._clock()
        starts = refused = 0
        refusal_code: int | None = None
        while True:
            self._check(wire)
            ev = await self._observe()
            self._abort_if_unsafe()
            if ev.valid:
                self._last_obs = ev
            if ev.valid and ev.status in REFUSING_STATUS:
                raise ControlError(f"charger refuses to charge (status {ev.status})")
            if ev.valid and ev.cc_status == 1 and ev.status in SESSION_STATUS:
                await self._keep_cap_alive(wire)
                return True
            if ev.valid and not enabling:
                raise ControlError("charging session ended; limit change not applied")
            if ev.valid and ev.cc_status == 0:
                return False
            if ev.valid:
                await self._keep_cap_alive(wire)
            if (
                controlled and ev.valid and ev.status in STOPPED_STATUS
                and self._clock() >= next_start
            ):
                next_start = self._clock() + START_RETRY_S
                self._counters["start_commands"] += 1
                before = self._counters["refusals"]
                await self._send(REG_CHARGING_CONTROL, START_COMMAND, wire)
                starts += 1
                if self._counters["refusals"] > before:
                    refused += 1
                    if self._last_refusal and self._last_refusal[0] == REG_CHARGING_CONTROL:
                        refusal_code = self._last_refusal[1]
                continue    # look again right away: Start usually shows at once
            if self._clock() >= deadline:
                raise ControlError(
                    self._start_failure(ev, wire, starts, refused, refusal_code))
            await self._sleep(POLL_STEP_S)

    async def _keep_cap_alive(self, wire) -> None:
        """With slow replies the wait for a session plus the next refresh can
        outlast the ~60 s firmware expiry, so re-send a power cap that is one
        refresh interval old (at most once per retry interval if unanswered)."""
        now = self._clock()
        if (wire[0] and self._cap_at is not None and now >= self._next_cap_resend
                and now - self._cap_at >= self._refresh_interval()):
            await self._send(REG_MAX_CHARGING_POWER, wire[0], wire)
            self._next_cap_resend = self._clock() + self._retry

    def _start_failure(self, ev: _Evidence, wire: tuple, starts: int, refused: int,
                       refusal_code: int | None) -> str:
        """Why an enable saw no session, with what the charger last reported
        so the message can be acted on without a diagnostics download."""
        def named(value, names) -> str:
            return f"{value} ({names[value]})" if value in names else f"{value}"

        reason = WORK_MODE_ERRORS.get(
            self._work_mode, "no active charging session after enable")
        if self._work_mode == CONTROLLED_MODE:
            start = f"Start sent {starts}x, {refused} refused"
            if refused:
                start += f" (Modbus exception {refusal_code})"
        else:
            start = "Start not sent (only sent in Controlled mode)"
        power = f"{ev.power_raw / 10:.1f} kW" if _is_int(ev.power_raw) else f"{ev.power_raw}"
        limit_power, limit_current = wire
        limits = f"{limit_power / 10:.1f} kW" if _is_int(limit_power) else "no power limit"
        if _is_int(limit_current):
            limits += f", {limit_current / 10:.1f} A"
        elif self._enable_current is not None:
            value, confirmed = self._enable_current
            limits += f", {value / 10:.1f} A (charger maximum, none saved"
            limits += ")" if confirmed else "; not confirmed)"
        else:
            limits += ", no current limit"
        detail = (
            f"limits written {limits}; "
            f"work mode {named(self._work_mode, WORK_MODE_MAP)}, "
            f"status {named(ev.status, STATUS_MAP)}, "
            f"pilot {named(ev.cp_status, CP_STATUS_MAP)}, "
            f"cable {ev.cc_status}, power {power}, "
            f"stop reason {named(ev.stop_reason, STOP_REASON_MAP)}; {start}"
        )
        _LOGGER.warning("FoxESS enable saw no session: %s", detail)
        return f"{reason} [{detail}]"

    async def _stop_sequence(self) -> None:
        """Zero power did not stop charging: 0x4001 Stop, confirmed, then latch."""
        self._counters["stop_fallbacks"] += 1
        deadline = self._clock() + self._timeout
        heard = False  # any valid frame during the attempt (else it was a link outage)

        def stopped(ev: _Evidence) -> bool:
            nonlocal heard
            heard = heard or ev.valid
            return ev.valid and ev.status in STOPPED_STATUS and ev.power_raw <= LOW_POWER_RAW

        # Stop is re-sent every retry interval until a stopped frame is seen;
        # the two-frame evidence is NOT reset by a re-send, so one slow (5 s)
        # status read cannot make a honoured Stop look failed.
        first: float | None = None
        next_send = self._clock()
        while True:
            if first is None and self._clock() >= next_send:
                if not self._explicit_zero():
                    raise _Superseded  # user re-enabled meanwhile: do not stop
                await self._send(REG_CHARGING_CONTROL, STOP_COMMAND, None)
                next_send = self._clock() + self._retry
            ev = await self._observe()
            if stopped(ev):
                if first is not None and ev.at - first >= OBSERVATION_GAP_S:
                    # Stop worked: the latch keeps its cause; stop_failed is only
                    # for a charger heard drawing through zero and Stop (below).
                    await self._update(stop_fallback=True)
                    return
                first = ev.at if first is None else first
            else:
                first = None
            # A first stopped frame gets its second one even past the deadline
            # (slow replies): that frame either confirms it or clears it.
            if self._clock() >= deadline and first is None:
                # Never heard the charger = link outage, not a failed stop: the
                # latch may release once the link is healthy (see _note_link_health).
                await self._latch_fault("stop_failed" if heard else "comms")
                raise ControlError("charging did not stop after zero power and Stop")
            await self._sleep(POLL_STEP_S)

    async def _stop_if_drawing(self) -> None:
        """A zero setpoint could not be confirmed (ignored, refused or not
        readable back). 0x4001 Stop is an independent path: use it UNLESS a
        VALID frame already shows what Stop would achieve (a stopped status,
        not drawing). A dropped read counts as "maybe drawing", and so does
        status 4 (paused by the vehicle): its session is still open and,
        with the zero unconfirmed, the car may resume at the old cap."""
        if self._intent.stop_fallback:
            return
        ev = await self._observe()
        idle = (
            ev.valid
            and ev.status in STOPPED_STATUS
            and ev.power_raw <= LOW_POWER_RAW
        )
        if not idle:
            await self._stop_sequence()

    async def _revoke(self) -> None:
        """A positive command failed: withdraw the authorization and put a
        confirmed zero on the wire, so nothing starts later by itself."""
        self._await_plug = False
        await self._update(enabled=False)
        try:
            await self._write_confirmed(
                REG_MAX_CHARGING_POWER, 0, None, self._clock() + self._timeout
            )
        except ControlError:
            await self._latch_fault("comms")
            await self._stop_if_drawing()

    async def _latch_fault(self, cause: str) -> None:
        """Latch the fault and make one protective zero attempt.

        ``cause`` (a LATCH_RANK key) decides if and when _note_link_health
        may release it; an existing latch only ever gets a worse cause.

        Protection comes before durability: the latch takes effect in memory
        and the zero is sent before the (bounded) save, so a slow store can
        never hold the zero back."""
        i = self._intent
        newly = self._worse(cause)
        if newly and not i.safety_latched and self._releases \
                and self._clock() - self._releases[-1] >= RELEASE_HOLD_MAX_S:
            self._releases = []           # quiet long enough: a new streak
        if newly:
            self._link_ok_since = None
            self._intent = replace(
                i, revision=i.revision + 1, safety_latched=True, latch_cause=cause
            )
        if not self._intent.stop_fallback:
            try:
                await self._write_once(REG_MAX_CHARGING_POWER, 0, None)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Protective zero write failed")
        if newly:
            self._persisted = await self._save_intent()

    async def _configure_safety(self, deadline: float) -> None:
        """Write 60 s validity and 6 A fallback with read-back (lock held).

        `deadline` is an overall ceiling, not a budget split between the two
        registers: each gets its own fresh confirmation_timeout window
        (still capped by `deadline`, so the single-shot periodic-refresh
        caller passing `self._clock()` still gets exactly one attempt per
        register, no retries).
        """
        target_validity = self._user_safety.get(REG_TIME_VALIDITY, SAFETY_VALIDITY_S)
        try:
            validity_deadline = min(deadline, self._clock() + self._timeout)
            while True:
                self._last_refusal = None
                if await self._write_once(REG_TIME_VALIDITY, target_validity, None):
                    # Acknowledged, not read back: the refresh still reads it.
                    self._set_validity(target_validity, seen=False)
                    break
                if self._last_refusal == (REG_TIME_VALIDITY, MODBUS_ILLEGAL_DATA_VALUE):
                    if await self._accept_fixed_validity():
                        break
                    raise ControlError(
                        f"0x{REG_TIME_VALIDITY:04X}={target_validity} refused "
                        f"(Modbus exception {MODBUS_ILLEGAL_DATA_VALUE})"
                    )
                if self._clock() >= validity_deadline:
                    raise ControlError(
                        f"0x{REG_TIME_VALIDITY:04X}={target_validity} not confirmed by read-back"
                    )
                await self._sleep(
                    min(self._retry, max(0.0, validity_deadline - self._clock()))
                )
            await self._write_confirmed(
                REG_DEFAULT_CURRENT,
                self._user_safety.get(REG_DEFAULT_CURRENT, SAFETY_FALLBACK_CURRENT_RAW),
                None, min(deadline, self._clock() + self._timeout))
        except ControlError as err:
            self._next_safety_try = self._clock() + self._refresh_interval()
            self._last_error = f"safety configuration: {err}"
            _LOGGER.error("Safety configuration unconfirmed; enable blocked, will retry")
            return
        self._protect.discard(_REASON_SAFETY)

    async def _accept_fixed_validity(self) -> bool:
        """True if 0x3005 is not configurable on this model and the value it
        holds is safe to run on: the refresh stays at a third of FIRMWARE_EXPIRY_S
        whatever it reports, and the 6 A fallback must still confirm."""
        if self._last_refusal != (REG_TIME_VALIDITY, MODBUS_ILLEGAL_DATA_VALUE):
            return False
        regs = await self._read(REG_TIME_VALIDITY)
        if regs is None or not 0 < regs[0] <= MAX_FIXED_VALIDITY_S:
            return False
        self._set_validity(regs[0])
        _LOGGER.warning(
            "Charger refuses Command Time Validity writes; using its fixed %s s",
            regs[0])
        return True

    async def _refresh_validity(self) -> None:
        regs = await self._read(REG_TIME_VALIDITY)
        if regs is not None:
            self._set_validity(regs[0])

    async def _op_refresh(self) -> bool:
        async with self._lock:
            if _REASON_SAFETY in self._protect and self._clock() >= self._next_safety_try:
                await self._configure_safety(self._clock())  # one attempt per interval
            ev = await self._read_status()
            self._note_telemetry(ev)
            await self._note_fault(ev, ev.fault_code)
            await self._note_session(ev)
            await self._note_starting(ev)
            await self._track_unplug(ev)
            # Re-read 0x3005 unless a poll or confirmed write saw it within
            # half a refresh interval (so an external change is still caught
            # by the next refresh), and never right after the status read got
            # no reply: on a stalling Modbus server that is a second 5 s
            # timeout (#6). fault_code is None only when that read failed.
            validity_due = ev.fault_code is not None and (
                self._validity_at is None
                or self._clock() - self._validity_at >= 0.5 * self._refresh_interval())
            # Lite mode gets it from the merged read-back below if it can.
            if validity_due and not (self._lite and self._validity is not None):
                await self._refresh_validity()
                validity_due = False
            if _REASON_CAP_ACK in self._protect and (
                self._explicit_zero()
                or self._intent.stop_fallback
                or (ev.valid and self._cap_zero_confirmed)
            ):
                self._clear_cap_ack()
            wire = self._wire()
            power, current = wire
            orig_power = power
            held = False
            if self._explicit_zero() or self._intent.stop_fallback:
                self._cap_at = None
            # The positive cap in force is relied on (written or held), not zeroed.
            positive = bool(power or current)
            capped = bool(orig_power) and (not ev.valid or self._session_active(ev))
            if positive and self._session_active(ev):
                # A fresh valid active-session observation authorizes the
                # latest revision for background refresh.
                self._authorized = (power, current, self._intent.revision)
            elif positive and not ev.valid:
                # Inside the telemetry grace: hold. Re-sending even the last
                # authorized cap would restart a session that finished
                # unobserved (firmware 1.8), and a staged revision was never
                # authorized. The cap written last stays in force; protective
                # zero follows if the outage persists or CAP_ACK_LIMIT_S passes
                # without an acknowledged cap write.
                wire, power, current, held = None, None, None, True
            elif positive:
                # Valid but no active session: zero, never positive.
                wire, power, current = None, 0, None
            elif (
                self._protect == {_REASON_TELEMETRY}
                and not (self._explicit_zero() or self._intent.stop_fallback or self._released)
                and (self._intent.power_raw or 0) >= MIN_ENABLE_POWER_RAW
                and self._session_active(ev)
                and (
                    self._hold_since is None
                    or self._clock() - self._hold_since < self._telemetry_grace()
                )
                and (
                    self._cap_at is None
                    or self._clock() - self._cap_at < self._cap_ack_limit()
                )
            ):
                # Link back: this fresh frame shows the session still running,
                # but the telemetry protect lifts only on the next agreeing
                # frame. Hold rather than write that leftover zero: it would
                # finish the session (status 5, firmware 1.8) and the finish
                # would revoke a healthy enable. A bad or non-active frame
                # still gets the zero. Bounded: once a hold has lasted the
                # telemetry grace or CAP_ACK_LIMIT_S passes since the last
                # acknowledged positive cap, the zero goes out.
                if self._hold_since is None:
                    self._hold_since = self._clock()
                wire, power, current, held = None, None, None, True
            if held and self._cap_at is not None:
                capped = True
            if not (power or current):
                self._authorized = None
            seen = mismatched = lost = zero_unacked = False
            steps = [(a, v) for a, v in ((REG_MAX_CHARGING_CURRENT, current),
                                         (REG_MAX_CHARGING_POWER, power)) if v is not None]
            if validity_due and not steps:
                await self._refresh_validity()
            try:
                # Every address is refreshed even if an earlier one failed:
                # a refused or ignored 0x3001 must never keep the
                # authoritative 0x3002 cap from being re-sent.
                ok, mismatched, seen = True, False, False
                merged = (await self._send_setpoints_lite(steps, wire)
                          if self._lite and steps else None)
                for address, value in steps:
                    if merged is not None:
                        acked, refused, back = merged[address]
                    else:
                        acked, refused = await self._send_setpoint(address, value, wire)
                        back = await self._read(address)
                    good = back is not None and back[0] == value
                    if address == REG_MAX_CHARGING_CURRENT and refused:
                        # The charger answered and refused 0x3001: retrying
                        # in 3 s will not change its mind. If the read-back
                        # still holds the value it is only degraded (keeps the
                        # 20 s cadence); a wrong read-back still fails the
                        # refresh and counts toward the comms latch.
                        self._degraded.add(_DEGRADED_CURRENT)
                        ok = ok and good
                        seen = True
                        mismatched = mismatched or not good
                        lost = lost or back is None
                        continue
                    if address == REG_MAX_CHARGING_POWER and value == 0:
                        # A zero counts as refreshed only if acknowledged: the
                        # read-back alone may show an earlier zero.
                        zero_unacked = not acked
                        if good:
                            self._cap_at = None
                            if acked and _REASON_CAP_ACK in self._protect:
                                self._cap_zero_confirmed = True
                    # The register already holds a refreshed cap (a zero too:
                    # firmware 1.8 lets an unrefreshed zero lapse to full power),
                    # so its read-back cannot prove this write landed: without
                    # an ack, retry soon. Mismatch tracking stays read-back only,
                    # so a lossy link latches no sooner than before.
                    ok = ok and good and acked
                    # An unreadable read-back is unconfirmed, not fine: same
                    # latch window as a wrong read-back.
                    seen = True
                    mismatched = mismatched or not good
                    lost = lost or back is None
                    if address == REG_MAX_CHARGING_CURRENT:
                        if good and (acked or not value):
                            self._degraded.discard(_DEGRADED_CURRENT)
                        else:
                            self._degraded.add(_DEGRADED_CURRENT)
                if seen:
                    self._note_readback(mismatched)
                    if not mismatched:
                        self._hold_since = None  # a confirmed write ends any hold
                if current is None:
                    self._degraded.discard(_DEGRADED_CURRENT)
                if capped:
                    now = self._clock()
                    limit = self._cap_ack_limit()
                    if self._cap_at is None:
                        self._cap_at = now   # e.g. restored intent: count from here
                    elif now - self._cap_at >= limit:
                        # No acknowledged positive power cap for the limit: put
                        # a protective zero out in this same refresh instead of
                        # deferring to the retry (where healthy polls could
                        # otherwise clear telemetry protection before zero lands).
                        # Missing 0x3001 acks alone stay degraded/retried rather
                        # than zeroing power, so units refusing 0x3001 keep
                        # charging under the refreshed 0x3002 cap.
                        self._last_error = (
                            f"no acknowledged power cap write for {limit:g} s")
                        self._protect.add(_REASON_CAP_ACK)
                        self._cap_zero_confirmed = False
                        self._authorized = None
                        ok = False
                        zacked = await self._send(REG_MAX_CHARGING_POWER, 0, None)
                        back = await self._read(REG_MAX_CHARGING_POWER)
                        good = back is not None and back[0] == 0
                        zero_unacked = not zacked
                        if good:
                            self._cap_at = None
                            self._cap_zero_confirmed = zacked
                        seen = True
                        mismatched = not good
                        lost = back is None
                        power = 0
                        self._note_readback(mismatched)
            except _Superseded:
                self._counters["superseded"] += 1
                ok = True  # the newer command writes its own value
            if held:
                ok = False           # retry soon rather than a full interval
            if self._mismatch_count and self._mismatch_persistent():
                self._last_error = "charger setpoint not confirmed by read-back"
                self._note_readback(False)
                await self._latch_fault("comms")
            # Zero written: a wrong read-back is False (resets the release
            # timer, ack or not); acknowledged and matching is True; nothing
            # written, no ack or read-back lost: None (no evidence, the
            # release timer just waits).
            zero_ev = None
            if seen and power == 0 and not lost:
                zero_ev = False if mismatched else (None if zero_unacked else True)
            await self._note_link_health(ev, zero_ev)
            # Retry a failed save only after the cap went out: a wedged store
            # (up to persist_timeout) must not hold back the heartbeat write.
            if self._persist_pending:
                await self._save_intent()
        self._counters["refreshes" if ok else "refresh_failures"] += 1
        self._maybe_correct(ev)
        return ok

    async def _note_link_health(self, ev: _Evidence, zero_confirmed: bool | None) -> None:
        """Auto-recovery timers (one lost frame neither advances nor resets them;
        drawing, a fault, a read-back mismatch or the telemetry grace running
        out resets both).

        A Stop fallback becomes a plain pause after STOP_FALLBACK_CLEAR_S of
        valid, fault-free, not-drawing frames. A fault latch releases, paused,
        once such frames and confirmed zero refreshes (polls pass None: they
        cannot advance it) have lasted the hold for its cause (_release_hold);
        hard faults stay latched (needs_human). Only an explicit enable
        resumes charging."""
        i = self._intent
        if (ev.drawing or _faulted(ev.status, ev.fault_code) or zero_confirmed is False
                or _REASON_TELEMETRY in self._protect):
            self._link_ok_since = self._stop_ok_since = None
            return
        if not ev.valid:
            return
        if not i.stop_fallback:
            self._stop_ok_since = None
        elif self._stop_ok_since is None:
            self._stop_ok_since = ev.at
        elif ev.at - self._stop_ok_since >= STOP_FALLBACK_CLEAR_S:
            self._stop_ok_since = None
            _LOGGER.warning("FoxESS charger quiet after Stop fallback; now a normal pause")
            await self._update(enabled=False, stop_fallback=False)
            return
        if not i.safety_latched or i.stop_fallback:
            self._link_ok_since = None
            return
        if zero_confirmed is None:
            return
        if self._link_ok_since is None:
            self._link_ok_since = ev.at
            return
        cause = i.latch_cause
        hold = self._release_hold(cause)
        if self.needs_human or ev.at - self._link_ok_since < hold:
            return
        self._link_ok_since = None
        # n >= 6 already holds every cause at the ceiling: keep the list bounded.
        # Saved in the same write as the released intent (_update below).
        self._releases = [*self._releases, self._clock()][-6:]
        _LOGGER.warning(
            "FoxESS charger healthy for %d s; %s fault latch released, "
            "charging stays paused until enabled", hold, cause)
        await self._update(enabled=False, safety_latched=False, latch_cause=None)

    def _release_hold(self, cause: str) -> float:
        if cause == "comms":
            # A flaky Modbus server (#6) must not hold charging off for hours.
            return min(COMMS_LATCH_RELEASE_S * 2 ** len(self._releases),
                       COMMS_RELEASE_HOLD_MAX_S)
        return min(FAULT_RELEASE_S * 2 ** len(self._releases), RELEASE_HOLD_MAX_S)

    def _maybe_correct(self, ev: _Evidence) -> None:
        """Charging while intent says off: re-assert zero (and Stop if needed)."""
        if self._released or not (ev.drawing and self._explicit_zero()):
            return
        if self._correction is not None and not self._correction.done():
            return
        self._counters["implicit_resume_corrections"] += 1
        self._correction = self._spawn(self._op_apply)

    # ── public API ───────────────────────────────────────────────────────
    async def async_initialize(self, saved: dict | None = None, *, configure_safety: bool = True) -> None:
        if configure_safety:
            self._protect.add(_REASON_SAFETY)
        if saved is None:
            # First install: authorize only a session the hardware shows is active.
            ev = await self._read_status()
            active = ev.valid and ev.cc_status == 1 and ev.status in SESSION_STATUS
            self._intent = Intent(enabled=active)
        else:
            if isinstance(saved, dict):
                self._releases = _parse_releases(
                    saved, self._wall(), self._clock(), saved.get("safety_latched") is True)
                for reg, key in ((REG_TIME_VALIDITY, "user_time_validity_s"),
                                 (REG_DEFAULT_CURRENT, "user_default_current_raw")):
                    v, (lo, hi) = saved.get(key), USER_SAFETY_RANGES[reg]
                    if _is_int(v) and lo <= v <= hi:   # anything else: safe default
                        self._user_safety[reg] = v
            parsed = _parse_saved(saved)
            if parsed is None:
                _LOGGER.warning("Saved charging intent is malformed; starting paused")
                self._last_error = "malformed saved state"
                parsed = Intent(enabled=False, revision=0)
            if parsed.enabled and parsed.power_raw is None:
                # Enabled needs a concrete authorised cap; only an explicit
                # enable may choose one.
                self._last_error = "restored enabled intent has no power limit; paused"
                _LOGGER.warning(self._last_error)
                parsed = replace(parsed, enabled=False)
            self._intent = parsed
            if parsed.enabled:
                # Restored intent is not proof the charger should run now: a
                # nonzero 0x3002 write resumes a finished session. Keep it
                # enabled only if the hardware shows a session running.
                ev = await self._read_status()
                if not (ev.valid and ev.cc_status == 1 and ev.status in SESSION_STATUS):
                    self._last_error = "restored enabled intent without an active session; paused"
                    _LOGGER.warning(self._last_error)
                    self._intent = replace(self._intent, enabled=False)
                elif parsed.power_raw >= MIN_ENABLE_POWER_RAW:
                    # A zero cap still in force was written in the last ~60 s
                    # (a pause or fault zero whose save may not have landed):
                    # the hardware contradicts the saved enable, so stay paused
                    # until an explicit enable.
                    # Retried: one lost reply must not pause a running charge.
                    for attempt in range(3):
                        if attempt:
                            await self._sleep(self._retry)
                        cap = await self._read(REG_MAX_CHARGING_POWER)
                        if cap is not None:
                            break
                    if cap is None:
                        self._last_error = (
                            "restored enabled intent but charger power cap unreadable; paused"
                        )
                        _LOGGER.warning(self._last_error)
                        self._intent = replace(self._intent, enabled=False)
                    elif cap[0] == 0:
                        self._last_error = "restored enabled intent but charger holds a zero cap; paused"
                        _LOGGER.warning(self._last_error)
                        self._intent = replace(self._intent, enabled=False)
                    elif not (MIN_ENABLE_POWER_RAW <= cap[0] <= MAX_POWER_RAW):
                        self._last_error = (
                            f"restored enabled intent but charger power cap {cap[0]} is invalid; paused"
                        )
                        _LOGGER.warning(self._last_error)
                        self._intent = replace(self._intent, enabled=False)
        if configure_safety:
            async with self._lock:
                # Two registers, each wanting its own confirmation_timeout
                # window (see _configure_safety) - the outer ceiling passed
                # here must cover both, not just one.
                await self._configure_safety(self._clock() + self._timeout * 2)
        regs = await self._read(REG_MAX_POWER)
        if regs is not None and MIN_ENABLE_POWER_RAW <= regs[0] <= MAX_POWER_RAW:
            self._max_power = regs[0]
        if saved is None and self._intent.enabled:
            # Adopting a running session with no saved limits: keep the cap
            # it is already running under, if valid, so adoption never
            # raises it; otherwise write an explicit zero.
            live = await self._read(REG_MAX_CHARGING_POWER)
            cap = live[0] if live is not None else None
            valid = (
                self._max_power is not None and _is_int(cap)
                and MIN_ENABLE_POWER_RAW <= cap <= self._max_power
            )
            self._intent = replace(
                self._intent,
                power_raw=min(cap, SAVED_POWER_RAW_MAX) if valid else 0,
            )
        p = self._intent.power_raw
        if self._max_power is not None and p is not None and p > self._max_power:
            # Never clamp silently or run uncapped: pause and show why.
            self._last_error = (
                f"restored power {p} above device maximum {self._max_power}; paused"
            )
            _LOGGER.warning(self._last_error)
            self._intent = replace(self._intent, enabled=False, power_raw=None)
        self._initialized = True
        await self._update()
        await self._run(self._op_refresh)
        if self._correction is not None:
            try:
                await asyncio.shield(self._correction)
            except ControlError as err:
                _LOGGER.error("Could not re-assert saved pause: %s", err)

    async def async_poll(self) -> dict:
        self._require_ready()
        return await self._run(self._op_poll)

    async def _op_poll(self) -> dict:
        async with self._lock:
            if self._poll_io is not None:
                self._poll_io.begin()
            try:
                snap = dict(await self._read_snapshot(self._io))
            except Exception:  # noqa: BLE001 - failed mandatory block
                snap = {}
            self.data = snap
            if snap.get("work_mode") in WORK_MODE_MAP:
                self._work_mode = snap["work_mode"]
            # Fresh config block: its 0x3005 spares the refresh its own read.
            if snap.get(f"{BLOCK_CONFIG}_block_ok") is True \
                    and _is_int(snap.get("time_validity")):
                self._set_validity(snap["time_validity"])
            if self._max_power is None:
                max_power = snap.get("max_power_raw")
                if _is_int(max_power) and MIN_ENABLE_POWER_RAW <= max_power <= MAX_POWER_RAW:
                    self._max_power = max_power
            ev = _Evidence(
                snap.get("status") if snap.get("status_valid", True) else None,
                snap.get("cc_status") if snap.get("cc_status_valid", True) else None,
                snap.get("power_raw"), snap.get("lock_status"), self._clock(),
                snap.get("fault_code"),
            )
            changed = self._note_telemetry(ev)
            changed = await self._note_fault(ev, snap.get("fault_code")) or changed
            await self._note_link_health(ev, None)
            changed = await self._note_session(ev) or changed
            changed = await self._note_starting(ev) or changed
            changed = await self._track_unplug(ev) or changed
        if changed:
            self._spawn(self._op_refresh)  # write the protective/restored value now
        self._maybe_correct(ev)
        return self.data

    async def async_set_power(self, raw: int) -> CommandResult:
        self._require_ready()
        if not (_is_int(raw) and 0 <= raw <= MAX_POWER_RAW):
            raise ValueError(f"invalid power {raw!r}")
        if self._max_power is not None and raw > self._max_power:
            raise ValueError(f"power {raw} above device maximum {self._max_power}")
        if raw > SAVED_POWER_RAW_MAX:
            raise ValueError(f"invalid power {raw!r}")
        return await self._change(power_raw=raw)

    async def async_set_current(self, raw: int) -> CommandResult:
        self._require_ready()
        if not (_is_int(raw) and MIN_CURRENT_RAW <= raw <= MAX_CURRENT_RAW):
            raise ValueError(f"invalid current {raw!r}")
        return await self._change(current_raw=raw)

    async def _command(self, factory):
        """Run an explicit command; while it is in flight, observations do
        not revoke the enable it is establishing."""
        self._commands += 1
        try:
            return await factory()
        finally:
            self._commands -= 1

    async def _change(self, **changes) -> CommandResult:
        """A limit change is not an authorization: while enabled it writes a
        positive value only if a fresh observation shows an active session.
        Otherwise it is staged, and an observed finish revokes the enable."""
        before = self._intent
        try:
            attempted = await self._update_positive(**changes)
        except _Superseded:
            self._counters["superseded"] += 1
            return CommandResult("superseded", self._intent.revision)
        intent = attempted
        saved = self._persisted
        if intent.enabled and not (intent.stop_fallback or intent.safety_latched):
            if any(self._wire()) and not await self._run(self._op_observe):
                intent = self._intent
                if intent.safety_latched:
                    raise ControlError(self._last_error or "charger fault; output latched to zero")
            else:
                return await self._run(lambda: self._op_apply(intent.revision))
        if not saved:  # a staged value lives only in storage
            # Roll back unsaved increases and changes while not enabled; a
            # protective decrease while enabled stays in memory to be retried.
            if (
                not (
                    attempted.enabled
                    and not attempted.stop_fallback
                    and not attempted.safety_latched
                )
                or self._raises_output(before, attempted)
            ):
                self._rollback(before, changes)
            raise ControlError("staged value could not be saved")
        return CommandResult("staged", intent.revision)

    async def _op_observe(self) -> bool:
        """Fresh status read; True if positive output is authorized by it."""
        async with self._lock:
            ev = await self._observe()
            if await self._note_session(ev):
                self._spawn(self._op_refresh)
            # Only this fresh read may authorize; never a stale one.
            return self._session_active(ev) and not self._intent.safety_latched

    async def async_enable(self, *, clear_hard: bool = False) -> CommandResult:
        """Explicit resume; also the only way out of a Stop fallback or fault latch.
        A hard latch is cleared only with ``clear_hard`` (a person asked) and
        only if it was already there when this enable was called."""
        self._require_ready()
        start_intent = self._intent
        start_rev = start_intent.revision
        clear_hard = clear_hard and self.needs_human   # a later hard latch was not acknowledged
        if _REASON_SAFETY in self._protect:
            raise ControlError("safety configuration unconfirmed; enable blocked")
        power = start_intent.power_raw
        if power is None:
            regs = await self._run(lambda: self._locked_read(REG_MAX_POWER))
            if regs is not None and MIN_ENABLE_POWER_RAW <= regs[0] <= MAX_POWER_RAW:
                if self._max_power is None:
                    self._max_power = regs[0]
            if self._intent.revision != start_rev:
                if self._latched_worse_since(start_intent):
                    raise ControlError(
                        self._last_error or "charger fault; output latched to zero"
                    )
                self._counters["superseded"] += 1
                return CommandResult("superseded", self._intent.revision)
            if regs is None or not (MIN_ENABLE_POWER_RAW <= regs[0] <= MAX_POWER_RAW):
                raise ControlError("no saved power and device maximum unreadable")
            power = min(regs[0], SAVED_POWER_RAW_MAX)
        elif power < MIN_ENABLE_POWER_RAW:
            raise ControlError(
                "Max Charging Power is below 1.4 kW, charging cannot start"
            )
        if self._max_power is not None and power > self._max_power:
            # A saved limit above the device's own rating (e.g. learned only
            # after a failed startup read) is never commanded as is.
            power = self._max_power
        async def enable() -> CommandResult:
            # _update_positive captures ``before = self._intent`` before
            # awaiting the candidate save, and rejects the enable (re-saving
            # the newer intent) if a hard latch lands while saving.
            if self.needs_human and not clear_hard:
                raise ControlError("charging is off after a fault that needs a person: "
                                   "turn the charging switch on yourself in Home Assistant")
            if clear_hard:
                # Keep the hard latch durable until _preflight confirms a
                # healthy charger frame, so a crash/restart mid-preflight can
                # never downgrade a hard latch to an ordinary pause.
                return await self._run(
                    lambda: self._op_apply(start_rev, True, clear_hard_power=power)
                )
            self._released = False      # an explicit enable owns the wire again
            try:
                intent = await self._update_positive(
                    enabled=True, power_raw=power, safety_latched=False, stop_fallback=False,
                    latch_cause=None,
                )
            except _Superseded:
                self._counters["superseded"] += 1
                return CommandResult("superseded", self._intent.revision)
            self._clear_cap_ack()
            return await self._run(
                lambda: self._op_apply(intent.revision, True)
            )

        return await self._command(enable)

    async def _locked_read(self, address: int):
        async with self._lock:
            return await self._read(address)

    async def async_pause(self) -> CommandResult:
        self._require_ready()
        # An explicit pause always writes zero, even just after an unplug
        # released the previous pause.
        self._released = False
        intent = await self._update(enabled=False)
        result = await self._run(lambda: self._op_apply(intent.revision))
        if self._persist_pending:
            # The zero is on the wire, but a restart could restore the older
            # enabled record: report the pause as not durable.
            raise ControlError("pause applied but not saved")
        return result

    async def async_set_register(self, address: int, value: int) -> CommandResult:
        self._require_ready()
        bounds = REGISTER_ALLOWLIST.get(address)
        if bounds is None or not _is_int(value) or not bounds[0] <= value <= bounds[1]:
            raise ValueError(f"register 0x{address:04X}={value!r} is not writable here")
        return await self._run(lambda: self._op_register(address, value))

    async def _op_register(self, address: int, value: int) -> CommandResult:
        if address == REG_PHASE_SWITCHING:
            # Sent once: no register proves it (without the phase-switch box
            # 0x1010 already reads three-phase), and a resend would hold the lock.
            async with self._lock:
                acked = await self._send(address, value, None)
            if not acked:
                raise ControlError(f"0x{address:04X}={value} not acknowledged")
            return CommandResult("staged", self._intent.revision)
        async with self._lock:
            if address == REG_WORK_MODE:
                # Protocol document V1.06, 2.36: the register only takes
                # effect while no car is connected. Writing it with a car
                # plugged in (or when cable state is unreadable) leaves the
                # mode in doubt, so require a valid unplugged frame.
                ev = await self._read_status()
                if not ev.valid or ev.cc_status != 0:
                    if ev.cc_status == 1:
                        raise ControlError(
                            "Work Mode can only be changed while no car is connected; "
                            "unplug the car and try again")
                    raise ControlError(
                        "Work Mode can only be changed while no car is connected; "
                        "cable state could not be confirmed")
            deadline = self._clock() + self._timeout
            proof = WRITE_ONLY_CONFIRMATION.get(address)
            if proof is None:
                await self._write_confirmed(address, value, None, deadline)
                observed = value
            else:  # write-only: confirm through the status register it drives
                status_reg, expected = proof
                observed = expected(value)
                while True:
                    await self._send(address, value, None)
                    regs = await self._read(status_reg)
                    if regs is not None and regs[0] == observed:
                        break
                    if self._clock() >= deadline:
                        raise ControlError(f"0x{address:04X}={value} not confirmed")
                    await self._sleep(min(self._retry, max(0.0, deadline - self._clock())))
            if address == REG_WORK_MODE:
                self._work_mode = value
            if address == REG_TIME_VALIDITY:
                self._set_validity(value)
            if address in (REG_TIME_VALIDITY, REG_DEFAULT_CURRENT):
                # The user's choice: re-asserted on every setup from now on.
                self._user_safety[address] = value
            self._counters["confirmations"] += 1
            result = CommandResult("confirmed", self._intent.revision, observed)
        if address in (REG_TIME_VALIDITY, REG_DEFAULT_CURRENT):
            self._persisted = await self._save_intent()
            if not self._persisted:
                raise ControlError("applied but not saved")
        return result

    async def async_start(self) -> None:
        """Start the background refresh loop."""
        self._require_ready()
        if self._loop_task is None:
            self._loop_task = asyncio.get_running_loop().create_task(self._refresh_loop())

    async def _refresh_loop(self) -> None:
        last_ok: float | None = None   # start of the last refresh, if it succeeded
        while not self._closing:
            started = self._clock()
            if (last_ok is not None and started - last_ok < LITE_IDLE_REFRESH_S
                    and self._lite_idle()):
                # Skip this one but keep waking at the normal cadence, so a
                # plug-in or command is back on it within one interval.
                ok = True
            else:
                try:
                    ok = await self._run(self._op_refresh)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - the loop must survive
                    _LOGGER.exception("Setpoint refresh failed")
                    self._counters["refresh_failures"] += 1
                    ok = False
                last_ok = started if ok else None
            # A healthy refresh keeps its cadence from the start; a failed one
            # waits the retry from when it ended, so a refresh that spent its
            # retry on a timeout does not go straight back to a stalled link.
            # While a positive cap is live (its 45 s ack guard and the 60 s
            # validity are running) keep the retry from the start, but never
            # less than 1 s after the end, to keep that safety margin.
            # Recomputed on every wake: a shorter validity seen mid-wait must
            # bring the next refresh forward.
            ended = self._clock()
            while (remaining := self._next_refresh(ok, started, ended)
                   - self._clock()) > 0:
                if not await self._sleep_or_wake(remaining):
                    break

    def _next_refresh(self, ok: bool, started: float, ended: float) -> float:
        interval = self._refresh_interval()
        if ok:
            return started + interval
        gap = min(self._retry, interval)
        if self._cap_at is not None:
            return max(started + gap, ended + min(gap, 1.0))
        # Never later than the normal cadence (a long stalled refresh must not
        # push the next zero past validity/3), but at least 1 s after the end.
        return min(ended + gap, max(started + interval, ended + min(gap, 1.0)))

    async def _sleep_or_wake(self, seconds: float) -> bool:
        """Sleep; True if woken early because the refresh interval shrank."""
        self._wake.clear()
        sleeper = asyncio.ensure_future(self._sleep(seconds))
        waker = asyncio.ensure_future(self._wake.wait())
        try:
            await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (sleeper, waker):
                t.cancel()
        return waker.done() and not waker.cancelled() and not sleeper.done()

    async def async_close(self) -> None:
        """Stop the loop, let in-flight work drain, then close I/O."""
        self._closing = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
        while pending := [t for t in self._tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.async_save_pending()
        await self._io.close()

    async def async_save_pending(self) -> None:
        """Retry a failed intent save once more, on close and when HA stops.

        A pause whose save failed is guarded only inside this process: an HA
        restart (>60 s later) would restore the older enabled record. Saves
        the *current* intent, never a revision the controller did not adopt."""
        if self._persist_pending:
            await self._save_intent()    # never raises
