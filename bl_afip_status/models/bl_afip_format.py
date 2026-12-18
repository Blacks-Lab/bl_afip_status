"""Formato de la pantalla de cortes: hora local de la empresa, números argentinos, importes y duraciones."""
import pytz

DEFAULT_TZ = "America/Argentina/Buenos_Aires"


def bl_company_tz(company):
    try:
        return pytz.timezone(company.partner_id.tz or DEFAULT_TZ)
    except pytz.UnknownTimeZoneError:
        return pytz.timezone(DEFAULT_TZ)


def bl_local(company, value, fmt="%d/%m %H:%M:%S"):
    """Una hora guardada (UTC) en la hora local de la empresa."""
    if not value:
        return False
    return pytz.utc.localize(value).astimezone(bl_company_tz(company)).strftime(fmt)


def bl_ar_number(value, decimals=0):
    """186300.5 → «186.300,50»: punto de miles y coma decimal."""
    text = "{:,.{}f}".format(value or 0.0, decimals)
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def bl_money(value):
    """«$ 186.300»; con centavos solo si los tiene: «$ 8.400,50»."""
    cents = round(abs(value or 0.0) * 100) % 100
    return "$ " + bl_ar_number(value, 2 if cents else 0)


def bl_duration(seconds):
    """«40 s», «25 min 25 s», «2 h 5 min»."""
    seconds = max(0, int(round(seconds or 0)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return "%d h %d min" % (hours, minutes)
    if minutes:
        return "%d min %d s" % (minutes, secs)
    return "%d s" % secs
