# Brief: FoxESS 3.2.0-beta.3 — 5 narrow fixes

Workspace: this folder (git branch release/3.2-beta3, based on origin/release/3.2).
Source review: ../FOXESS_3.2.0-beta.2_REVIEW_2026-12-03.md (read only the sections named below).

Rules
- Only edit files under custom_components/foxess_charger/, blueprints/, tests/, CHANGELOG.md.
- Minimal fixes. No refactors, no renames, no unrelated cleanup.
- Do NOT touch the controller safety logic (latch, stop fallback, single-writer, read-back confirmation).
- Add or extend a pytest test for each fix that would FAIL on the old code. You cannot run Python here; Claude runs the tests.
- Commit each fix separately: "3.2 B3-<n>: <summary>". Do not push. Do not change the version.
- Log what you did per fix in WORKLOG.md (file, lines, test name). Keep it short.
- Grep, don't read whole big files (controller.py is 2,168 lines).

Fixes
1. Review item 1: false energy rejection when the charger zeroes current_energy_raw after a session ends
   (energy.py, energy_guard.py, coordinator.py). When decreases are allowed and no session is active,
   accept a drop to <= NEAR_ZERO_RAW_UNITS without a rejection, warning or diag_energy_rejections increment.
   An implausible drop DURING an active session must still be rejected exactly as now.
2. Review item 2: repeated Modbus connection-error ERROR logs (modbus_client.py _fail()). Log the first
   failure at its current level, then DEBUG until a transaction succeeds; on recovery log one INFO line.
   Behaviour (reset/reconnect) must not change.
3. Review item 9: blueprints/automation/foxess_charger/solar_surplus_charging.yaml.
   a) The 60 s delay after a refused switch.turn_on must not block the fail-safe triggers
      (grid sensor unavailable, over-import). Simplest acceptable fix: switch to mode: restart only if all
      branches are restart-safe, otherwise move the back-off to a timestamp/condition check instead of a delay.
      Say which you chose and why in WORKLOG.md.
   b) Re-check car_connected immediately before switch.turn_on after number.set_value.
4. Review item 5: coordinator.py — needs_human Repairs issue must be synced even when the poll fails
   (call _sync_needs_human_issue before raising UpdateFailed, guarded so it cannot raise).
5. Review item 10, number.py allowed_charge_time / allowed_charge_energy: give the user a way to set
   "no limit" (0xFFFF) back from HA. Simplest: treat the number's max+1 or a documented 0 meaning? Check
   the protocol docs/SPEC.md for what 0 means on this register first; pick the option that cannot
   accidentally block charging, and explain it in WORKLOG.md. If unclear, STOP on this fix and say so.

Finish: add an "Unreleased (3.2.0-beta.3)" section to CHANGELOG.md listing the 5 fixes, one line each.
Final reply: under 15 lines — commits made, anything skipped or unclear.
