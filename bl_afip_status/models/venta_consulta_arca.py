import logging

from odoo import api, models

_logger = logging.getLogger(__name__)


class Base(models.AbstractModel):
    """Consulta ARCA al crear una venta.

    El módulo no depende de Ventas: hay clientes que no la usan, y no se puede heredar un modelo que
    no esté instalado. Por eso se escucha la creación en «base» y solo se actúa sobre `sale.order`.
    """

    _inherit = "base"

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if self._name == "sale.order":
            records._bl_afip_probe_on_create()
        return records

    def _bl_afip_probe_on_create(self):
        status_model = self.env["bl.afip.status"]
        if not status_model._get_param("probe_on_sale_order", True):
            return

        try:
            companies = self.mapped("company_id").filtered(lambda company: company.country_id.code == "AR")
            if companies:
                status_model._probe_if_stale(companies=companies)
        except Exception:
            _logger.exception("No se pudo ejecutar sondeo ARCA al crear orden de venta")
