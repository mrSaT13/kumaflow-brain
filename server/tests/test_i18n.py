"""Локализация: Accept-Language, дефолт и сообщения API."""
from app.services import i18n


class _Req:
    def __init__(self, header: str = ""):
        self.headers = {"accept-language": header} if header else {}


def test_normalize():
    assert i18n.normalize("en-US,en;q=0.9") == "en"
    assert i18n.normalize("ru-RU") == "ru"
    assert i18n.normalize("de-DE,de;q=0.8") == "ru"
    assert i18n.normalize(None) == "ru"
    assert i18n.normalize("") == "ru"


def test_locale_of_and_msg():
    assert i18n.locale_of(_Req("en-US,en;q=0.9")) == "en"
    assert i18n.locale_of(_Req()) == "ru"
    assert i18n.msg(_Req("en"), "нет сети", "no network") == "no network"
    assert i18n.msg(_Req("ru"), "нет сети", "no network") == "нет сети"
