# Copyright 2026 Ernesto Bernis - BlackLabs
from odoo import fields, models


class BlAfipStatus(models.Model):
    _inherit = "bl.afip.status"

    # Puntos de venta que ARCA informa para la empresa (FEParamGetPtosVenta), guardados para preguntar como mucho una
    # vez por día: el aviso de caja mal configurada no consulta a ARCA cada vez que se abre una caja.
    bl_pos_numbers = fields.Text(string="Puntos de venta en ARCA", readonly=True)
    bl_pos_numbers_at = fields.Datetime(string="Puntos de venta leídos", readonly=True)
