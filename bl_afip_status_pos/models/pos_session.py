import logging

from odoo import models

_logger = logging.getLogger(__name__)


class PosSession(models.Model):
    _inherit = "pos.session"

    def _load_pos_data(self, data):
        result = super()._load_pos_data(data)
        if result.get("data"):
            result["data"][0]["_bl_afip"] = self._bl_afip_pos_info()
        return result

    def _bl_afip_journal(self):
        """Diario electrónico con el que factura la caja (la regla está en `pos.config`)."""
        return self.config_id._bl_afip_journal()

    def _bl_afip_pos_info(self):
        """Estado inicial de ARCA para la caja: el guardado, sin consultar a ARCA al abrir.

        La advertencia de caja mal configurada ya no viaja acá: se muestra en Ajustes, no en la caja.
        """
        config = self.config_id
        journal = self._bl_afip_journal()
        state = {}
        if self.env.user._is_internal():
            try:
                state = self.env["bl.afip.status"]._systray_payload()
            except Exception:  # noqa: BLE001 - la caja abre igual; la pastilla queda en «SIN DATOS»
                _logger.exception("bl_afip_status_pos: no se pudo leer el estado de ARCA al abrir la caja %s", config.id)
        return {
            "company_id": config.company_id.id,
            "afip_ws": journal.afip_ws or False,
            "pos_number": journal.l10n_ar_afip_pos_number or 0,
            "config_name": config.name or "",
            "state": state,
        }
