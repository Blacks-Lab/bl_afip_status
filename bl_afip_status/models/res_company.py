import functools
import threading

from odoo import api, models

from .afipws_connection import CONECTAR_TIMEOUT_POSITION, _bl_no_retry_on_timeout

# Espera máxima del ingreso a WSAA en curso, por hilo. Sin valor, WSAA conecta como siempre.
_WSAA_TIMEOUT = threading.local()


def _bl_patch_wsaa():
    """adhoc crea `WSAA()` dentro de `authenticate` y conecta sin pasar tiempo (l10n_ar_afipws, res_company.py): ese objeto
    no pasa por `_get_ws`, y pyafipws espera 30 s de fábrica, más la repetición del transporte. Se envuelve `Conectar` de
    la clase una sola vez; pone la espera solo mientras corre `authenticate` de este módulo."""
    try:
        from pyafipws.wsaa import WSAA
    except ImportError:
        return
    if getattr(WSAA.Conectar, "_bl_afip_timeout", False):
        return
    conectar = WSAA.Conectar

    @functools.wraps(conectar)
    def _conectar(self, *args, **kwargs):
        timeout = getattr(_WSAA_TIMEOUT, "value", None)
        if not timeout:
            return conectar(self, *args, **kwargs)
        if len(args) <= CONECTAR_TIMEOUT_POSITION:
            kwargs.setdefault("timeout", timeout)
        result = conectar(self, *args, **kwargs)
        _bl_no_retry_on_timeout(getattr(getattr(self, "client", None), "http", None))
        return result

    _conectar._bl_afip_timeout = True
    WSAA.Conectar = _conectar


_bl_patch_wsaa()


class ResCompany(models.Model):
    _inherit = "res.company"

    @api.model
    def authenticate(self, *args, **kwargs):
        """Ingreso a WSAA con la «Espera máxima» de Ajustes. MEDIDO el 16/12 en el banco: con el ticket vencido y WSAA sin
        contestar, la venta esperaba más de un minuto."""
        timeout = self.env["bl.afip.status"].sudo()._get_param("http_timeout", 8)
        previous = getattr(_WSAA_TIMEOUT, "value", None)
        _WSAA_TIMEOUT.value = timeout if timeout and timeout > 0 else None
        try:
            return super().authenticate(*args, **kwargs)
        finally:
            _WSAA_TIMEOUT.value = previous
