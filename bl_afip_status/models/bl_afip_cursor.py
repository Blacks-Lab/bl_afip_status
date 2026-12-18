"""Conexión aparte a la base y corte del pedido a ARCA.

Odoo abre cada operación en lectura repetible: lo que se escribe en la operación de una factura se pierde
entero si esa operación vuelve atrás. Lo que no se puede perder (el CAE que ya dio ARCA) se escribe por una
conexión aparte que confirma enseguida.
"""
import zlib
from contextlib import contextmanager

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError

# Tope de espera de un bloqueo en la conexión aparte. Las filas que toca solo las escribe esta conexión,
# así que la espera es siempre corta; el tope evita que un bloqueo inesperado cuelgue la caja.
SEPARATE_LOCK_TIMEOUT = "10s"


class BlAfipAbort(BaseException):
    """Corta la facturación sin que adhoc confirme un comprobante fallido.

    adhoc atrapa todo `Exception` que salga del pedido a ARCA y confirma la operación con el comprobante
    rechazado (l10n_ar_afipws_fe, account_move.py:279-309). Por eso hereda de `BaseException`. La atrapa la
    herencia de `do_pyafipws_request_cae` de este módulo, siempre más arriba en la misma llamada, y la
    convierte en el aviso para el usuario.
    """

    def __init__(self, message, failure=None, retry=False, response_time=None):
        super().__init__(message)
        self.message = message
        # Segundos que tardó ARCA en el pedido que terminó así; va a la bitácora de consultas.
        self.response_time = response_time
        # Falla técnica para registrar como incidente (corte, rechazo, datos distintos); None si no hay que
        # registrar nada (por ejemplo, otro proceso está facturando la misma venta).
        self.failure = failure
        # Pasajera: no se pidió nada a ARCA o el CAE quedó en custodia, y un reintento la resuelve (otro proceso,
        # número en uso). Sale como `BlAfipRetry` para que la cola la vuelva a «En espera».
        self.retry = retry


@contextmanager
def bl_separate_env(env, lock_timeout=SEPARATE_LOCK_TIMEOUT, read_committed=False):
    """Entorno de superusuario sobre una conexión propia: confirma al salir bien y vuelve atrás si falla.

    Con `read_committed`, la operación ve lo que otras confirmaron después de empezar. Lo usa el armado de cortes:
    en lectura repetible la foto se toma en la primera consulta, antes de tener su bloqueo, y podría ordenar con
    datos viejos. Tiene que ser lo primero que se ejecuta en la operación.
    """
    with env.registry.cursor() as cr:
        if read_committed:
            cr.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cr.execute("SET LOCAL lock_timeout = %s", (lock_timeout,))
        yield api.Environment(cr, SUPERUSER_ID, {})


def bl_advisory_key(text):
    """Clave numérica estable para un bloqueo consultivo de PostgreSQL (entero de 32 bits con signo)."""
    value = zlib.crc32(text.encode("utf-8"))
    return value - (1 << 32) if value >= (1 << 31) else value


def bl_try_advisory_lock(cr, text):
    """Toma el bloqueo consultivo de la operación de `cr` sin esperar. True si lo tomó.

    Se libera solo al confirmar o volver atrás esa operación.
    """
    cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (bl_advisory_key(text),))
    return bool(cr.fetchone()[0])


class BlAfipRetry(UserError):
    """Aviso de una falla pasajera: reintentar la resuelve sin pedir otro CAE. La cola de la caja la vuelve a «En
    espera» en lugar de dejarla «Con error»."""


class BlAfipRegistered(UserError):
    """Aviso para el usuario cuya falla ya quedó registrada como incidente: quien la atrape no la registra otra vez."""

    bl_registered = True
