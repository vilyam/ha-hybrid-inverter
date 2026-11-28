"""The single place where entry, option and page key names are spelled (the Store's are core/persist.py's)."""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

# ---------------------------------------------------------------- entry.data
DATA_TRANSPORT = "transport"
DATA_PORT = "port"
DATA_BAUDRATE = "baudrate"
DATA_BYTESIZE = "bytesize"
DATA_PARITY = "parity"
DATA_STOPBITS = "stopbits"
DATA_HOST = "host"
DATA_TCP_PORT = "tcp_port"
DATA_DEVICE_ID = "device_id"
DATA_FAMILY_ID = "family_id"
DATA_PROFILE_ID = "profile_id"
DATA_IDENTITY = "identity"
DATA_HAS_PV = "has_pv"

# ---------------------------------------------------------------- entry.options (every one stored at creation)
OPT_CONTROL_LEVEL = "control_level"
OPT_ALLOW_AUTOMATIONS = "allow_automations"
OPT_BATTERY_POWER_SOURCE = "battery_power_source"
OPT_BATTERY_POWER_INVERTED = "battery_power_inverted"
OPT_BATTERY_DEADBAND_W = "battery_deadband_w"
OPT_CHARGE_VOLTAGE_MAX_V = "charge_voltage_max_v"
OPT_CHARGE_CURRENT_MAX_A = "charge_current_max_a"
OPT_GRID_WINDOW = "grid_window"
OPT_GRID_WINDOW_MIN_V = "grid_window_min_v"
OPT_GRID_WINDOW_MAX_V = "grid_window_max_v"
OPT_GRID_LOSS_SAMPLES = "grid_loss_samples"
OPT_GRID_RESTORE_AFTER_S = "grid_restore_after_s"
OPT_LIVE_INTERVAL_S = "live_interval_s"
OPT_SETTINGS_INTERVAL_S = "settings_interval_s"
OPT_WRITE_MIN_INTERVAL_S = "write_min_interval_s"
OPT_WRITE_DAILY_LIMIT = "write_daily_limit"
OPT_IGNORED_WARNINGS = "ignored_warnings"

# ---------------------------------------------------------------- the options pages (each option on exactly one)
PAGE_CONTROL = "control"
PAGE_BATTERY = "battery"
PAGE_GRID = "grid"
PAGE_POLLING = "polling"
PAGE_WRITE_LIMITS = "write_limits"
PAGE_WARNINGS = "warnings"
PAGES: tuple[str, ...] = (PAGE_CONTROL, PAGE_BATTERY, PAGE_GRID, PAGE_POLLING, PAGE_WRITE_LIMITS, PAGE_WARNINGS)
PAGE_KEYS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    PAGE_CONTROL: (OPT_CONTROL_LEVEL, OPT_ALLOW_AUTOMATIONS),
    PAGE_BATTERY: (OPT_BATTERY_POWER_SOURCE, OPT_BATTERY_POWER_INVERTED, OPT_BATTERY_DEADBAND_W),
    PAGE_GRID: (OPT_GRID_WINDOW, OPT_GRID_WINDOW_MIN_V, OPT_GRID_WINDOW_MAX_V, OPT_GRID_LOSS_SAMPLES,
                OPT_GRID_RESTORE_AFTER_S),
    PAGE_POLLING: (OPT_LIVE_INTERVAL_S, OPT_SETTINGS_INTERVAL_S),
    PAGE_WRITE_LIMITS: (OPT_WRITE_MIN_INTERVAL_S, OPT_WRITE_DAILY_LIMIT, OPT_CHARGE_VOLTAGE_MAX_V,
                        OPT_CHARGE_CURRENT_MAX_A),
    PAGE_WARNINGS: (OPT_IGNORED_WARNINGS,),
})
