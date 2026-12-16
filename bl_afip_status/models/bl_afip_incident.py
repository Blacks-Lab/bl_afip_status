from odoo import api, fields, models

from .afip_error import (
    AUTH,
    CONFIG,
    NETWORK,
    SERVICE_UNAVAILABLE,
    SOAP_FAULT,
    SOAP_PARSE,
    TIMEOUT,
    TLS,
    UNKNOWN,
)


class BlAfipIncident(models.Model):
    _name = "bl.afip.incident"
    _description = "Incidente ARCA"
    _order = "create_date desc, id desc"

    status_id = fields.Many2one("bl.afip.status", string="Estado ARCA", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one("res.company", string="Empresa", required=True, index=True)
    afip_ws = fields.Char(string="Servicio", required=True, index=True)
    env_type = fields.Selection(
        [("production", "Producción"), ("homologation", "Homologación")],
        string="Ambiente",
        required=True,
        default="production",
    )
    operation = fields.Char(string="Operación")
    endpoint = fields.Char(string="Endpoint")
    http_status = fields.Char(string="HTTP status")
    error_type = fields.Selection(
        [
            (SERVICE_UNAVAILABLE, "Servicio no disponible"),
            (SOAP_PARSE, "Respuesta inválida"),
            (TIMEOUT, "Timeout"),
            (NETWORK, "Red"),
            (TLS, "TLS"),
            (AUTH, "Autenticación"),
            (SOAP_FAULT, "SOAP fault"),
            (CONFIG, "Configuración"),
            (UNKNOWN, "Desconocido"),
        ],
        string="Tipo de error",
        required=True,
        default=UNKNOWN,
        index=True,
    )
    user_message = fields.Text(string="Mensaje para usuario")
    error_summary = fields.Char(string="Resumen técnico", size=255)
    response_excerpt = fields.Text(string="Extracto de respuesta")
    journal_id = fields.Many2one("account.journal", string="Diario", index=True)
    # El vínculo solo si la factura ya existe en la base: desde la conexión aparte una factura sin confirmar no
    # existe y la clave foránea hacía fallar el registro del incidente. La referencia queda siempre.
    move_id = fields.Many2one("account.move", string="Comprobante", index=True)
    move_ref = fields.Char(string="Referencia del comprobante", index=True)
    document_type_id = fields.Many2one("l10n_latam.document.type", string="Tipo de comprobante")
    degraded = fields.Boolean(string="Modo degradado")
    test_mode = fields.Boolean(string="Simulación de prueba", readonly=True, index=True)
    resolved = fields.Boolean(string="Resuelto", default=False, index=True)
    resolved_at = fields.Datetime(string="Resuelto el")
    downtime_seconds = fields.Integer(string="Duración en segundos")
    downtime_display = fields.Char(string="Duración", compute="_compute_downtime_display")

    @api.depends("downtime_seconds")
    def _compute_downtime_display(self):
        for rec in self:
            seconds = max(rec.downtime_seconds or 0, 0)
            hours = seconds // 3600
            minutes = (seconds % 3600) // 60
            rest = seconds % 60
            rec.downtime_display = f"{hours:02d}:{minutes:02d}:{rest:02d}"
