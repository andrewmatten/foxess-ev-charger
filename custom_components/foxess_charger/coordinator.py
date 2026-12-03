"""Polling coordinator: exposes the controller's observations to entities.

It holds no command state. Every poll asks the controller for one fresh
observation (``controller.async_poll()``), then layers on what only HA
needs: per-block freshness for entity availability, energy plausibility
guarding, logical-session tracking and persistence of those two.
"""
from __future__ import annotations

from datetime import timedelta
import logging
import time
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    ALARM_BITS, BLOCK_CONFIG, BLOCK_PHASE_BOX, BLOCK_STALENESS_FACTOR, BLOCK_STATUS,
    DOMAIN, EVENT_SESSION_COMPLETED, FAULT_BITS, MAX_STATUS_READ_FAILURES,
    WORK_MODE_MAP, decode_bitmask,
)
from .energy import EnergyTracker
from .protocol import ACTIVE_STATUSES, UNKNOWN_ALARM_CODE, UNKNOWN_FAULT_CODE, format_firmware_version
from .session import SessionTracker, valid_status

if TYPE_CHECKING:
    from .adapter_api import ControllerLike
    from .persistence import ChargerStorage

_LOGGER = logging.getLogger(__name__)

# Observation keys per register block. When a block could not be read this
# poll, its keys keep their last successfully-read values for display while
# the block's freshness (and so its entities' availability) ages out.
BLOCK_KEYS: dict[str, tuple[str, ...]] = {
    BLOCK_STATUS: (
        "device_address", "software_version", "stop_reason", "status",
        "cp_status", "cc_status", "port_temp_raw", "ambient_temp_raw",
        "l1_voltage_raw", "l2_voltage_raw", "l3_voltage_raw",
        "l1_current_raw", "l2_current_raw", "l3_current_raw", "power_raw",
        "lock_status", "phase_sequence", "max_power_raw", "min_power_raw",
        "max_current_raw", "min_current_raw", "alarm_code",
        "total_energy_raw", "current_energy_raw", "fault_code", "rfid_card",
        "status_raw", "cc_status_raw", "status_valid", "cc_status_valid",
    ),
    BLOCK_CONFIG: (
        "work_mode", "max_charging_current_raw", "max_charging_power_raw",
        "allowed_charge_time", "allowed_charge_energy", "time_validity",
        "default_current_raw",
    ),
    BLOCK_PHASE_BOX: ("auto_phase_switch", "min_switch_interval"),
}
TRANSPORT_COUNTERS = (
    "txid_mismatches", "short_reads", "connection_errors",
    "malformed_headers", "unit_id_mismatches", "write_echo_mismatches",
    "stale_replies",
)
CONTROL_COUNTERS = (
    "refreshes", "refresh_failures", "stop_fallbacks", "persist_failures",
    "setpoint_reasserts", "setpoint_drift_events", "heartbeat_write_failures",
    "stop_pending", "stop_write_failures", "stop_retries",
)


def block_ok(observation: dict, block: str) -> bool:
    """Whether ``block`` was freshly acquired in ``observation`` (the
    snapshot reports this as ``<block>_block_ok``)."""
    return observation.get(f"{block}_block_ok") is True


class FoxESSChargerCoordinator(DataUpdateCoordinator):
    """Thin polling adapter over the charging controller."""

    def __init__(self, hass: HomeAssistant, controller: "ControllerLike",
                 scan_interval: int, *, storage: "ChargerStorage | None" = None,
                 entry_id: str | None = None) -> None:
        self.controller = controller
        self.entry_id = entry_id
        self._storage = storage
        self.energy = EnergyTracker()
        self.sessions = SessionTracker(on_complete=self._fire_session_completed)
        self._status_failures = 0
        self._offline_since: float | None = None  # monotonic start of the current outage
        self._persist_failing: set[str] = set()  # stores whose last save failed
        self._wrong_work_mode: int | None = None  # unsupported mode currently reported
        self._needs_human_issue = False  # repair issue currently raised
        self._block_last_success: dict[str, float] = {}
        self._block_success_count: dict[str, int] = {}
        super().__init__(
            hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=scan_interval),
        )

    # ── restore/persist ──────────────────────────────────────────────────

    def restore(self, session: dict, energy: dict[str, dict]) -> None:
        self.sessions.restore(session)
        self.energy.restore(energy)

    async def _async_persist(self, *, force: bool = False) -> None:
        if self._storage is None:
            return
        if force or self.sessions.dirty:
            try:
                await self._storage.async_save_session(
                    self.sessions.export(), rearm_required=self.sessions.rearm_required,
                )
                self.sessions.dirty = False
                self._persist_ok("session")
            except Exception as err:  # noqa: BLE001 - stays dirty, retried next poll
                self._persist_failed("session state", "session", err)
        if force or self.energy.dirty:
            try:
                await self._storage.async_save_energy(self.energy.export())
                self.energy.dirty = False
                self._persist_ok("energy")
            except Exception as err:  # noqa: BLE001 - stays dirty, retried next poll
                self._persist_failed("energy baseline", "energy", err)

    def _persist_failed(self, what: str, key: str, err: Exception) -> None:
        # Log the first failure (with traceback); stay quiet while it keeps failing.
        if key not in self._persist_failing:
            self._persist_failing.add(key)
            _LOGGER.exception("Could not persist FoxESS %s: %s", what, err)

    def _persist_ok(self, key: str) -> None:
        if key in self._persist_failing:
            self._persist_failing.discard(key)
            _LOGGER.info("FoxESS %s saving works again", key)

    async def async_flush(self) -> None:
        """Persist everything now (used on unload)."""
        await self._async_persist(force=True)

    # ── polling ──────────────────────────────────────────────────────────

    async def _async_update_data(self) -> dict:
        poll_error: Exception | None = None
        try:
            observation = await self.controller.async_poll()
        except Exception as err:  # noqa: BLE001 - the status block is mandatory
            _LOGGER.debug("FoxESS poll failed: %s", err)
            poll_error = err
            observation = {}
        if not isinstance(observation, dict):
            observation = {}

        previous = self.data or {}
        data = dict(observation)
        fresh = {block: block_ok(observation, block) for block in BLOCK_KEYS}
        now = time.monotonic()
        for block, ok in fresh.items():
            if ok:
                self._block_last_success[block] = now
                self._block_success_count[block] = self._block_success_count.get(block, 0) + 1
            else:
                for key in BLOCK_KEYS[block]:
                    if key in previous:
                        data[key] = previous[key]
                    else:
                        data.pop(key, None)
        for key in ("id_model_code", "id_serial_number"):
            if not data.get(key) and previous.get(key):
                data[key] = previous[key]

        if fresh[BLOCK_STATUS]:
            self._status_failures = 0
            if self._offline_since is not None:
                _LOGGER.info(
                    "FoxESS charger is back after being offline for %d seconds",
                    time.monotonic() - self._offline_since,
                )
                self._offline_since = None
            intent_enabled = self._intent_enabled()
            # Live status, not the session tracker: the tracker is updated
            # after this and reads "inactive" while paused after a user stop.
            # Unknown/invalid status counts as active (keep the strict guard).
            st = valid_status(data)
            charger_active = st is None or st in ACTIVE_STATUSES or st == 6
            self.energy.apply(
                data,
                session_boundary=self.sessions.is_boundary(
                    data, intent_enabled=intent_enabled,
                ),
                session_active=charger_active,
            )
            self.sessions.update(data, intent_enabled=intent_enabled)
        else:
            self._status_failures += 1
            if self._offline_since is None:
                self._offline_since = now
                _LOGGER.warning(
                    "Could not read FoxESS status block (%s); further failures are "
                    "logged at debug level until it recovers",
                    poll_error or "no reply",
                )
            else:
                _LOGGER.debug(
                    "Could not read FoxESS status block (%d consecutive)", self._status_failures,
                )
            if self.data is None or self._status_failures >= MAX_STATUS_READ_FAILURES:
                try:
                    needed = getattr(self.controller, "needs_human", False) is True
                except Exception:  # noqa: BLE001 - must not mask UpdateFailed
                    pass
                else:
                    self._sync_needs_human_issue(needed)
                raise UpdateFailed(
                    f"Charger unreachable: status block failed {self._status_failures} "
                    "polls in a row"
                )
            data["session_active"] = self.sessions.active
        if self.sessions.last_session is not None:
            data["last_session"] = self.sessions.last_session

        if data.get("fault_code") == UNKNOWN_FAULT_CODE:
            data["fault_code"] = None
        if data.get("alarm_code") == UNKNOWN_ALARM_CODE:
            data["alarm_code"] = None
        if "active_faults" not in observation or observation.get("fault_code") == UNKNOWN_FAULT_CODE:
            data["active_faults"] = decode_bitmask(data.get("fault_code"), FAULT_BITS, "fault_code")
        if "active_alarms" not in observation or observation.get("alarm_code") == UNKNOWN_ALARM_CODE:
            data["active_alarms"] = decode_bitmask(data.get("alarm_code"), ALARM_BITS, "alarm_code")
        self._add_controller_view(data)
        self._sync_needs_human_issue(data["needs_human"])
        if fresh[BLOCK_CONFIG]:
            self._sync_work_mode_issue(data.get("work_mode"))
        self._sync_device_info(data)
        await self._async_persist()
        return data

    def _sync_device_info(self, data: dict) -> None:
        """Update the device registry once model, serial or firmware arrives."""
        if self.entry_id is None:
            return
        model = data.get("id_model_code")
        serial = data.get("id_serial_number")
        sw_version = format_firmware_version(data.get("software_version"))
        if not (model or serial or sw_version):
            return
        registry = dr.async_get(self.hass)
        # Looked up through this entry's devices: async_get_device by
        # identifier is deprecated from HA 2026.x.
        device = next(
            (d for d in dr.async_entries_for_config_entry(registry, self.entry_id)
             if (DOMAIN, self.entry_id) in d.identifiers),
            None,
        )
        if device is None:
            return
        updates: dict[str, str] = {}
        if isinstance(model, str) and model and device.model != model:
            updates["model"] = model
        if isinstance(serial, str) and serial and device.serial_number != serial:
            updates["serial_number"] = serial
        if sw_version is not None and device.sw_version != sw_version:
            updates["sw_version"] = sw_version
        if updates:
            registry.async_update_device(device.id, **updates)

    @property
    def _work_mode_issue_id(self) -> str:
        return f"wrong_work_mode_{self.entry_id}"

    def _sync_work_mode_issue(self, work_mode) -> None:
        if work_mode not in WORK_MODE_MAP:
            return
        # Controlled (0) and Plug&Charge (1) both work; only Locked (2) cannot charge.
        wrong = work_mode if work_mode == 2 else None
        if wrong == self._wrong_work_mode:
            return
        self._wrong_work_mode = wrong
        if wrong is not None:
            ir.async_create_issue(
                self.hass, DOMAIN, self._work_mode_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="wrong_work_mode",
                translation_placeholders={"mode": WORK_MODE_MAP[work_mode]},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self._work_mode_issue_id)

    def async_clear_work_mode_issue(self) -> None:
        self._wrong_work_mode = None
        ir.async_delete_issue(self.hass, DOMAIN, self._work_mode_issue_id)

    @property
    def _needs_human_issue_id(self) -> str:
        return f"needs_human_{self.entry_id}"

    def _sync_needs_human_issue(self, needed: bool) -> None:
        """Raise the repair issue while a person must re-enable charging;
        touch the registry only when that changes. Never raises."""
        if needed == self._needs_human_issue:
            return
        try:
            if needed:
                ir.async_create_issue(
                    self.hass, DOMAIN, self._needs_human_issue_id,
                    is_fixable=False, severity=ir.IssueSeverity.ERROR,
                    translation_key="needs_human",
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, self._needs_human_issue_id)
        except Exception as err:  # noqa: BLE001 - a repair notice must not break polling
            # Log the first failure (with traceback); stay quiet while it keeps failing.
            if "repair" not in self._persist_failing:
                self._persist_failing.add("repair")
                _LOGGER.exception("Could not update the FoxESS repair issue: %s", err)
            return
        if "repair" in self._persist_failing:
            self._persist_failing.discard("repair")
            _LOGGER.info("FoxESS repair issue updating works again")
        self._needs_human_issue = needed

    def async_clear_needs_human_issue(self) -> None:
        self._needs_human_issue = False
        ir.async_delete_issue(self.hass, DOMAIN, self._needs_human_issue_id)

    def _intent_enabled(self) -> bool | None:
        value = getattr(self.controller, "intent_enabled", None)
        return value if isinstance(value, bool) else None

    def _add_controller_view(self, data: dict) -> None:
        diag = getattr(self.controller, "diagnostics", None) or {}
        for name in TRANSPORT_COUNTERS:
            data[f"diag_{name}"] = diag.get(name, 0)
        for name in CONTROL_COUNTERS:
            if name in diag:
                data[f"diag_{name}"] = diag[name]
        data["diag_energy_rejections"] = len(self.energy.rejections)
        data["energy_rejection_log"] = self.energy.rejections[-5:]
        data["intent_enabled"] = self._intent_enabled()
        data["control_phase"] = getattr(self.controller, "phase", None)
        data["needs_human"] = getattr(self.controller, "needs_human", False) is True
        data["latch_cause"] = getattr(self.controller, "latch_cause", None)
        data["latch_release_in"] = diag.get("latch_release_in")
        protective = diag.get("protective_reasons")
        data["protective_reasons"] = (
            list(protective) if isinstance(protective, (list, tuple, set)) else []
        )
        data["desired_power_raw"] = getattr(self.controller, "desired_power_raw", None)
        data["desired_current_raw"] = getattr(self.controller, "desired_current_raw", None)

    # ── user pause boundary ──────────────────────────────────────────────

    async def async_user_paused(self) -> None:
        """A user pause was confirmed: end the logical session (once)."""
        data = dict(self.data or {})
        if self.sessions.end_for_user_pause(data):
            await self._async_persist()
            self.async_set_updated_data(data)

    def _fire_session_completed(self, record: dict) -> None:
        if self.entry_id is not None:
            self.hass.bus.async_fire(
                EVENT_SESSION_COMPLETED, {"entry_id": self.entry_id, **record},
            )

    # ── block freshness ──────────────────────────────────────────────────

    def block_success_count(self, block: str) -> int:
        return self._block_success_count.get(block, 0)

    def block_is_fresh(self, block: str | None) -> bool:
        """Whether ``block``'s last successful read is within
        BLOCK_STALENESS_FACTOR scan intervals. ``None`` is always fresh; a
        block that never succeeded is never fresh."""
        if block is None:
            return True
        last = self._block_last_success.get(block)
        if last is None:
            return False
        threshold = self.update_interval.total_seconds() * BLOCK_STALENESS_FACTOR
        return (time.monotonic() - last) <= threshold

    def block_health_snapshot(self) -> dict[str, dict]:
        now = time.monotonic()
        return {
            block: {
                "seconds_since_last_success": (
                    round(now - self._block_last_success[block], 1)
                    if block in self._block_last_success else None
                ),
                "fresh": self.block_is_fresh(block),
            }
            for block in (BLOCK_STATUS, BLOCK_CONFIG, BLOCK_PHASE_BOX)
        }
