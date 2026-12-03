# Worklog: FoxESS 3.2.0-beta.3

> Note: `.git` in this folder points to a host worktree path (`/root/sessions/homeassistant/foxess-ev-charger-3x/.git/worktrees/foxess_32_beta3`) that is not mounted in this container, so `git commit` could not be run here. File groupings per fix are listed below so Claude can test and commit each fix separately (`3.2 B3-<n>: <summary>`).

## Fix 1 — Post-session `current_energy_raw` zeroing guard
- `custom_components/foxess_charger/energy_guard.py` (lines 109–120, 181–184): added `session_active: bool = True` to `decide_energy_reading`; when `allow_decrease` is true and `not session_active`, accepts `raw <= NEAR_ZERO_RAW_UNITS` immediately without requiring `NEAR_ZERO_CONFIRM_POLLS`. Active-session drops still behave identically.
- `custom_components/foxess_charger/energy.py` (lines 78–91, 106–120): threaded `session_active: bool = True` through `EnergyTracker.apply()` and `_sanitize()` into `decide_energy_reading()`.
- `custom_components/foxess_charger/coordinator.py` (lines 176–182): passed `session_active=self.sessions.active` into `self.energy.apply()`.
- Tests: `tests/test_energy_sanitization.py` (`test_post_session_zero_accepted_immediately_without_rejection`, `test_inactive_non_near_zero_drop_and_total_zero_still_rejected`), `tests/test_energy_guard.py` (`test_near_zero_drop_accepted_immediately_when_no_session_active`).

## Fix 2 — Deduplicate repeated Modbus connection-error logs
- `custom_components/foxess_charger/modbus_client.py` (lines 158, 255–274, 360–365, 396–401, 432–437): added `self._failing` flag and `_mark_ok()`. `_fail()` logs the first failure at `level` and subsequent failures at `DEBUG` until a transaction succeeds (reset/reconnect behaviour untouched); `_mark_ok()` logs one `INFO` recovery line and clears `_failing`.
- Tests: `tests/test_modbus_client.py` (`TestFailureLogDeduplication::test_repeated_connection_errors_log_once_then_debug_and_info_on_recovery`).

## Fix 3 — Solar surplus blueprint fail-safe back-off & unplug re-check
- `blueprints/automation/foxess_charger/solar_surplus_charging.yaml` (lines 407–486):
  - 3a) Kept `mode: single` and replaced the blind `delay: seconds: 60` after a refused `switch.turn_on` with an interruptible `wait_template` (`timeout: seconds: 60`, `continue_on_timeout: true`) plus a post-wait fail-safe `switch.turn_off` guard. Why not `mode: restart`: `mode: restart` is NOT safe here — every surplus grid-sensor update would cancel the 60 s back-off and immediately retry `switch.turn_on`, defeating the throttle, and would also cancel in-flight `number.set_value` / `switch.turn_on` service calls mid-poll. An interruptible `wait_template` under `mode: single` keeps surplus retries throttled for 60 s while waking immediately if the grid sensor becomes unavailable/bad unit, over-import occurs, or `charging_switch` turns on / `intent_enabled` becomes true (and immediately stops charging if active/armed during a fail-safe).
  - 3b) Re-evaluated live `connected_now` (matching `car_connected`: `vehicle_connected` input, sibling plug binary sensor, and sibling status sensor) and live `grid_power_sensor` unit inside the post-staging condition immediately before `switch.turn_on`.
- Tests: `tests/test_32_r2_blueprint_disarm.py` (`test_refused_turn_on_is_throttled` updated for `wait_template`, added `test_refused_turn_on_backoff_wakes_for_failsafe_and_overimport`), `tests/test_32_r6_2_blueprint_recheck_before_turn_on.py` (`test_no_turn_on_when_car_unplugs_during_staging`).

## Fix 4 — Sync `needs_human` Repairs issue on poll failure
- `custom_components/foxess_charger/coordinator.py` (lines 197–207): before raising `UpdateFailed`, reads `getattr(self.controller, "needs_human", False) is True` (guarded so neither property lookup nor `_sync_needs_human_issue` can raise or mask `UpdateFailed`) and calls `self._sync_needs_human_issue(needed)`.
- Tests: `tests/test_repair_issue_313.py` (`test_issue_synced_when_poll_fails_while_offline`).

## Fix 5 — `allowed_charge_time` / `allowed_charge_energy` "no limit" (`0xFFFF`) — STOPPED (unclear)
- Checked `SPEC.md`, `const.py`, `README.md`, `CHANGELOG.md`, `CONTRACTS.md`, and the workspace (no protocol register table / `docs/` exists in the repo).
- Neither `SPEC.md` nor any repo doc specifies what writing `0` means on `0x3003`/`0x3004` (whether `0` means unlimited or 0 min / 0 kWh blocking charging), nor whether FoxESS firmware accepts writing `0xFFFF` via FC16 (vs treating `0xFFFF` as a read-only idle sentinel).
- Additionally, both options conflict with frozen tests: changing `native_max_value` (`max+1`) breaks `tests/test_compat_inventory.py:39-40` and `tests/snapshots/test_contract_snapshot.ambr`, while mapping `0 -> 0xFFFF` breaks `tests/snapshots/test_contract_snapshot.ambr` (`NUMBER_INPUTS` asserts writing `0` sends raw `0`). Stopped on Fix 5 per brief.

## Changelog
- `CHANGELOG.md` (lines 3–9): added `## Unreleased (3.2.0-beta.3)` covering the 4 implemented fixes.
