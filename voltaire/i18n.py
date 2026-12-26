"""Localization support for Voltaire.

Contributed by Miroslav Fotyi (Dejmon) with the Czech translation.
"""

import gettext
import logging
import os
from pathlib import Path

_DOMAIN = "voltaire"


def _language_preferences():
    """Return gettext language candidates from the user's locale environment.

    The source strings are English, so English ends the list: a user who
    prefers English first and Czech second should get English.
    """
    raw = (
        os.environ.get("LANGUAGE")
        or os.environ.get("LC_ALL")
        or os.environ.get("LC_MESSAGES")
        or os.environ.get("LANG")
        or ""
    )
    languages = []
    for item in raw.split(":"):
        item = item.strip().split(".", 1)[0].split("@", 1)[0]
        if not item:
            continue
        base = item.split("_", 1)[0]
        if base in ("C", "POSIX", "en"):
            break
        for candidate in (item, base):
            if candidate not in languages:
                languages.append(candidate)
    return languages


def _locale_dir():
    """Where compiled catalogues live: override, source checkout, or system."""
    override = os.environ.get("VOLTAIRE_LOCALE_DIR")
    if override:
        return override
    checkout = Path(__file__).resolve().parent.parent / "locale"
    return str(checkout) if checkout.is_dir() else "/usr/share/locale"


def _load():
    """The user's catalogue, or English if it is missing or damaged."""
    try:
        return gettext.translation(
            _DOMAIN, localedir=_locale_dir(),
            languages=_language_preferences(), fallback=True)
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not read the translation, using English", exc_info=True)
        return gettext.NullTranslations()


_translation = _load()
_ = _translation.gettext
ngettext = _translation.ngettext


def N_(message):
    """Mark a string for translation without translating it here."""
    return message
