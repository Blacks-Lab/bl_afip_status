import logging

from odoo import api, models

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    @api.model_create_multi
    def create(self, vals_list):
        orders = super().create(vals_list)
        orders._bl_afip_probe_on_create()
        return orders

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
