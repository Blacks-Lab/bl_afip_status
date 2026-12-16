# Copyright 2026 Ernesto Bernis - BlackLabs
from odoo import api, fields, models

# La parte de la caja de los ajustes de Estado ARCA: solo existe con Punto de venta instalado. Guarda en
# los mismos parámetros del sistema que lee el módulo (`bl_afip_status.*`), por la misma razón que los demás ajustes
# del módulo (ver `bl_afip_status/models/res_config_settings.py`).
# Campo de la pantalla -> (clave, valor de fábrica, mínimo para los números).
_BL_OPCIONES_CAJA = {
    "bl_afip_pos_down_mode": ("pos_down_mode", "block", None),
    "bl_afip_queue_auto": ("queue_auto", True, None),
    "bl_afip_queue_batch": ("queue_batch", 20, 1),
    "bl_afip_pos_warn_on_pay": ("pos_warn_on_pay", True, None),
    "bl_afip_pos_warn_config": ("pos_warn_config", True, None),
}


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    bl_afip_pos_down_mode = fields.Selection(
        [("block", "En la caja: frenar"), ("queue", "En la caja: cobrar y dejar la factura en espera")],
        string="Qué hace la caja con ARCA caído",
    )
    bl_afip_queue_auto = fields.Boolean(string="Las facturas en espera salen solas cuando ARCA vuelve")
    bl_afip_queue_batch = fields.Integer(string="Facturas en espera por vuelta")
    bl_afip_pos_warn_on_pay = fields.Boolean(string="Avisar al tocar Pago con ARCA caído")
    bl_afip_pos_warn_config = fields.Boolean(string="Avisar al abrir una caja mal configurada")

    @api.model
    def get_values(self):
        res = super().get_values()
        estado = self.env["bl.afip.status"]
        for campo, (clave, fabrica, _minimo) in _BL_OPCIONES_CAJA.items():
            res[campo] = estado._get_param(clave, fabrica)
        if res["bl_afip_pos_down_mode"] not in ("block", "queue"):
            res["bl_afip_pos_down_mode"] = "block"
        return res

    def set_values(self):
        super().set_values()
        if not self.env.user.has_group("base.group_system"):
            return
        parametros = self.env["ir.config_parameter"].sudo()
        for campo, (clave, fabrica, minimo) in _BL_OPCIONES_CAJA.items():
            valor = self[campo]
            if isinstance(fabrica, bool):
                texto = "True" if valor else "False"
            elif minimo is not None:
                texto = str(max(valor or 0, minimo))
            else:
                texto = valor or fabrica
            parametros.set_param("bl_afip_status.%s" % clave, texto)
