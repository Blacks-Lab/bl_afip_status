from odoo import api, fields, models

# Las opciones guardan siempre su valor en parámetros del sistema (`bl_afip_status.*`), y la pantalla muestra lo
# mismo que usa el módulo (`_get_param`). Por eso no usan `config_parameter`.
# MEDIDO con `config_parameter` en un interruptor: al apagarlo, el núcleo borra el parámetro; el módulo lo lee
# apagado, pero la pantalla lo vuelve a mostrar prendido (toma el valor inicial del campo) y el siguiente guardado de
# Ajustes, por cualquier otro cambio, lo prende de nuevo sin avisar.
# MEDIDO con `config_parameter` en los tiempos: guardados en 0, o sin guardar, la pantalla mostraba 300 y 8 y el
# módulo usaba 0 y 1; el siguiente guardado de Ajustes escribía 300 y 8.
# Campo de la pantalla -> (clave, valor de fábrica, mínimo para los números).
_BL_OPCIONES = {
    "bl_afip_block_invoice_when_down": ("block_invoice_when_down", True, None),
    "bl_afip_http_timeout": ("http_timeout", 8, 1),
    "bl_afip_probe_interval_down_seconds": ("probe_interval_down_seconds", 60, 10),
    "bl_afip_probe_on_sale_order": ("probe_on_sale_order", True, None),
    "bl_afip_slow_threshold_seconds": ("slow_threshold_seconds", 5, 1),
}


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    # Al facturar
    bl_afip_block_invoice_when_down = fields.Boolean(string="Frenar Validar cuando ARCA esté caído")
    bl_afip_http_timeout = fields.Integer(string="Espera máxima de una respuesta de ARCA (segundos)")
    # Consultas a ARCA: con ARCA operativo se muestra en minutos y se guarda en segundos, como siempre
    bl_afip_probe_ttl_minutes = fields.Integer(string="Con ARCA operativo, consultar cada (minutos)")
    bl_afip_probe_interval_down_seconds = fields.Integer(string="Con ARCA caído, volver a probar cada (segundos)")
    # Ventas
    bl_afip_probe_on_sale_order = fields.Boolean(string="Consultar a ARCA al crear una orden de venta")
    # Modo de prueba: sin cambios, con los mismos parámetros de siempre
    bl_afip_test_mode_enabled = fields.Boolean(
        string="Habilitar modo de prueba (simulación de caída)",
        config_parameter="bl_afip_status.test_mode_enabled",
        default=False,
    )
    bl_afip_test_block_mode = fields.Selection(
        [("soft", "Suave (no toca la red)"), ("firewall", "Firewall (corta la salida a ARCA)")],
        string="Modo de simulación",
        config_parameter="bl_afip_status.test_block_mode",
        default="soft",
    )
    bl_afip_test_block_minutes = fields.Integer(
        string="Minutos hasta el desbloqueo automático",
        config_parameter="bl_afip_status.test_block_minutes",
        default=15,
    )
    # Lentitud y registro de cortes: el valor de Ajustes vale hasta juntar un día de tiempos; después, el recalculado.
    bl_afip_slow_threshold_seconds = fields.Integer(string="Lento desde: empieza en (segundos)")
    bl_afip_slow_threshold_today = fields.Char(string="Umbral de hoy", compute="_compute_bl_afip_slow_threshold_today")

    @api.depends("company_id")
    def _compute_bl_afip_slow_threshold_today(self):
        # El del pedido de factura en wsfe, en el ambiente en uso (el mismo que recibe la pastilla).
        env_type = self.env["res.company"]._get_environment_type()
        text = self.env["bl.afip.slow.threshold"]._bl_today_text("wsfe", env_type, "cae")
        for settings in self:
            settings.bl_afip_slow_threshold_today = text

    @api.model
    def get_values(self):
        res = super().get_values()
        estado = self.env["bl.afip.status"]
        for campo, (clave, fabrica, _minimo) in _BL_OPCIONES.items():
            res[campo] = estado._get_param(clave, fabrica)
        res["bl_afip_probe_ttl_minutes"] = self._bl_ttl_minutes(estado._probe_ttl())
        return res

    @staticmethod
    def _bl_ttl_minutes(seconds):
        return max(round((seconds or 0) / 60), 1)

    def set_values(self):
        super().set_values()
        # Solo el administrador del sistema los cambia.
        if not self.env.user.has_group("base.group_system"):
            return
        parametros = self.env["ir.config_parameter"].sudo()
        for campo, (clave, _fabrica, minimo) in _BL_OPCIONES.items():
            valor = self[campo]
            if minimo is None:
                texto = "True" if valor else "False"
            else:
                texto = str(max(valor or 0, minimo))
            parametros.set_param("bl_afip_status.%s" % clave, texto)
        # Los segundos guardados se reescriben solo si se cambiaron los minutos: un valor que no es múltiplo de 60
        # (90 s) no se pisa por guardar otra opción de Ajustes.
        estado = self.env["bl.afip.status"]
        if self.bl_afip_probe_ttl_minutes != self._bl_ttl_minutes(estado._probe_ttl()):
            parametros.set_param("bl_afip_status.probe_ttl_seconds", str(max(self.bl_afip_probe_ttl_minutes, 1) * 60))

    def action_bl_afip_open_missing(self):
        return self.env["ir.actions.act_window"]._for_xml_id("bl_afip_status.action_bl_afip_missing_wizard")

    def action_bl_afip_open_cuts(self):
        """«Ver cortes…» de la opción 15: la lista de cortes y ratos lentos."""
        return self.env["bl.afip.cut"].bl_action_open_cuts()
