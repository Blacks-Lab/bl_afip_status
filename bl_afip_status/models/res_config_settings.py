from odoo import api, fields, models

# Los tres interruptores y los dos tiempos guardan siempre su valor, y la pantalla muestra lo mismo
# que usa el módulo al facturar (`_get_param`, `_probe_ttl`, `_http_timeout`). Por eso no usan
# `config_parameter`.
# MEDIDO con `config_parameter` en un interruptor: al apagarlo, el núcleo borra el parámetro; el
# módulo lo lee apagado, pero la pantalla lo vuelve a mostrar prendido (toma el valor inicial del
# campo) y el siguiente guardado de Ajustes, por cualquier otro cambio, lo prende de nuevo sin avisar.
# MEDIDO con `config_parameter` en los dos tiempos: guardados en 0, o sin guardar, la pantalla
# mostraba 300 y 8 y el módulo usaba 0 y 1; el siguiente guardado de Ajustes escribía 300 y 8.
_BL_INTERRUPTORES = {
    "bl_afip_probe_on_sale_order": "probe_on_sale_order",
    "bl_afip_precheck_on_invoice": "precheck_on_invoice",
    "bl_afip_block_invoice_when_down": "block_invoice_when_down",
}


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    bl_afip_probe_on_sale_order = fields.Boolean(
        string="Sondear ARCA al crear orden de venta",
    )
    bl_afip_precheck_on_invoice = fields.Boolean(
        string="Verificar ARCA antes de pedir CAE",
    )
    bl_afip_block_invoice_when_down = fields.Boolean(
        string="Bloquear emision cuando ARCA este caido",
    )
    bl_afip_probe_ttl_seconds = fields.Integer(
        string="TTL de sondeo (segundos)",
    )
    bl_afip_http_timeout = fields.Integer(
        string="Timeout HTTP (segundos)",
    )
    bl_afip_test_mode_enabled = fields.Boolean(
        string="Habilitar modo de prueba de caida ARCA",
        config_parameter="bl_afip_status.test_mode_enabled",
        default=False,
    )
    bl_afip_test_block_mode = fields.Selection(
        [("soft", "soft"), ("firewall", "firewall")],
        string="Modo de bloqueo de prueba",
        config_parameter="bl_afip_status.test_block_mode",
        default="soft",
    )
    bl_afip_test_block_minutes = fields.Integer(
        string="Expiracion automatica (minutos)",
        config_parameter="bl_afip_status.test_block_minutes",
        default=15,
    )

    @api.model
    def get_values(self):
        res = super().get_values()
        estado = self.env["bl.afip.status"]
        for campo, clave in _BL_INTERRUPTORES.items():
            res[campo] = estado._get_param(clave, True)
        res["bl_afip_probe_ttl_seconds"] = estado._probe_ttl()
        res["bl_afip_http_timeout"] = estado._http_timeout()
        return res

    def set_values(self):
        super().set_values()
        parametros = self.env["ir.config_parameter"].sudo()
        for campo, clave in _BL_INTERRUPTORES.items():
            parametros.set_param("bl_afip_status.%s" % clave, "True" if self[campo] else "False")
        # los mismos mínimos que aplica el módulo al leerlos: 0 para el TTL y 1 para el timeout
        parametros.set_param("bl_afip_status.probe_ttl_seconds", str(max(self.bl_afip_probe_ttl_seconds, 0)))
        parametros.set_param("bl_afip_status.http_timeout", str(max(self.bl_afip_http_timeout, 1)))
