"""Lo que hizo la cola de facturación de la caja mientras ARCA no respondía: qué entró, qué reintentó y qué facturó."""
import logging

from odoo import api, fields, models

from .bl_afip_arca_event import EVENT_LOCK_TIMEOUT
from .bl_afip_cursor import bl_separate_env
from .bl_afip_cut_log import bl_cut_file_write, bl_short
from .bl_afip_format import bl_local, bl_money

_logger = logging.getLogger(__name__)


class BlAfipQueueAction(models.Model):
    _name = "bl.afip.queue.action"
    _description = "Acción de la cola de facturación"
    _order = "at desc, id desc"
    _rec_name = "action"

    company_id = fields.Many2one("res.company", string="Empresa", required=True, index=True)
    at = fields.Datetime(string="Hora", required=True, default=fields.Datetime.now, index=True)
    action = fields.Selection(
        [
            ("entro", "Entró a la cola"),
            ("reintento", "Reintentó"),
            ("facturo", "Facturó"),
            ("freno", "Frenó"),
            ("error", "Quedó con error"),
            ("salio", "Salió de la cola"),
        ],
        string="Acción",
        required=True,
    )
    pos_order_id_int = fields.Integer(string="Venta (id)")
    order_ref = fields.Char(string="Venta")
    amount = fields.Float(string="Importe")
    count = fields.Integer(string="Ventas")
    detail = fields.Char(string="Detalle", size=255)

    @api.model
    def _bl_record(self, vals):
        """Agrega una acción en una transacción propia. Devuelve el id; 0 si no pudo. Nunca lanza."""
        vals = dict(vals or {})
        if not vals:
            return 0
        if vals.get("detail"):
            vals["detail"] = bl_short(vals["detail"])
        # Línea `COLA` del archivo aparte: acción, venta e importe. La cola no tiene servicio ni ambiente propios.
        parts = [vals.get("action") or "-", vals.get("order_ref") or str(vals.get("pos_order_id_int") or "-")]
        if vals.get("amount"):
            parts.append(bl_money(vals["amount"]))
        if vals.get("detail"):
            parts.append(vals["detail"])
        bl_cut_file_write(self.env.cr.dbname, [("COLA", " · ".join(parts), vals.get("company_id"), None, None)])
        try:
            with bl_separate_env(self.env) as env:
                env.cr.execute("SET LOCAL lock_timeout = %s", (EVENT_LOCK_TIMEOUT,))
                return env[self._name].create(vals).id
        except Exception:
            _logger.warning("bl_afip_status: no se pudo guardar la acción de la cola de facturación", exc_info=True)
            return 0

    # ------------------------------------------------------------------ pantalla de cortes (calculado, solo lectura)
    at_label = fields.Char(string="A las", compute="_compute_screen_labels")
    amount_label = fields.Char(string="Importe a la vista", compute="_compute_screen_labels")

    @api.depends("at", "amount")
    def _compute_screen_labels(self):
        for action in self:
            action.at_label = bl_local(action.company_id, action.at, "%H:%M:%S")
            action.amount_label = bl_money(action.amount) if action.amount else "—"
