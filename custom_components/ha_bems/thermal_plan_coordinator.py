"""Persistent, feed-forward storage state and hierarchical thermal planning."""

from datetime import UTC, timedelta
import json
import logging

from homeassistant.core import callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MODULE_OUTDOOR_TEMP
from .forecast import FILL_MARKER, MAX_FILL_INTERVALS, ForecastCoverageError, parse_timestamp, validate_forecast
from .forecast_input import _async_read_forecast
from .import_registry import coordinators, planners, read_forecast_import
from .operation_constraints import (constraint_dependencies, constraint_selection, force_on_selection,
                                    read_constraint_forecast, read_force_on_forecast, validate_hierarchy)
from .thermal_milp import InfeasiblePlanError, required_runtimes, solve_plan, validate_plan_settings

_LOGGER = logging.getLogger(__name__)


def quarter_slot(now):
    """Use UTC slot IDs so repeated local hours at DST remain distinct."""
    return int(now.timestamp()) // 900


def model_key(config):
    keys = ("storage_duration_h", "storage_min_h", "storage_model_revision", "initial_storage_h",
            "runtime_model", "runtime_h_per_24h", "runtime_points", "runtime_min_h", "runtime_max_h",
            "runtime_temperature_entry_id", "heating_cutoff_enabled", "heating_cutoff_c")
    return json.dumps({key: 0 if key == "storage_min_h" else config.get(key) for key in keys}, sort_keys=True)


def aligned_values(reference, other, key):
    index = {row["start"]: row for row in other}
    result = []
    for row in reference:
        matching = index.get(row["start"])
        if matching is None or matching["end"] != row["end"]:
            raise ValueError("All planner input forecasts must match the same 15-minute intervals")
        if matching.get(FILL_MARKER):
            row[FILL_MARKER] = True
        result.append(matching[key])
    return result


def projected_state(plan, now):
    """Advance only along the published plan, never by equipment feedback."""
    previous = plan["initial_previous_operation"]
    elapsed = plan["initial_previous_elapsed_h"]
    for row in plan["forecast"]:
        start = parse_timestamp(row["effective_start"])
        end = parse_timestamp(row["end"])
        if now < start:
            break
        if now == start:
            return row["storage_start_h"], previous, elapsed, None
        if row["operation"] != previous:
            previous, elapsed = row["operation"], 0
        consumed = (min(now, end) - start).total_seconds() / 3600
        if consumed < 0:
            raise ValueError("Stored plan timestamps are inconsistent")
        elapsed += consumed
        if now < end:
            level = row["storage_start_h"] + (row["operation"] - row["runtime_h_per_24h"] / 24) * consumed
            return level, previous, elapsed, previous
        if now == end:
            return row["storage_end_h"], previous, elapsed, None
    raise ValueError("Feed-forward plan has expired; edit the initial storage level to restart the model")


async def read_plan_inputs(hass, config, now):
    from .optimization import current_run, cost_owner, input_state

    if current_run(hass) and cost_owner(hass, config["cost_entity"]):
        state = input_state(hass, config["cost_entity"])
        rows = validate_forecast(state.attributes["forecast"], now, "cost_eur_per_timestep", False)
        info = {"source_updated_at": state.attributes["source_updated_at"]}
    else:
        rows, info = await _async_read_forecast(hass, {"forecast_entity": config["cost_entity"]},
            "Thermal runtime cost", "EUR/timestep", "cost_eur_per_timestep", False)
    rows = rows[:289]
    temperatures = None
    if config["runtime_model"] == "lookup":
        other, _ = read_forecast_import(hass, config.get("runtime_temperature_entry_id"), MODULE_OUTDOOR_TEMP, now)
        temperatures = aligned_values(rows, other, "temperature_c")
    allowed = [1] * len(rows)
    if (other := read_constraint_forecast(hass, config, now)) is not None:
        allowed = aligned_values(rows, other, "allowed")
    forced_on = [0] * len(rows)
    if (other := read_force_on_forecast(hass, config, now)) is not None:
        forced_on = aligned_values(rows, other, "allowed")
    if sum(row.get(FILL_MARKER, False) for row in rows) > MAX_FILL_INTERVALS:
        raise ForecastCoverageError("Combined planner inputs contain more than four filled intervals")
    return rows, required_runtimes(config, temperatures, len(rows)), allowed, forced_on, info


class ThermalPlanCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, parent=None):
        super().__init__(hass, _LOGGER, name=entry.title, config_entry=parent or entry,
                         update_interval=None)
        self.config = {**entry.data, **entry.options}
        self.config.pop("storage_min_h", None)
        self.identifier = entry.entry_id
        self._store = Store(hass, 1, f"{DOMAIN}.thermal_plan.{self.identifier}")
        self._loaded = False
        self._plan = None
        self._last_solve_slot = None
        self._slot_error = None
        self.awaiting_inputs = True
        self.plan_status = "waiting_for_inputs"
        self._previous_health = None
        self._failure_notified = False
        # Changes to the storage/demand model explicitly restart its estimate.
        self._model_key = model_key(self.config)

    async def async_restore_plan(self):
        """Restore published history while waiting for the next common clock tick."""
        saved = await self._store.async_load()
        self._loaded = True
        if not saved or saved.get("model_key") != self._model_key:
            return
        self._plan = saved["plan"]
        now = dt_util.now().astimezone(UTC)
        retained = self.retained_plan(now, "Waiting for the next Optimization Manager run")
        if retained:
            self.data = retained
            self._last_solve_slot = quarter_slot(parse_timestamp(self._plan["generated_at"]))
            self.plan_status = self._plan["solver_status"]

    def retained_plan(self, now, reason):
        """Keep advancing the last published plan during a bounded refresh gap."""
        if not self._plan or now - parse_timestamp(self._plan["generated_at"]) > timedelta(hours=1):
            return None
        try:
            validate_forecast(self._plan["forecast"], now, "operation", True)
            value = projected_state(self._plan, now)[0]
        except ValueError:
            return None
        return {**self._plan, "value": value, "using_previous_plan": True, "refresh_error": reason}

    @callback
    def _async_refresh_finished(self):
        # Consecutive failed refreshes normally suppress coordinator updates.
        # Keep changed diagnostic states/reasons visible without extra solves.
        health = (self.last_update_success, self.plan_status, str(self.last_exception))
        if (not self.last_update_success and self._previous_health is not None
                and not self._previous_health[0] and health != self._previous_health):
            self.async_update_listeners()
        self._previous_health = health

    async def _async_update_data(self):
        from .optimization import managed_result, UNMANAGED, current_run

        existing = managed_result(self)
        if existing is not UNMANAGED:
            return existing
        now = dt_util.now().astimezone(UTC)
        if not current_run(self.hass) and self._last_solve_slot == quarter_slot(now):
            if self._slot_error:
                if retained := self.retained_plan(now, self._slot_error):
                    return retained
                raise UpdateFailed(self._slot_error)
            # Parent requests, duplicate startup callbacks and input updates
            # must not launch a second solve in an already calculated slot.
            return {**self._plan, "value": projected_state(self._plan, now)[0]}
        try:
            result = await self._calculate()
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, OSError) as err:
            self.plan_status = ("infeasible" if isinstance(err, InfeasiblePlanError)
                                else "waiting_for_inputs" if self.awaiting_inputs else "error")
            if self._last_solve_slot == quarter_slot(now):
                self._slot_error = str(err)
            if retained := self.retained_plan(now, str(err)):
                return retained
            if not self._failure_notified:
                from homeassistant.components import persistent_notification

                persistent_notification.async_create(self.hass,
                    f"Thermal operation planner {self.name}: {err}. Check inputs and constraints; no valid new recommendation is available.",
                    title="BEMS thermal planning needs attention", notification_id=f"{DOMAIN}_thermal_{self.identifier}")
                self._failure_notified = True
            raise UpdateFailed(str(err)) from err
        self.plan_status = result["solver_status"]
        if self._failure_notified:
            from homeassistant.components import persistent_notification

            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_thermal_{self.identifier}")
            self._failure_notified = False
        return result

    async def _calculate(self):
        from .optimization import current_run, plan_snapshot

        run = current_run(self.hass)
        now = dt_util.now().astimezone(UTC)
        self.awaiting_inputs = False
        validate_plan_settings(self.config)
        validate_hierarchy(self.hass, self.identifier, self.config)
        # Readiness retries may finish a startup/scheduled run whose inputs
        # were still updating. They cannot repeat an actual solver attempt.
        self.awaiting_inputs = True
        for upstream in sorted(constraint_dependencies(self.hass, self.config)):
            coordinator = planners(self.hass).get(upstream)
            if coordinator is None:
                raise ValueError("The upstream thermal planner is not loaded")
            if run:
                plan_snapshot(self.hass, upstream)
            else:
                await coordinator.async_request_refresh()
            if not run and not coordinator.last_update_success:
                raise ValueError("The upstream thermal planner has no valid plan")
        source, mode = constraint_selection(self.hass, self.config)
        force_on_source = force_on_selection(self.hass, self.config)
        imports = {ref.split(":", 1)[1] for ref in (source, force_on_source)
                   if ref and ref.startswith("imported:")}
        for reference in sorted(imports):
            coordinator = coordinators(self.hass).get(reference)
            if coordinator is None:
                raise ValueError("The selected operation constraint import is not loaded")
            if not run:
                await coordinator.async_request_refresh()
        rows, runtimes, allowed, forced_on, info = await read_plan_inputs(self.hass, self.config, now)
        self.awaiting_inputs = False
        # Regular runs model the complete clock-aligned quarter-hour, even
        # though input validation/solver dispatch happens milliseconds later.
        # Only an initial startup/reload solve uses a partial first interval.
        planning_at = now
        if self._last_solve_slot is not None:
            planning_at = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
        if run:
            planning_at = run.now
            if run.reason == "scheduled" and self._plan:
                planning_at = run.now.replace(minute=(run.now.minute // 15) * 15, second=0, microsecond=0)
        if not self._loaded:
            saved = await self._store.async_load()
            if saved and saved.get("model_key") == self._model_key:
                self._plan = saved["plan"]
            self._loaded = True
        low, high = 0, self.config["storage_duration_h"]
        if self._plan:
            level, previous, elapsed, fixed = projected_state(self._plan, planning_at)
            if not low - 1e-7 <= level <= high + 1e-7:
                raise ValueError("Projected storage level is outside its limits")
        else:
            level = self.config.get("initial_storage_h")
            if level is None:
                level = low + (high - low) / 2
            previous, elapsed, fixed = 0, 72, None
        # Recompute from capacity, including when resuming a pre-update plan.
        # Keep the projected state/on-off history; do not inherit its old target.
        terminal = high / 2
        durations = [(parse_timestamp(row["end"]) - max(planning_at, parse_timestamp(row["start"]))).total_seconds() / 3600 for row in rows]
        self._last_solve_slot = quarter_slot(now)
        self._slot_error = None
        result = await self.hass.async_add_executor_job(solve_plan,
            [row["cost_eur_per_timestep"] for row in rows], runtimes, durations, level,
            {**self.config, "solver_time_limit_s": run.solver_limit} if run else self.config,
            previous, elapsed, allowed, fixed, terminal, forced_on)
        if dt_util.now() >= parse_timestamp(rows[0]["end"]):
            raise ValueError("A timestep elapsed during optimization; waiting for refreshed forecasts")
        forecast = [{"start": row["start"], "end": row["end"],
            "effective_start": max(planning_at, parse_timestamp(row["start"])).isoformat(),
            "operation": operation, "forced_on": forced_on[i], "storage_start_h": result["storage"][i],
            "storage_end_h": result["storage"][i + 1], "runtime_h_per_24h": runtimes[i], "allowed": allowed[i]}
            for i, (row, operation) in enumerate(zip(rows, result["operations"]))]
        for source_row, output_row in zip(rows, forecast):
            if source_row.get(FILL_MARKER):
                output_row[FILL_MARKER] = True
        plan = {"value": level, "forecast": forecast, "schema_version": 1, "interval_minutes": 15,
            "planner_item_id": self.identifier, "module": "thermal_storage_milp",
            "generated_at": now.isoformat(), "source_updated_at": now.isoformat(),
            "calculation_interval_minutes": 15, "calculation_schedule": "quarter_hour_clock",
            "state_basis": "feed_forward_assuming_plan_is_followed", "feedback_used": False,
            "initial_previous_operation": previous, "initial_previous_elapsed_h": elapsed,
            "terminal_storage_min_h": terminal, "storage_min_h": low, "storage_max_h": high,
            "cost_entity": self.config["cost_entity"], "constraint_source": source, "constraint_mode": mode,
            "force_on_source": force_on_source,
            "runtime_model": self.config["runtime_model"], "input_source_updated_at": info["source_updated_at"],
            "using_previous_plan": False,
            "filled_previous_intervals": sum(row.get(FILL_MARKER, False) for row in forecast),
            **{key: value for key, value in result.items() if key not in ("storage", "operations")}}
        if not run:
            await self._store.async_save({"model_key": self._model_key, "plan": plan})
        self._plan = plan
        return plan
