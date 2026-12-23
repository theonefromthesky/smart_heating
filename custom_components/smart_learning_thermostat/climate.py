"""The Core Logic for Smart Heating."""
import asyncio
import logging
from datetime import timedelta

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
    HVACAction,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    UnitOfTemperature,
    STATE_ON,
    STATE_OFF,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

# Import your custom constants to ensure sync
from .const import (
    CONF_HEATER,
    CONF_SENSOR,
    CONF_SCHEDULE,
    CONF_ENABLE_PREHEAT,
    CONF_ENABLE_OVERSHOOT,
    CONF_ENABLE_LEARNING,
    CONF_MAX_ON_TIME,
    CONF_MAX_PREHEAT_TIME,
    CONF_HYSTERESIS,
    CONF_MIN_BURN_TIME,
    CONF_MAX_HEAT_LOSS_TIME,
    CONF_COMFORT_TEMP,
    CONF_SETBACK_TEMP,
    CONF_OUTSIDE_SENSOR,
    CONF_WEATHER_SENSITIVITY,
    DEFAULT_HEAT_UP_RATE,
    DEFAULT_HEAT_LOSS_RATE,
    DEFAULT_OVERSHOOT,
    DEFAULT_HYSTERESIS,
    DEFAULT_MAX_ON_TIME,
    DEFAULT_MAX_PREHEAT_TIME,
    DEFAULT_MIN_BURN_TIME,
    DEFAULT_COMFORT_TEMP,
    DEFAULT_SETBACK_TEMP,
    DEFAULT_MAX_HEAT_LOSS_TIME,
    DEFAULT_WEATHER_SENSITIVITY,
    DEFAULT_MIN_OFF_TIME,
    DEFAULT_SENSOR_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, config_entry, async_add_entities):
    """Set up the Smart Heating platform."""
    async_add_entities([SmartThermostat(hass, config_entry)])


class SmartThermostat(ClimateEntity, RestoreEntity):
    """Representation of a Smart Learning Thermostat."""

    def __init__(self, hass: HomeAssistant, config_entry):
        self.hass = hass
        self._config_entry = config_entry

        # Identity
        self._attr_name = config_entry.data.get("name", "Smart Heating")
        self._attr_unique_id = config_entry.entry_id

        # Load Configuration
        self._load_config_options()

        # Entity Attributes
        self._attr_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
        )
        self._attr_preset_modes = ["none", "preheat"]
        self._attr_preset_mode = "none"

        # Concurrency guard
        self._control_lock = asyncio.Lock()

        # Operational State
        self._hvac_mode = HVACMode.OFF
        self._target_temp = self._setback_temp
        self._current_temp = None
        self._last_sensor_update = None
        self._is_active_heating = False

        # Logic Flags
        self._manual_mode = False
        self._override_until = None
        self._last_schedule_state = None
        self._preheat_latch = False

        # Learned Values (Persistent)
        self._heat_up_rate = DEFAULT_HEAT_UP_RATE
        self._heat_loss_rate = DEFAULT_HEAT_LOSS_RATE
        self._overshoot_temp = DEFAULT_OVERSHOOT
        self._outside_ref_temp = 10.0

        # Cycle Tracking (Heat Up)
        self._last_on_time = None
        self._heat_start_temp = None

        # Cycle Tracking (Heat Loss & Overshoot)
        self._last_off_time = None
        self._boiler_off_temp = None
        self._peak_temp_observed = None
        self._peak_temp_time = None
        self._heat_loss_tracking_active = False
        self._overshoot_learned_for_cycle = False

    def _load_config_options(self):
        """Read settings safely using constants."""
        options = self._config_entry.options
        data = self._config_entry.data

        def get_val(key, default=None):
            return options.get(key, data.get(key, default))

        # --- Entities ---
        self._heater_entity_id = get_val(CONF_HEATER)
        self._sensor_entity_id = get_val(CONF_SENSOR)
        self._schedule_entity_id = get_val(CONF_SCHEDULE)
        self._outside_sensor_id = get_val(CONF_OUTSIDE_SENSOR)

        # --- Toggles ---
        self._enable_preheat = get_val(CONF_ENABLE_PREHEAT, False)
        self._enable_overshoot = get_val(CONF_ENABLE_OVERSHOOT, False)
        self._enable_learning = get_val(CONF_ENABLE_LEARNING, False)

        # --- Numeric Settings ---
        self._hysteresis = get_val(CONF_HYSTERESIS, DEFAULT_HYSTERESIS)
        self._max_on_time = get_val(CONF_MAX_ON_TIME, DEFAULT_MAX_ON_TIME) * 60
        self._max_preheat_time = get_val(CONF_MAX_PREHEAT_TIME, DEFAULT_MAX_PREHEAT_TIME)
        self._min_burn_time = get_val(CONF_MIN_BURN_TIME, DEFAULT_MIN_BURN_TIME)
        self._max_heat_loss_time = get_val(CONF_MAX_HEAT_LOSS_TIME, DEFAULT_MAX_HEAT_LOSS_TIME)
        self._weather_sensitivity = get_val(CONF_WEATHER_SENSITIVITY, DEFAULT_WEATHER_SENSITIVITY)
        self._min_off_time = DEFAULT_MIN_OFF_TIME * 60
        self._sensor_timeout = timedelta(minutes=DEFAULT_SENSOR_TIMEOUT)

        # --- Temperatures ---
        self._comfort_temp = get_val(CONF_COMFORT_TEMP, DEFAULT_COMFORT_TEMP)
        self._setback_temp = get_val(CONF_SETBACK_TEMP, DEFAULT_SETBACK_TEMP)

    async def async_added_to_hass(self):
        """Run when entity is added."""
        await super().async_added_to_hass()

        # Restore State
        last_state = await self.async_get_last_state()
        if last_state:
            self._hvac_mode = (
                last_state.state
                if last_state.state in self._attr_hvac_modes
                else HVACMode.OFF
            )
            # ClimateEntity stores target temp under ATTR_TEMPERATURE ("temperature")
            restored_target = last_state.attributes.get(
                ATTR_TEMPERATURE,
                last_state.attributes.get("target_temp", self._setback_temp),
            )
            if restored_target is not None:
                self._target_temp = float(restored_target)

            self._heat_up_rate = last_state.attributes.get(
                "learned_heat_up_rate", DEFAULT_HEAT_UP_RATE
            )
            restored_loss_rate = last_state.attributes.get(
                "learned_heat_loss_rate", DEFAULT_HEAT_LOSS_RATE
            )
            # Guard against legacy negative DEFAULT_HEAT_LOSS_RATE values
            self._heat_loss_rate = (
                restored_loss_rate
                if restored_loss_rate is not None and restored_loss_rate > 0
                else DEFAULT_HEAT_LOSS_RATE
            )
            self._overshoot_temp = last_state.attributes.get(
                "learned_overshoot", DEFAULT_OVERSHOOT
            )
            self._outside_ref_temp = last_state.attributes.get(
                "learned_outside_ref_temp", 10.0
            )
            self._manual_mode = bool(last_state.attributes.get("manual_mode", False))
            override_str = last_state.attributes.get("override_until")
            if override_str:
                self._override_until = dt_util.parse_datetime(str(override_str))

        # --- SEED CURRENT SENSOR & SCHEDULE STATES ON STARTUP ---
        if self._sensor_entity_id:
            sensor_state = self.hass.states.get(self._sensor_entity_id)
            if sensor_state and sensor_state.state not in (
                STATE_UNAVAILABLE,
                STATE_UNKNOWN,
            ):
                try:
                    self._current_temp = float(sensor_state.state)
                    self._last_sensor_update = dt_util.now()
                except ValueError:
                    pass

        if self._schedule_entity_id:
            sched_state = self.hass.states.get(self._schedule_entity_id)
            if sched_state and sched_state.state not in (
                STATE_UNAVAILABLE,
                STATE_UNKNOWN,
            ):
                self._last_schedule_state = sched_state.state

        # --- SYNC INTERNAL BOILER STATE WITH REALITY ---
        if self._heater_entity_id:
            current_switch_state = self.hass.states.get(self._heater_entity_id)
            if current_switch_state and current_switch_state.state == STATE_ON:
                self._is_active_heating = True
                self._last_on_time = dt_util.now().timestamp()
            else:
                self._is_active_heating = False

        # Listeners
        if self._sensor_entity_id:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, [self._sensor_entity_id], self._async_sensor_changed
                )
            )

        if self._schedule_entity_id:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass,
                    [self._schedule_entity_id],
                    self._async_control_loop_event,
                )
            )

        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_control_loop, timedelta(minutes=1)
            )
        )

        await self._run_control_logic()

    # --- PROPERTIES ---
    @property
    def min_temp(self):
        return 5.0

    @property
    def max_temp(self):
        return 30.0

    @property
    def target_temperature_step(self):
        return 0.5

    @property
    def heat_up_rate(self):
        return self._heat_up_rate

    @property
    def heat_loss_rate(self):
        return self._heat_loss_rate

    @property
    def overshoot_temp(self):
        return self._overshoot_temp

    @property
    def hvac_action(self):
        if self._hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        return HVACAction.HEATING if self._is_active_heating else HVACAction.IDLE

    @property
    def current_temperature(self):
        return self._current_temp

    @property
    def target_temperature(self):
        return self._target_temp

    @property
    def hvac_mode(self):
        return self._hvac_mode

    @property
    def extra_state_attributes(self):
        return {
            "learned_heat_up_rate": round(self._heat_up_rate, 4),
            "learned_heat_loss_rate": round(self._heat_loss_rate, 4),
            "learned_overshoot": round(self._overshoot_temp, 2),
            "learned_outside_ref_temp": round(self._outside_ref_temp, 1),
            "weather_sensitivity": self._weather_sensitivity,
            "boiler_active": self._is_active_heating,
            "hysteresis": self._hysteresis,
            "manual_mode": self._manual_mode,
            "override_until": (
                self._override_until.isoformat() if self._override_until else None
            ),
            "preheat_latch": self._preheat_latch,
            "next_fire_timestamp": self._calculate_next_fire_time(),
        }

    # --- HELPER: GET OUTSIDE TEMP ---
    def _get_outside_temp(self):
        """Smartly fetch outside temp from Sensor OR Weather entity."""
        if not self._outside_sensor_id:
            return None

        state = self.hass.states.get(self._outside_sensor_id)
        if not state or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None

        # If it's a weather entity, look in attributes
        if self._outside_sensor_id.startswith("weather."):
            return state.attributes.get("temperature")

        # Otherwise assume it's a sensor state
        try:
            return float(state.state)
        except ValueError:
            return None

    # --- CONTROL METHODS ---

    async def async_set_temperature(self, **kwargs):
        """User manually sets temp (Override until next schedule event)."""
        if (temp := kwargs.get(ATTR_TEMPERATURE)) is not None:
            self._target_temp = temp
            self._manual_mode = True
            self._override_until = self._get_next_schedule_start()
            self._preheat_latch = False
            self._attr_preset_mode = "none"
            self.async_write_ha_state()
            await self._run_control_logic()

    async def async_set_hvac_mode(self, hvac_mode):
        self._hvac_mode = hvac_mode
        if hvac_mode == HVACMode.OFF:
            await self._set_boiler(False)
        self.async_write_ha_state()
        await self._run_control_logic()

    async def async_set_preset_mode(self, preset_mode):
        if preset_mode in self._attr_preset_modes:
            self._attr_preset_mode = preset_mode
            self.async_write_ha_state()

    # --- LOGIC HANDLERS ---

    async def _async_sensor_changed(self, event):
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            await self._run_control_logic()
            return
        try:
            self._current_temp = float(new_state.state)
            self._last_sensor_update = dt_util.now()

            if self._enable_learning and not self._is_active_heating:
                self._update_off_cycle_stats()

            await self._run_control_logic()
        except ValueError:
            pass

    async def _async_control_loop_event(self, event):
        await self._run_control_logic()

    async def _async_control_loop(self, now=None):
        await self._run_control_logic()

    async def _run_control_logic(self):
        """The brain of the thermostat (Single Source of Truth)."""
        async with self._control_lock:
            now = dt_util.now()

            # --- 1. DETECT SCHEDULE CHANGES & OVERRIDE EXPIRY ---
            # Always run this even when OFF or waiting on a sensor so transitions are never missed.
            if self._manual_mode and self._override_until and now >= self._override_until:
                _LOGGER.info(
                    "Override expiry reached (%s). Reverting to Auto.",
                    self._override_until,
                )
                self._manual_mode = False
                self._override_until = None

            if self._schedule_entity_id:
                sched_state = self.hass.states.get(self._schedule_entity_id)
                if sched_state and sched_state.state not in (
                    STATE_UNAVAILABLE,
                    STATE_UNKNOWN,
                ):
                    current_state = sched_state.state
                    if (
                        self._last_schedule_state is not None
                        and current_state != self._last_schedule_state
                    ):
                        _LOGGER.info(
                            "Schedule changed to %s. Resetting Auto/Manual/Latch.",
                            current_state,
                        )
                        self._manual_mode = False
                        self._override_until = None
                        if current_state == STATE_ON:
                            self._preheat_latch = False

                    self._last_schedule_state = current_state

            # --- 2. SAFETY & AVAILABILITY GATES ---
            if self._hvac_mode == HVACMode.OFF:
                await self._set_boiler(False)
                self.async_write_ha_state()
                return

            # Stale or unavailable sensor failsafe
            if self._sensor_entity_id:
                sensor_state = self.hass.states.get(self._sensor_entity_id)
                if sensor_state is None or sensor_state.state in (
                    STATE_UNAVAILABLE,
                    STATE_UNKNOWN,
                ):
                    if self._is_active_heating:
                        _LOGGER.warning(
                            "Safety: Temperature sensor %s is unavailable. Forcing boiler OFF.",
                            self._sensor_entity_id,
                        )
                    await self._set_boiler(False)
                    self.async_write_ha_state()
                    return

                if (
                    self._is_active_heating
                    and self._last_sensor_update is not None
                    and (now - self._last_sensor_update) > self._sensor_timeout
                ):
                    _LOGGER.warning(
                        "Safety: No temperature update from %s for over %s min while heating. Forcing boiler OFF.",
                        self._sensor_entity_id,
                        DEFAULT_SENSOR_TIMEOUT,
                    )
                    await self._set_boiler(False)
                    self.async_write_ha_state()
                    return

            if self._current_temp is None:
                await self._set_boiler(False)
                self.async_write_ha_state()
                return

            # --- 3. CALCULATE "AUTO" TARGET ---
            if not self._manual_mode:
                new_target = self._setback_temp
                self._attr_preset_mode = "none"

                if self._schedule_entity_id and self._last_schedule_state == STATE_ON:
                    new_target = self._comfort_temp

                elif self._enable_preheat and self._schedule_entity_id:
                    next_start = self._get_next_schedule_start()

                    should_preheat = False

                    if self._preheat_latch:
                        should_preheat = True
                    elif next_start:
                        diff = self._comfort_temp - self._current_temp
                        if diff > 0:
                            adjusted_rate = self._heat_up_rate
                            current_outside = self._get_outside_temp()

                            if (
                                current_outside is not None
                                and self._weather_sensitivity > 0
                            ):
                                delta_outside = self._outside_ref_temp - current_outside
                                if delta_outside > 0:
                                    penalty_factor = (
                                        delta_outside * self._weather_sensitivity
                                    ) / 100.0
                                    penalty_factor = min(0.8, penalty_factor)
                                    adjusted_rate = self._heat_up_rate * (
                                        1.0 - penalty_factor
                                    )
                                    _LOGGER.debug(
                                        "PREHEAT: Outside is %sC colder. Applying %s%% penalty.",
                                        delta_outside,
                                        round(penalty_factor * 100, 1),
                                    )

                            minutes_needed = diff / adjusted_rate
                            minutes_needed = min(minutes_needed, self._max_preheat_time)

                            if now >= (next_start - timedelta(minutes=minutes_needed)):
                                should_preheat = True
                                _LOGGER.info(
                                    "Preheat Triggered (Latched ON). Est Time: %sm",
                                    round(minutes_needed),
                                )
                                self._preheat_latch = True

                    if should_preheat:
                        new_target = self._comfort_temp
                        self._attr_preset_mode = "preheat"

                self._target_temp = new_target

            # --- 4. BOILER CONTROL ---
            overshoot = self._overshoot_temp if self._enable_overshoot else 0.0
            off_point = self._target_temp - overshoot
            on_point = self._target_temp - self._hysteresis

            heater_is_physically_on = False
            if self._heater_entity_id:
                phys_state = self.hass.states.get(self._heater_entity_id)
                if phys_state and phys_state.state == STATE_ON:
                    heater_is_physically_on = True

            if self._is_active_heating:
                if self._current_temp >= off_point:
                    _LOGGER.info(
                        "Target reached (%s >= %s). Boiler OFF.",
                        self._current_temp,
                        off_point,
                    )
                    await self._set_boiler(False)
                elif (
                    self._last_on_time
                    and (now.timestamp() - self._last_on_time) > self._max_on_time
                ):
                    _LOGGER.warning("Safety: Max boiler runtime exceeded. Forcing OFF.")
                    await self._set_boiler(False)
                else:
                    if not heater_is_physically_on:
                        _LOGGER.warning(
                            "WATCHDOG: Thermostat is Active, but Switch is OFF. Forcing Sync (ON)."
                        )
                        await self.hass.services.async_call(
                            "switch", "turn_on", {"entity_id": self._heater_entity_id}
                        )
            else:
                if self._current_temp <= on_point:
                    # Anti-short-cycling minimum off-time check
                    if (
                        self._last_off_time is not None
                        and (now.timestamp() - self._last_off_time) < self._min_off_time
                    ):
                        _LOGGER.debug(
                            "Demand detected, but boiler is in minimum off-time cooldown (%sm).",
                            DEFAULT_MIN_OFF_TIME,
                        )
                    else:
                        _LOGGER.info(
                            "Demand detected (%s <= %s). Boiler ON.",
                            self._current_temp,
                            on_point,
                        )
                        await self._set_boiler(True)
                else:
                    if heater_is_physically_on:
                        _LOGGER.warning(
                            "WATCHDOG: Thermostat is Idle, but Switch is ON. Forcing Sync (OFF)."
                        )
                        await self.hass.services.async_call(
                            "switch", "turn_off", {"entity_id": self._heater_entity_id}
                        )

            self.async_write_ha_state()

    async def _set_boiler(self, turn_on):
        if not self._heater_entity_id:
            return

        if turn_on and not self._is_active_heating:
            if self._enable_learning:
                self._finalize_heat_loss_learning()

            self._is_active_heating = True
            self._last_on_time = dt_util.now().timestamp()
            self._heat_start_temp = self._current_temp

            await self.hass.services.async_call(
                "switch", "turn_on", {"entity_id": self._heater_entity_id}
            )

        elif not turn_on and self._is_active_heating:
            self._is_active_heating = False
            now_ts = dt_util.now().timestamp()
            self._last_off_time = now_ts

            await self.hass.services.async_call(
                "switch", "turn_off", {"entity_id": self._heater_entity_id}
            )

            if self._enable_learning:
                self._learn_heat_up_rate()
                self._boiler_off_temp = self._current_temp
                self._peak_temp_observed = self._current_temp
                self._peak_temp_time = now_ts
                self._heat_loss_tracking_active = True
                self._overshoot_learned_for_cycle = False

    def _update_off_cycle_stats(self):
        if self._peak_temp_observed is None or self._current_temp is None:
            return
        now_ts = dt_util.now().timestamp()

        if self._current_temp > self._peak_temp_observed:
            self._peak_temp_observed = self._current_temp
            self._peak_temp_time = now_ts
        elif (
            not self._overshoot_learned_for_cycle
            and self._current_temp <= self._peak_temp_observed - 0.1
        ):
            # Temperature has peaked and started cooling — record overshoot
            self._track_overshoot_peak()

        if self._heat_loss_tracking_active and self._peak_temp_time is not None:
            duration_mins = (now_ts - self._peak_temp_time) / 60.0
            if duration_mins >= self._max_heat_loss_time:
                _LOGGER.info(
                    "Heat Loss Limit (%sm) reached. Capping calculation.",
                    self._max_heat_loss_time,
                )
                self._finalize_heat_loss_learning()
                self._heat_loss_tracking_active = False

    def _finalize_heat_loss_learning(self):
        if (
            self._peak_temp_observed is None
            or self._peak_temp_time is None
            or self._current_temp is None
        ):
            return
        if not self._heat_loss_tracking_active:
            return

        if not self._overshoot_learned_for_cycle:
            self._track_overshoot_peak()

        now_ts = dt_util.now().timestamp()
        duration_mins = (now_ts - self._peak_temp_time) / 60.0

        if duration_mins < 30:
            return
        delta_temp = self._peak_temp_observed - self._current_temp
        if delta_temp < 0.2:
            return

        calculated_rate = delta_temp / duration_mins
        new_rate = (self._heat_loss_rate * 0.8) + (calculated_rate * 0.2)
        self._heat_loss_rate = max(0.001, min(0.5, new_rate))

        _LOGGER.info(
            "LEARNING: Heat Loss Rate updated to %s (Delta %sC over %sm)",
            round(self._heat_loss_rate, 4),
            round(delta_temp, 2),
            round(duration_mins, 0),
        )

    def _learn_heat_up_rate(self):
        """Update Rate AND Reference Temp."""
        if (
            self._last_on_time is None
            or self._heat_start_temp is None
            or self._current_temp is None
        ):
            return

        now_ts = dt_util.now().timestamp()
        duration_mins = (now_ts - self._last_on_time) / 60.0
        delta_temp = self._current_temp - self._heat_start_temp

        _LOGGER.info(
            "DEBUG: Boiler ran for %s min. Temp changed by %sC.",
            round(duration_mins, 1),
            round(delta_temp, 2),
        )

        if duration_mins < self._min_burn_time:
            _LOGGER.info(
                "Learning Aborted: Burn time %sm is less than minimum %sm.",
                round(duration_mins, 1),
                self._min_burn_time,
            )
            return

        if delta_temp < 0.2:
            _LOGGER.info(
                "Learning Aborted: Temp rise %sC is too small (min 0.2C).",
                round(delta_temp, 2),
            )
            return

        calculated_rate = delta_temp / duration_mins
        new_rate = (self._heat_up_rate * 0.8) + (calculated_rate * 0.2)
        self._heat_up_rate = max(0.01, min(1.0, new_rate))

        current_outside = self._get_outside_temp()
        if current_outside is not None:
            new_ref = (self._outside_ref_temp * 0.8) + (current_outside * 0.2)
            self._outside_ref_temp = new_ref
            _LOGGER.info(
                "LEARNING SUCCESS! Rate: %s | Ref Outside Temp: %sC",
                round(self._heat_up_rate, 4),
                round(self._outside_ref_temp, 1),
            )
        else:
            _LOGGER.info(
                "LEARNING SUCCESS! Rate: %s (No outside temp available)",
                round(self._heat_up_rate, 4),
            )

    def _track_overshoot_peak(self):
        """Learn thermal overshoot using an 80/20 EMA once the post-burn peak is reached."""
        if (
            self._boiler_off_temp is None
            or self._peak_temp_observed is None
            or self._overshoot_learned_for_cycle
        ):
            return

        measured_overshoot = max(0.0, self._peak_temp_observed - self._boiler_off_temp)

        # Ignore implausible spikes (e.g., direct sunlight or cooking)
        if measured_overshoot > 3.0:
            _LOGGER.info(
                "Overshoot learning skipped: %sC exceeds sanity cap (3.0C).",
                round(measured_overshoot, 2),
            )
            self._overshoot_learned_for_cycle = True
            return

        new_overshoot = (self._overshoot_temp * 0.8) + (measured_overshoot * 0.2)
        self._overshoot_temp = max(0.0, min(3.0, new_overshoot))
        self._overshoot_learned_for_cycle = True

        _LOGGER.info(
            "LEARNING: Overshoot updated to %sC (Observed: %sC)",
            round(self._overshoot_temp, 2),
            round(measured_overshoot, 2),
        )

    def _get_next_schedule_start(self):
        if not self._schedule_entity_id:
            return None
        state = self.hass.states.get(self._schedule_entity_id)
        if not state:
            return None
        next_event = state.attributes.get("next_event")
        if next_event:
            return dt_util.parse_datetime(str(next_event))
        return None

    def _calculate_next_fire_time(self):
        if self._is_active_heating:
            return dt_util.now().isoformat()

        if self._schedule_entity_id:
            sched_state = self.hass.states.get(self._schedule_entity_id)
            if sched_state and sched_state.state == STATE_ON:
                return dt_util.now().isoformat()

        next_sched = self._get_next_schedule_start()
        if not next_sched:
            return None

        if not self._enable_preheat:
            return next_sched.isoformat()

        current = (
            self._current_temp
            if self._current_temp is not None
            else self._setback_temp
        )
        diff = self._comfort_temp - current

        if diff <= 0:
            return next_sched.isoformat()

        # --- SENSITIVITY LOGIC ---
        adjusted_rate = self._heat_up_rate
        current_outside = self._get_outside_temp()

        if current_outside is not None and self._weather_sensitivity > 0:
            delta_outside = self._outside_ref_temp - current_outside
            if delta_outside > 0:
                penalty_factor = (delta_outside * self._weather_sensitivity) / 100.0
                penalty_factor = min(0.8, penalty_factor)
                adjusted_rate = self._heat_up_rate * (1.0 - penalty_factor)

        minutes_needed = diff / adjusted_rate
        minutes_needed = min(minutes_needed, self._max_preheat_time)
        fire_time = next_sched - timedelta(minutes=minutes_needed)

        now = dt_util.now()
        if fire_time < now:
            return now.isoformat()

        return fire_time.isoformat()
