"""Choose a UI language and load its bundled message catalog."""

from functools import lru_cache
from http.cookies import CookieError, SimpleCookie
import json


LANGUAGE_COOKIE = "marstek_language"
LANGUAGES = {
    "en": "English", "de": "Deutsch", "nl": "Nederlands", "fr": "Français",
    "it": "Italiano", "sv": "Svenska", "el": "Ελληνικά", "es": "Español",
    "pl": "Polski", "ro": "Română", "uk": "Українська", "ru": "Русский",
    "cs": "Čeština", "hu": "Magyar", "fil": "Filipino", "ja": "日本語",
    "th": "ภาษาไทย", "pt": "Português", "tr": "Türkçe", "zh-Hans": "中文简体",
    "zh-Hant": "中文繁體", "nb": "Norsk",
}


def _language_ranges(header):
    choices = []
    for item in header[:4096].split(","):
        tag, _, options = item.strip().partition(";")
        quality = 1.0
        if options:
            key, _, number = options.strip().partition("=")
            try:
                quality = float(number) if key.strip().lower() == "q" else 0
            except ValueError:
                continue
        if tag and 0 < quality <= 1:
            choices.append((quality, tag.strip().lower()))
    return [tag for _, tag in sorted(choices, key=lambda item: item[0], reverse=True)]


def _system_language(header, available):
    for tag in _language_ranges(header):
        base, *variants = tag.split("-")
        if base == "zh":
            traditional = "hant" in variants or ("hans" not in variants and any(region in variants for region in ("tw", "hk", "mo")))
            code = "zh-Hant" if traditional else "zh-Hans"
            if code in available:
                return code
            alternate = "zh-Hans" if traditional else "zh-Hant"
            if alternate in available:
                return alternate
        else:
            code = {"no": "nb", "nn": "nb", "tl": "fil"}.get(base, base)
            if code in available:
                return code
    return "en" if "en" in available else "ru"


@lru_cache(maxsize=64)
def _messages(path):
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(content, dict):
        return {}
    return {source: message for source, message in content.items() if isinstance(message, str) and message}


def language_catalog(directory, cookie_header, accept_language):
    languages = {code: name for code, name in LANGUAGES.items()
                 if code == "ru" or _messages(directory / (code + ".json"))}
    try:
        cookies = SimpleCookie(cookie_header)
    except CookieError:
        cookies = SimpleCookie()
    saved = cookies.get(LANGUAGE_COOKIE)
    preference = saved.value if saved else "ru"
    if preference != "system" and preference not in languages:
        preference = "ru"
    locale = _system_language(accept_language, languages) if preference == "system" else preference
    messages = _messages(directory / (locale + ".json")) if locale != "ru" else {}
    return {"locale": locale, "preference": preference, "languages": languages, "messages": messages}
