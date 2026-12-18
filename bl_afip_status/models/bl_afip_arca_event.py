"""Bitácora de consultas a ARCA: una fila por cada respuesta (o falta de respuesta) del servicio.

Solo se agrega. Se escribe siempre por una conexión aparte y después de que el dueño de la consulta confirmó lo suyo
(custodia del CAE, fila de estado): si la bitácora no puede escribir, la factura y la caja siguen igual.
"""
import logging

from odoo import api, fields, models
from odoo.tools.sql import create_index

from .afip_error import AUTH, CONFIG, NETWORK, SERVICE_UNAVAILABLE, SOAP_FAULT, SOAP_PARSE, TIMEOUT, TLS, UNKNOWN
from .bl_afip_cursor import bl_separate_env
from .bl_afip_cut_log import bl_cut_file_write, bl_short
from .bl_afip_format import bl_ar_number, bl_local

_logger = logging.getLogger(__name__)

# Tope de espera de un bloqueo al escribir la bitácora: nunca demora a quien consultó a ARCA más que esto.
EVENT_LOCK_TIMEOUT = "2s"
# Respuestas correctas que cierran un corte (igual que en el armado de cortes).
CLOSED_BY_OPERATION = {"cae": "factura", "control": "control", "dummy": "control"}

ERROR_TYPE_SELECTION = [
    (SERVICE_UNAVAILABLE, "ARCA da error"),
    (SOAP_PARSE, "Respuesta inválida"),
    (TIMEOUT, "No responde"),
    (NETWORK, "Sin red"),
    (TLS, "Falla de conexión segura"),
    (AUTH, "Certificado o autorización"),
    (SOAP_FAULT, "ARCA informó un error"),
    (CONFIG, "Configuración"),
    (UNKNOWN, "Desconocido"),
]

ENV_TYPE_SELECTION = [("production", "Producción"), ("homologation", "Homologación")]

OPERATION_SELECTION = [
    ("cae", "Pedido de factura"),
    ("control", "Control del servicio"),
    ("dummy", "Prueba del servicio"),
    ("ultimo", "Último número autorizado"),
    ("pos_numbers", "Puntos de venta"),
    ("missing", "Facturas faltantes"),
]

# Nombre de la consulta en el estado de ARCA → consulta de la bitácora.
OPERATION_MAP = {
    "CAESolicitar": "cae",
    "CompUltimoAutorizado": "ultimo",
    "HTTPProbe": "control",
    "FEDummy": "dummy",
    "CronRecoveryHTTP": "control",
    "CronRecoveryDummy": "dummy",
}

# Origen cuando quien consulta no lo dice.
DEFAULT_SOURCE = {
    "HTTPProbe": "sonda",
    "FEDummy": "sonda",
    "CronRecoveryHTTP": "recuperacion",
    "CronRecoveryDummy": "recuperacion",
}


class BlAfipArcaEvent(models.Model):
    _name = "bl.afip.arca.event"
    _description = "Consulta a ARCA"
    _order = "at desc, id desc"
    _rec_name = "operation"

    company_id = fields.Many2one("res.company", string="Empresa", required=True, index=True)
    afip_ws = fields.Char(string="Servicio", required=True)
    env_type = fields.Selection(ENV_TYPE_SELECTION, string="Ambiente", required=True, default="production")
    at = fields.Datetime(string="Hora", required=True, default=fields.Datetime.now)
    operation = fields.Selection(OPERATION_SELECTION, string="Consulta", required=True)
    source = fields.Selection(
        [
            ("sonda", "Control automático"),
            ("factura", "Factura"),
            ("caja", "Caja"),
            ("asistente", "Asistente"),
            ("recuperacion", "Recuperación"),
        ],
        string="Origen",
    )
    result = fields.Selection(
        [("ok", "Respondió"), ("fallo", "Falló"), ("rechazo", "Rechazó el comprobante")],
        string="Resultado",
        required=True,
    )
    error_type = fields.Selection(ERROR_TYPE_SELECTION, string="Tipo de falla")
    error_summary = fields.Char(string="Detalle", size=255)
    http_status = fields.Char(string="Código HTTP")
    response_time = fields.Float(string="Tiempo (s)", digits=(10, 3))
    move_id_int = fields.Integer(string="Factura (id)")
    move_ref = fields.Char(string="Factura")
    pos_order_id_int = fields.Integer(string="Venta (id)")
    test_mode = fields.Boolean(string="Simulación", default=False)
    cut_id = fields.Many2one("bl.afip.cut", string="Corte", ondelete="cascade", index="btree_not_null")
    folded = fields.Boolean(string="Plegada", default=False)
    file_failed = fields.Boolean(string="No llegó al archivo", default=False)

    def init(self):
        super().init()
        # El plegado lee, por clave, las consultas que todavía no ordenó.
        create_index(
            self.env.cr,
            "bl_afip_arca_event_to_fold_idx",
            self._table,
            ["company_id", "afip_ws", "env_type", "at", "id"],
            where="NOT folded",
        )
        # El umbral de lentitud toma 30 días de tiempos de respuestas reales.
        create_index(
            self.env.cr,
            "bl_afip_arca_event_samples_idx",
            self._table,
            ["afip_ws", "env_type", "operation", "at"],
            where="result IN ('ok', 'rechazo') AND NOT test_mode",
        )

    @api.model
    def _bl_record(self, vals_list):
        """Agrega consultas a la bitácora en una transacción propia. Devuelve los ids; [] si no pudo.

        Nunca lanza: la bitácora no puede cortar una factura ni una consulta.
        """
        if isinstance(vals_list, dict):
            vals_list = [vals_list]
        if not vals_list:
            return []
        clean = []
        for vals in vals_list:
            vals = dict(vals)
            if vals.get("error_summary"):
                vals["error_summary"] = bl_short(vals["error_summary"])
            if vals.get("http_status") not in (None, False):
                vals["http_status"] = str(vals["http_status"])[:16]
            clean.append(vals)
        # El archivo aparte va antes que la base: si la base no puede guardar la consulta, queda igual en el archivo.
        # Cada consulta la escribe una sola vez el proceso que la registra. Las simulaciones no se escriben.
        real = [vals for vals in clean if not vals.get("test_mode")]
        if real and not bl_cut_file_write(self.env.cr.dbname, [self._bl_file_entry(vals) for vals in real]):
            for vals in real:
                vals["file_failed"] = True
        try:
            with bl_separate_env(self.env) as env:
                env.cr.execute("SET LOCAL lock_timeout = %s", (EVENT_LOCK_TIMEOUT,))
                return env[self._name].create(clean).ids
        except Exception:
            _logger.warning("bl_afip_status: no se pudo guardar la consulta a ARCA en la bitácora", exc_info=True)
            return []

    @api.model
    def _bl_file_entry(self, vals):
        """La línea `CONSULTA` del archivo aparte: operación, resultado, tipo de falla, tiempo y factura o venta."""
        parts = [vals.get("operation") or "-", vals.get("source") or "-", vals.get("result") or "-"]
        if vals.get("error_type"):
            parts.append(vals["error_type"])
        if vals.get("response_time") not in (None, False):
            parts.append("%.3f s" % vals["response_time"])
        if vals.get("move_ref") or vals.get("move_id_int"):
            parts.append("factura %s" % (vals.get("move_ref") or vals["move_id_int"]))
        elif vals.get("pos_order_id_int"):
            parts.append("venta %s" % vals["pos_order_id_int"])
        if vals.get("http_status"):
            parts.append("HTTP %s" % vals["http_status"])
        if vals.get("error_summary"):
            parts.append(vals["error_summary"])
        return ("CONSULTA", " · ".join(str(part) for part in parts), vals.get("company_id"), vals.get("afip_ws"),
                vals.get("env_type") or "production")

    @api.model
    def _bl_note(self, vals_list):
        """Agrega consultas a la bitácora y las ordena en cortes, cada cosa en su conexión aparte. Nunca lanza.

        Se llama después de que el dueño de la consulta confirmó lo suyo: ni la bitácora ni los cortes pueden demorar
        o cortar una factura.
        """
        if isinstance(vals_list, dict):
            vals_list = [vals_list]
        vals_list = [vals for vals in vals_list or [] if vals and vals.get("company_id") and vals.get("afip_ws")]
        ids = self._bl_record(vals_list)
        if not ids:
            return ids
        keys = []
        for vals in vals_list:
            key = (vals["company_id"], vals["afip_ws"], vals.get("env_type") or "production", bool(vals.get("test_mode")))
            if key not in keys:
                keys.append(key)
        for key in keys:
            self.env["bl.afip.cut"]._bl_fold_safe(*key)
        return ids

    # ------------------------------------------------------------------ pantalla de cortes (calculado, solo lectura)
    at_label = fields.Char(string="A las", compute="_compute_screen_labels")
    result_label = fields.Char(string="Respuesta", compute="_compute_screen_labels")
    error_label = fields.Char(string="Falla", compute="_compute_screen_labels")
    time_label = fields.Char(string="Tardó", compute="_compute_screen_labels")

    @api.depends("at", "operation", "result", "error_type", "response_time", "cut_id.ended_at")
    def _compute_screen_labels(self):
        errors = dict(ERROR_TYPE_SELECTION)
        results = dict(self._fields["result"].selection)
        closers = {}
        for cut in self.cut_id.filtered("ended_at"):
            # La respuesta que cerró el corte: la primera correcta, de las que cierran, en el segundo de la vuelta.
            from_cut = cut.event_ids.filtered(lambda e: e.result == "ok" and e.at == cut.ended_at
                                               and CLOSED_BY_OPERATION.get(e.operation) == cut.closed_by)
            if from_cut:
                closers[cut.id] = from_cut.sorted(lambda e: (e.at, e.id))[0]
        for event in self:
            event.at_label = bl_local(event.company_id, event.at, "%H:%M:%S")
            if event.result == "ok":
                label = "Autorizó" if event.operation == "cae" else "Respondió"
                if event == closers.get(event.cut_id.id):
                    label += " · cerró el corte"
            else:
                label = results.get(event.result, event.result or "")
            event.result_label = label
            error = errors.get(event.error_type, event.error_type or "")
            # «No responde» → «no responde»; «ARCA da error» queda igual.
            event.error_label = (error[:1].lower() + error[1:] if error[:2] != error[:2].upper() else error) or "—"
            event.time_label = "%s s" % bl_ar_number(event.response_time, 2) if event.response_time else "—"
