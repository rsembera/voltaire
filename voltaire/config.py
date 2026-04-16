"""Voltaire configuration — reads ~/.config/voltaire/voltaire.conf.

All settings have sensible defaults so the file is optional.
Users can create the file to override any value.

Example config file:
    [daemon]
    interval_seconds = 60

    [notifications]
    enabled = true
    low_battery_pct = 20
    critical_battery_pct = 10
"""

import configparser
import os
from pathlib import Path


_DEFAULTS = {
    "daemon": {
        "interval_seconds": "60",
    },
    "notifications": {
        "enabled": "true",
        "low_battery_pct": "20",
        "critical_battery_pct": "10",
    },
}


def get_config_path():
    config_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "voltaire"
    return config_dir / "voltaire.conf"


def load():
    """Load and return config. Falls back to defaults if file is absent or malformed."""
    parser = configparser.ConfigParser()

    # Seed with defaults first
    for section, values in _DEFAULTS.items():
        parser[section] = values

    config_path = get_config_path()
    if config_path.exists():
        try:
            parser.read(config_path)
        except configparser.Error as e:
            # Malformed config — log and continue with defaults
            import logging
            logging.getLogger(__name__).warning(
                "Could not parse config file %s: %s — using defaults", config_path, e
            )

    return parser


def write_default():
    """Write a default config file if none exists. Creates the directory if needed."""
    config_path = get_config_path()
    if config_path.exists():
        return
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        "# Voltaire configuration\n"
        "# All values shown are defaults. Uncomment and edit to override.\n\n"
        "[daemon]\n"
        "# interval_seconds = 60\n\n"
        "[notifications]\n"
        "# enabled = true\n"
        "# low_battery_pct = 20\n"
        "# critical_battery_pct = 10\n"
    )
