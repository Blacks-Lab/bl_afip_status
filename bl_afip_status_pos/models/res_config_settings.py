# Copyright 2026 Ernesto Bernis - BlackLabs
import logging

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)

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
    bl_afip_pos_warn_config = fields.Boolean(string="Avisar en Ajustes si una caja está mal configurada")
    # Advertencia de la caja elegida arriba de los Ajustes del Punto de venta (no se guarda: se calcula al abrir y al
    # cambiar de caja). Vacía si la caja está bien, si el aviso está apagado o si ya se descartó.
    bl_afip_cfg_warning = fields.Char(string="Caja mal configurada", compute="_compute_bl_afip_cfg_warning")

    @api.depends("pos_config_id", "bl_afip_pos_warn_config")
    def _compute_bl_afip_cfg_warning(self):
        for rec in self:
            rec.bl_afip_cfg_warning = ""
            config = rec.pos_config_id.sudo()
            if not rec.bl_afip_pos_warn_config or not config:
                continue
            try:
                text, _journals = config._bl_config_warning()
            except Exception:  # noqa: BLE001 - es solo un aviso: Ajustes se abre igual, sin él
                _logger.warning("bl_afip_status_pos: no se pudo calcular el aviso de la caja %s", config.id, exc_info=True)
                continue
            if text and not config._bl_warning_dismissed(text):
                rec.bl_afip_cfg_warning = text

    def bl_afip_cfg_open_journal(self):
        """Lleva directo al diario (o a los dos diarios) que la advertencia dice que hay que revisar."""
        self.ensure_one()
        config = self.pos_config_id.sudo()
        _text, journals = config._bl_config_warning() if config else ("", self.env["account.journal"])
        action = {"type": "ir.actions.act_window", "res_model": "account.journal", "name": _("Diarios")}
        if len(journals) == 1:
            action.update({"view_mode": "form", "views": [(False, "form")], "res_id": journals.id})
        else:
            action.update(
                {
                    "view_mode": "list,form",
                    "views": [(False, "list"), (False, "form")],
                    "domain": [("id", "in", journals.ids)] if journals else [("type", "=", "sale")],
                }
            )
        return action

    def bl_afip_cfg_dismiss(self):
        """Descarta la advertencia de la caja elegida y vuelve a abrir Ajustes en la misma caja."""
        self.ensure_one()
        config = self.pos_config_id.sudo()
        if config:
            text, _journals = config._bl_config_warning()
            config._bl_warning_dismiss(text)
        action = self.env["ir.actions.actions"]._for_xml_id("point_of_sale.action_pos_configuration")
        action["context"] = {
            "module": "point_of_sale",
            "bin_size": False,
            "active_model": "pos.config",
            "active_id": config.id,
        }
        return action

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
