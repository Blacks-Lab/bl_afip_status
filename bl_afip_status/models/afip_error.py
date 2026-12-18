import re

SERVICE_UNAVAILABLE = "service_unavailable"
SOAP_PARSE = "soap_parse"
TIMEOUT = "timeout"
NETWORK = "network"
TLS = "tls"
AUTH = "auth"
SOAP_FAULT = "soap_fault"
CONFIG = "config"
UNKNOWN = "unknown"

SERVICE_DOWN_TYPES = (SERVICE_UNAVAILABLE, SOAP_PARSE, TIMEOUT, NETWORK)

# Tipos que abren un corte en el registro de cortes: ARCA no responde o responde mal.
CUT_TYPES = (SERVICE_UNAVAILABLE, SOAP_PARSE, TIMEOUT, NETWORK, SOAP_FAULT, TLS, UNKNOWN)
# Tipos que abren un corte marcado «falla de configuración»: el certificado, la autorización o los datos de la empresa.
CONFIG_CUT_TYPES = (AUTH, CONFIG)

MESSAGES = {
    SERVICE_UNAVAILABLE: "ARCA no está disponible en este momento: el servicio respondió una página de error en lugar de una respuesta válida. Reintentá en unos minutos.",
    SOAP_PARSE: "ARCA devolvió una respuesta que no se pudo interpretar. Suele indicar una caída o un mantenimiento del servicio. Reintentá en unos minutos.",
    TIMEOUT: "ARCA no respondió a tiempo. El servicio está lento o saturado. Reintentá en unos minutos.",
    NETWORK: "No se pudo establecer la conexión de red con ARCA. Verificá la conectividad del servidor o reintentá en unos minutos.",
    TLS: "Falló la negociación segura (TLS) con ARCA. Si el problema persiste, avisá a soporte técnico.",
    AUTH: "Falló la autenticación con ARCA (WSAA). Revisá el certificado, la clave privada y la delegación del servicio en el portal de ARCA.",
    SOAP_FAULT: "ARCA rechazó la operación e informó un error del servicio.",
    CONFIG: "Hay un problema de configuración en la integración con ARCA. Revisá el diario, el punto de venta y el webservice asignado.",
    UNKNOWN: "Ocurrió un error inesperado al comunicarse con ARCA. Se registró el incidente técnico para soporte.",
}


def _to_text(value):
    if value is None:
        return ""
    if isinstance(value, Exception):
        return str(value)
    return str(value)


def _clip(value, max_size):
    value = _to_text(value)
    return value[:max_size] if len(value) > max_size else value


# Mensajes por codigo HTTP, mas precisos que el generico del tipo de error.
HTTP_MESSAGES = {
    500: "ARCA respondió con un error interno de su servidor (HTTP 500). Reintentá en unos minutos.",
    502: "El servidor de ARCA no está disponible (HTTP 502, Bad Gateway). Reintentá en unos minutos.",
    503: "ARCA está fuera de servicio o en mantenimiento (HTTP 503). Reintentá en unos minutos.",
    504: "ARCA no respondió a tiempo a través de su gateway (HTTP 504). El servicio está saturado.",
}


ARCA_INTERNAL_MESSAGE = "ARCA informó un error interno de su servicio (código %s). Reintentá en unos minutos."
# «500: Error interno de aplicacion», «501: …», «502: …» en ErrMsg (manual WSFEv1).
ARCA_INTERNAL_RE = re.compile(r"(?:^|[^\d])(50[0-2])\s*:")


def _chain(error):
    """La excepción y sus causas, de afuera hacia adentro.

    pyafipws convierte un corte de red en `TypeError: '<Clase>' object is not subscriptable` (utils.py:193, `e[0]`
    sobre la excepción): el motivo real queda en `__context__`. MEDIDO en 9 fallas reales de producción."""
    chain, seen = [], set()
    current = error if isinstance(error, BaseException) else None
    while current is not None and id(current) not in seen and len(chain) < 10:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def classify_afip_error(error, response_excerpt=None, http_status=None):
    chain = _chain(error)
    if len(chain) > 1:
        # La causa primero: es la que dice qué pasó.
        message = " / ".join("%s: %s" % (type(item).__name__, _to_text(item)) for item in reversed(chain))
    else:
        message = _to_text(error)
    # Para clasificar también cuenta el tipo de cada excepción (TimeoutError, ServerNotFoundError, …).
    lower_message = " ".join([message] + [type(item).__name__ for item in chain]).lower()
    excerpt = _clip(response_excerpt or message, 2000)
    lower_excerpt = excerpt.lower()
    arca_internal = ARCA_INTERNAL_RE.search(lower_message)

    normalized_status = None
    if http_status not in (None, ""):
        try:
            normalized_status = int(http_status)
        except Exception:
            normalized_status = None

    error_type = UNKNOWN

    if normalized_status is not None and normalized_status >= 500:
        error_type = SERVICE_UNAVAILABLE
    elif arca_internal:
        error_type = SERVICE_UNAVAILABLE
    elif any(token in lower_excerpt for token in ["service unavailable", "<html", "<h1", "<!doctype", "bad gateway"]):
        error_type = SERVICE_UNAVAILABLE
    elif any(token in lower_message for token in ["timed out", "timeout", "read operation timed out"]):
        error_type = TIMEOUT
    elif any(
        token in lower_message
        for token in [
            "connection reset",
            "connectionreset",
            "name or service not known",
            "temporary failure in name resolution",
            "unable to find the server",
            "servernotfound",
            "gaierror",
            "failed to establish a new connection",
            "max retries exceeded",
            "connection refused",
            "connectionrefused",
            "remote end closed",
            "remotedisconnected",
            "broken pipe",
            "brokenpipe",
            "connectionaborted",
            "no route to host",
            "network is unreachable",
            "newconnectionerror",
            "connectionerror",
        ]
    ):
        error_type = NETWORK
    elif any(
        token in lower_message
        for token in [
            "dh_key_too_small",
            "sslerror",
            "handshake",
            "certificate verify failed",
            "tls",
            "sslv3",
        ]
    ):
        error_type = TLS
    elif any(
        token in lower_message
        for token in [
            "no afip ws selected",
            "not implemented",
            "could not connect",
            "point of sale",
            "webservice",
            "config",
            "attributeerror: 'bool' object",
        ]
    ):
        error_type = CONFIG
    elif any(
        token in lower_message
        for token in ["wsaa", "logincms", "ns:cms.bad", "certificado", "certificate", "private key", "token", "sign"]
    ):
        error_type = AUTH
    elif any(token in lower_message for token in ["tag not found", "no elements found", "expaterror", "mismatched tag"]):
        error_type = SOAP_PARSE
    elif any(token in lower_message for token in ["soapfault", "soap fault", "faultcode", "faultstring"]):
        error_type = SOAP_FAULT

    summary_source = message or excerpt or "Error sin detalle"
    summary = re.sub(r"\s+", " ", summary_source).strip()[:255]
    user_message = HTTP_MESSAGES.get(normalized_status) or MESSAGES[error_type]
    if arca_internal and normalized_status is None:
        user_message = ARCA_INTERNAL_MESSAGE % arca_internal.group(1)

    return {
        "error_type": error_type,
        "message": user_message,
        "summary": summary,
        "excerpt": excerpt,
        "http_status": str(normalized_status) if normalized_status is not None else (str(http_status) if http_status else False),
    }
