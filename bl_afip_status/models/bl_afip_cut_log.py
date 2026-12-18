"""Enmascarado de credenciales para todo lo que se guarda de un corte: el archivo aparte, las líneas del log copiadas al
corte y lo que se muestra en pantalla.

El CUIT queda a la vista: identifica la empresa y no sirve para entrar a ARCA.
"""
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

try:
    import fcntl
except ImportError:  # los servidores son Linux; sin fcntl se escribe sin candado
    fcntl = None

import pytz

from odoo.tools import config

_TAG_VALUE = r"(?:(?!</?(?:\w+:)?{tag}\b).)*?"

_MASKS = (
    # Ticket de acceso de WSAA, en XML o escapado dentro de otro XML.
    (re.compile(r"(<(?:\w+:)?token>)" + _TAG_VALUE.format(tag="token") + r"(</(?:\w+:)?token>)", re.I | re.S), r"\1****\2"),
    (re.compile(r"(<(?:\w+:)?sign>)" + _TAG_VALUE.format(tag="sign") + r"(</(?:\w+:)?sign>)", re.I | re.S), r"\1****\2"),
    (re.compile(r"(&lt;(?:\w+:)?token&gt;).*?(&lt;/(?:\w+:)?token&gt;)", re.I | re.S), r"\1****\2"),
    (re.compile(r"(&lt;(?:\w+:)?sign&gt;).*?(&lt;/(?:\w+:)?sign&gt;)", re.I | re.S), r"\1****\2"),
    # Certificados y claves privadas.
    (re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----", re.S), "[PEM]"),
    # Clave=valor, como los arma pyafipws en sus trazas.
    (re.compile(r"\b(token|sign|password|passwd)(\s*=\s*)(['\"]?)[^\s'\"&,;<>)]+", re.I), r"\1\2\3****"),
    # El pedido firmado (CMS) viaja en base64: un bloque largo sin espacios.
    (re.compile(r"[A-Za-z0-9+/]{200,}={0,2}"), "[CMS]"),
)


def bl_mask(text):
    """Devuelve `text` con las credenciales tapadas. Nunca lanza: con un valor vacío devuelve ''."""
    if not text:
        return ""
    if not isinstance(text, str):
        try:
            text = str(text)
        except Exception:
            return ""
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text


def bl_short(text, size=255):
    """Enmascara y recorta a `size` caracteres, para los campos de resumen."""
    text = bl_mask(text).replace("\r", " ").replace("\n", " ").strip()
    return text[: size - 1] + "…" if len(text) > size else text


# ---------------------------------------------------------------------- archivo aparte
# Un archivo por base y por mes, junto al log de Odoo: bl_afip_cortes-<base>-AAAA-MM.log (contracts/archivo-aparte.md).
# Cada escritura abre el archivo para agregar, lo toma con un candado y lo cierra: varios procesos escriben sin pisarse
# y ningún descriptor queda viejo cuando el servidor rota sus logs.

# Registradores que el manejador copia al archivo (INFO y más). El texto del pedido y de la respuesta va en DEBUG.
CUT_LOG_LOGGERS = (
    "odoo.addons.l10n_ar_afipws",
    "odoo.addons.l10n_ar_afipws_fe",
    "pysimplesoap",
    "odoo.addons.bl_afip_status",
    "odoo.addons.bl_afip_status_pos",
)
# Las fallas del archivo van a un registrador que el manejador no escucha: nunca se llama a sí mismo.
FILE_LOGGER = logging.getLogger("bl_afip_cortes.archivo")
# Un aviso por hora y por proceso si el archivo no se puede escribir.
FILE_WARNING_SECONDS = 3600
_last_file_warning = [None]
_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) UTC (\S+) (\S+) (\S+) (.*)$")
_CONTINUATION = "    | "


def bl_cut_file_dir():
    """Carpeta del archivo aparte: la del log de Odoo, o <data_dir>/bl_afip_status si no hay log en archivo."""
    logfile = config.get("logfile")
    if logfile:
        return os.path.dirname(os.path.abspath(logfile))
    return os.path.join(config["data_dir"], "bl_afip_status")


def bl_cut_file_path(dbname, when):
    """Ruta del archivo de la base para el mes de `when` (hora UTC)."""
    return os.path.join(bl_cut_file_dir(), "bl_afip_cortes-%s-%s.log" % (dbname, when.strftime("%Y-%m")))


def _bl_file_warning(path, error):
    now = time.monotonic()
    if _last_file_warning[0] is not None and now - _last_file_warning[0] < FILE_WARNING_SECONDS:
        return
    _last_file_warning[0] = now
    FILE_LOGGER.warning(
        "No se pudo escribir el archivo aparte de cortes de ARCA (%s): %s. Los cortes siguen guardados en la base; "
        "este aviso se repite como mucho una vez por hora.", path or "-", error,
    )


def bl_cut_file_write(dbname, entries):
    """Agrega líneas al archivo aparte del mes. True si las escribió. Nunca lanza.

    `entries`: lista de (TIPO, detalle, empresa, servicio, ambiente). El detalle se enmascara; si tiene varias líneas
    (una traza), las siguientes van con sangría y «|», pegadas a la suya.
    """
    path = None
    try:
        if not dbname or not entries:
            return True
        # Una sola hora para el nombre y para la línea: el mes del archivo es siempre el de la hora UTC de la línea.
        now = datetime.utcnow()
        os.makedirs(bl_cut_file_dir(), exist_ok=True)
        path = bl_cut_file_path(dbname, now)
        stamp = "%s,%03d UTC" % (now.strftime("%Y-%m-%d %H:%M:%S"), now.microsecond // 1000)
        with open(path, "a", encoding="utf-8") as handle:
            if fcntl:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                chunks = []
                for kind, detail, company_id, afip_ws, env_type in entries:
                    lines = bl_mask(detail or "").replace("\r", "").split("\n")
                    chunks.append("%s %s %s/%s %s %s\n" % (
                        stamp, company_id or "-", afip_ws or "-", env_type or "-", kind, lines[0]))
                    chunks.extend(_CONTINUATION + line + "\n" for line in lines[1:] if line.strip())
                handle.write("".join(chunks))
                handle.flush()
            finally:
                if fcntl:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return True
    except Exception as error:  # noqa: BLE001 -- el archivo nunca corta a quien registra
        _bl_file_warning(path, error)
        return False


def bl_cut_file_log_lines(dbname, start, end, tz, max_lines=2000):
    """Líneas `LOG` del archivo aparte entre `start` y `end` (UTC), con la hora local de `tz`. Enmascaradas."""
    lines = []
    try:
        months, month = [], start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while month <= end:
            months.append(month)
            month = (month + timedelta(days=32)).replace(day=1)
        with_date = start.date() != end.date()
        # Las líneas empiezan con la hora UTC: se descartan comparando el texto, sin armar fechas (un mes entero de
        # archivo se recorre en milisegundos).
        start_text, end_text = start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")
        for month in months:
            path = bl_cut_file_path(dbname, month)
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8", errors="replace") as handle:
                keep = False
                for raw in handle:
                    raw = raw.rstrip("\n")
                    if raw.startswith(_CONTINUATION):
                        if keep:
                            lines.append("  " + raw[len(_CONTINUATION):])
                        continue
                    keep = False
                    if not start_text <= raw[:19] <= end_text or " LOG " not in raw:
                        continue
                    match = _LINE_RE.match(raw)
                    if not match or match.group(5) != "LOG":
                        continue
                    at = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
                    keep = True
                    local = pytz.utc.localize(at).astimezone(tz)
                    lines.append("%s,%s %s" % (local.strftime("%d/%m %H:%M:%S" if with_date else "%H:%M:%S"),
                                               match.group(2), match.group(6)))
    except Exception as error:  # noqa: BLE001 -- leer el archivo nunca corta la pantalla ni el armado
        _bl_file_warning(None, error)
    if len(lines) > max_lines:
        lines = ["… %d líneas anteriores en el archivo aparte" % (len(lines) - max_lines)] + lines[-max_lines:]
    return bl_mask("\n".join(lines))


class BlAfipCutLogHandler(logging.Handler):
    """Copia al archivo aparte las líneas del log de ARCA de la base del hilo. Nunca escribe en la base."""

    bl_afip_cut_log = True

    def __init__(self):
        super().__init__(logging.INFO)

    def emit(self, record):
        dbname = getattr(threading.current_thread(), "dbname", None)
        if not dbname or record.name.startswith("bl_afip_cortes"):
            return
        try:
            from odoo.modules.registry import Registry  # noqa: PLC0415 -- al importar el módulo no está listo

            try:
                registry = Registry.registries[dbname]
            except KeyError:
                return
            if "bl.afip.cut" not in registry:
                return  # una base de este servidor que no tiene el módulo
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + logging.Formatter().formatException(record.exc_info)
            name = record.name[len("odoo.addons."):] if record.name.startswith("odoo.addons.") else record.name
            bl_cut_file_write(dbname, [("LOG", "%s %s: %s" % (record.levelname, name, message), None, None, None)])
        except Exception:  # noqa: BLE001,S110 -- el log nunca corta a quien lo escribe
            pass


def bl_install_cut_log_handler():
    """Agrega el manejador a los registradores de ARCA, una sola vez por proceso (con o sin db_name en la
    configuración: si el módulo se importa antes de repartir procesos, cada proceso hereda el mismo)."""
    handler = None
    for name in CUT_LOG_LOGGERS:
        logger = logging.getLogger(name)
        if any(getattr(item, "bl_afip_cut_log", False) for item in logger.handlers):
            continue
        handler = handler or BlAfipCutLogHandler()
        logger.addHandler(handler)
