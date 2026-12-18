import logging

from psycopg2 import errors as pg_errors

from odoo import api, fields, models
from odoo.tools import float_compare

from .bl_afip_cursor import bl_separate_env

_logger = logging.getLogger(__name__)

STATES = [
    ("requesting", "Pidiendo"),
    ("authorized", "Con CAE"),
    ("applied", "Aplicada"),
    ("rejected", "Rechazada"),
    ("mismatch", "Con error"),
]

# Columnas que se escriben al anotar el pedido, antes de llamar a ARCA.
_RESERVE_COLUMNS = (
    "sale_key",
    "company_id",
    "env_type",
    "afip_ws",
    "pos_number",
    "document_code",
    "number",
    "move_id_int",
    "amount_total",
    "partner_vat",
    "invoice_date",
    "source",
)
_ROW_COLUMNS = (
    "id, state, sale_key, company_id, env_type, afip_ws, pos_number, document_code, number, move_id_int, "
    "move_name, amount_total, partner_vat, invoice_date, cae, cae_due_date, afip_result, xml_request, "
    "xml_response, note"
)


class BlAfipCaeCustody(models.Model):
    """CAE en custodia: que un CAE que dio ARCA nunca se pierda y que una venta nunca tenga dos.

    Se lee y se escribe solo por la conexión aparte (`bl_separate_env`), que confirma enseguida: así
    sobrevive aunque la operación de la factura vuelva atrás. MEDIDO: un choque al confirmar la factura
    revertía la operación entera con el CAE ya dado, y el reintento pedía el número siguiente.
    """

    _name = "bl.afip.cae.custody"
    _description = "CAE en custodia"
    _order = "id desc"
    _rec_name = "sale_key"

    sale_key = fields.Char(string="Venta", required=True, index=True, readonly=True)
    company_id = fields.Many2one("res.company", string="Empresa", required=True, readonly=True)
    currency_id = fields.Many2one(related="company_id.currency_id", string="Moneda")
    env_type = fields.Selection(
        [("production", "Producción"), ("homologation", "Homologación")], string="Ambiente", readonly=True
    )
    afip_ws = fields.Char(string="Servicio", readonly=True)
    pos_number = fields.Integer(string="Punto de venta", readonly=True)
    document_code = fields.Char(string="Tipo de comprobante", readonly=True)
    number = fields.Integer(string="Número", readonly=True)
    state = fields.Selection(STATES, string="Estado", required=True, default="requesting", index=True, readonly=True)
    # Con índice: el resumen de ventas de cada corte busca aquí la hora del CAE de sus facturas.
    move_id_int = fields.Integer(string="Id de la factura", readonly=True, index=True)
    move_name = fields.Char(string="Comprobante", readonly=True)
    amount_total = fields.Monetary(string="Importe", currency_field="currency_id", readonly=True)
    partner_vat = fields.Char(string="CUIT/DNI del receptor", readonly=True)
    invoice_date = fields.Date(string="Fecha", readonly=True)
    cae = fields.Char(string="CAE", readonly=True)
    cae_due_date = fields.Date(string="Vencimiento del CAE", readonly=True)
    afip_result = fields.Char(string="Resultado ARCA", readonly=True)
    xml_request = fields.Text(string="Pedido enviado", readonly=True, groups="base.group_system")
    xml_response = fields.Text(string="Respuesta de ARCA", readonly=True, groups="base.group_system")
    requested_at = fields.Datetime(string="Pedido el", readonly=True)
    authorized_at = fields.Datetime(string="Autorizado el", readonly=True)
    applied_at = fields.Datetime(string="Aplicado el", readonly=True)
    source = fields.Selection(
        [("pos", "Caja"), ("queue", "Cola"), ("backend", "Sistema"), ("consult", "Adoptado por consulta")],
        string="Origen",
        readonly=True,
    )
    note = fields.Text(string="Nota", readonly=True)

    def init(self):
        # Odoo 18 no declara índices parciales: van por SQL.
        cr = self.env.cr
        # Una venta no puede tener dos pedidos vivos ni un pedido y un CAE sin aplicar.
        cr.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS bl_afip_cae_custody_sale_live
               ON bl_afip_cae_custody (sale_key) WHERE state IN ('requesting', 'authorized')"""
        )
        # Un número no se usa dos veces.
        cr.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS bl_afip_cae_custody_number_live
               ON bl_afip_cae_custody (company_id, env_type, afip_ws, pos_number, document_code, number)
               WHERE state IN ('requesting', 'authorized', 'applied')"""
        )
        cr.execute(
            """CREATE INDEX IF NOT EXISTS bl_afip_cae_custody_state_requested
               ON bl_afip_cae_custody (state, requested_at)"""
        )

    # ------------------------------------------------------------------ escritura, siempre por conexión aparte
    @api.model
    def _bl_reserve(self, values):
        """Anota el pedido antes de llamar a ARCA. Devuelve el id, o False si la venta o el número ya están
        tomados por otro proceso: en ese caso no se llama a ARCA."""
        columns = [column for column in _RESERVE_COLUMNS if column in values]
        params = [values[column] for column in columns]
        try:
            with bl_separate_env(self.env) as env:
                env.cr.execute(
                    "INSERT INTO bl_afip_cae_custody (%s, state, requested_at, create_uid, write_uid, create_date, "
                    "write_date) VALUES (%s, 'requesting', now() at time zone 'UTC', %%s, %%s, "
                    "now() at time zone 'UTC', now() at time zone 'UTC') ON CONFLICT DO NOTHING RETURNING id"
                    % (", ".join(columns), ", ".join(["%s"] * len(columns))),
                    params + [self.env.uid, self.env.uid],
                )
                row = env.cr.fetchone()
        except pg_errors.SerializationFailure:
            # La conexión aparte también abre en lectura repetible: si la fila que choca la confirmó otro proceso
            # después de la foto, PostgreSQL no devuelve «sin fila» en ON CONFLICT DO NOTHING sino este error.
            # MEDIDO el 16/12 en el banco con dos pedidos del mismo número: el segundo fallaba en lugar de
            # devolver «tomado», y adhoc confirmaba la factura con «/» y sin CAE.
            return False
        return row[0] if row else False

    @api.model
    def _bl_mark_authorized(self, custody_id, values):
        """ARCA dio el CAE: queda guardado antes de que adhoc escriba la factura y confirme."""
        with bl_separate_env(self.env) as env:
            env.cr.execute(
                """UPDATE bl_afip_cae_custody
                      SET state = 'authorized', cae = %s, cae_due_date = %s, afip_result = %s,
                          xml_request = %s, xml_response = %s, note = %s, source = COALESCE(%s, source),
                          authorized_at = now() at time zone 'UTC', write_date = now() at time zone 'UTC'
                    WHERE id = %s AND state = 'requesting'""",
                (
                    values.get("cae"),
                    values.get("cae_due_date"),
                    values.get("afip_result"),
                    values.get("xml_request"),
                    values.get("xml_response"),
                    values.get("note"),
                    values.get("source"),
                    custody_id,
                ),
            )
            return bool(env.cr.rowcount)

    @api.model
    def _bl_mark_rejected(self, custody_id, note=None):
        """ARCA respondió sin CAE: libera la venta y el número."""
        with bl_separate_env(self.env) as env:
            env.cr.execute(
                """UPDATE bl_afip_cae_custody
                      SET state = 'rejected', note = %s, write_date = now() at time zone 'UTC'
                    WHERE id = %s AND state = 'requesting'""",
                (note or None, custody_id),
            )

    @api.model
    def _bl_mark_mismatch(self, custody_id, note):
        """Hay un CAE para la venta pero con otros datos: no se adopta ni se pide otro; lo decide un administrador."""
        with bl_separate_env(self.env) as env:
            env.cr.execute(
                """UPDATE bl_afip_cae_custody
                      SET state = 'mismatch', note = %s, write_date = now() at time zone 'UTC'
                    WHERE id = %s AND state IN ('requesting', 'authorized')""",
                (note, custody_id),
            )
        _logger.warning("CAE en custodia %s con datos distintos a la factura: %s", custody_id, note)

    @api.model
    def _bl_find_blocking(self, values, stale_seconds):
        """La fila que impidió anotar el pedido: la de la misma venta (pidiendo o con CAE) o la que ya tiene ese
        número. `stale` dice si es un pedido sin respuesta más viejo que `stale_seconds` (el proceso murió o
        perdió la respuesta): ahí se consulta a ARCA (R7, A8)."""
        with bl_separate_env(self.env) as env:
            env.cr.execute(
                "SELECT %s, (state = 'requesting' AND requested_at < (now() at time zone 'UTC') - "
                "make_interval(secs => %%s)) AS stale FROM bl_afip_cae_custody "
                "WHERE (sale_key = %%s AND state IN ('requesting', 'authorized')) "
                "   OR (company_id = %%s AND env_type = %%s AND afip_ws = %%s AND pos_number = %%s "
                "       AND document_code = %%s AND number = %%s AND state IN ('requesting', 'authorized', 'applied')) "
                "ORDER BY (sale_key = %%s) DESC, id DESC LIMIT 1" % _ROW_COLUMNS,
                (
                    stale_seconds,
                    values["sale_key"],
                    values["company_id"],
                    values["env_type"],
                    values["afip_ws"],
                    values["pos_number"],
                    values["document_code"],
                    values["number"],
                    values["sale_key"],
                ),
            )
            return env.cr.dictfetchone()

    def _bl_mark_applied(self, custody_id, move_id):
        """Después de confirmar la operación de la factura (cr.postcommit): si la factura quedó CONFIRMADA con su
        CAE, la fila pasa a «Aplicada» con el comprobante. Sin `custody_id`, la fila se busca por el CAE.

        adhoc confirma la operación con la factura todavía en borrador (l10n_ar_afipws_fe, account_move.py:328): una
        factura en borrador no alcanza. MEDIDO el 16/12 en el banco: 518 de 518 filas «Aplicada» sin comprobante, y
        12 con la factura en borrador, que así no aparecían en «Sin aplicar»."""
        try:
            with bl_separate_env(self.env) as env:
                cr = env.cr
                cr.execute(
                    "SELECT name, afip_auth_code, company_id FROM account_move WHERE id = %s AND state = 'posted'",
                    (move_id,),
                )
                move = cr.fetchone()
                if not move or not move[1]:
                    return
                cr.execute(
                    """UPDATE bl_afip_cae_custody
                          SET state = 'applied', move_id_int = %s, move_name = %s,
                              applied_at = now() at time zone 'UTC', write_date = now() at time zone 'UTC'
                        WHERE cae = %s AND state IN ('authorized', 'applied') AND company_id = %s
                          AND (%s::integer IS NULL OR id = %s)""",
                    # Solo filas de la empresa de la factura: un CAE repetido de la ARCA de prueba marcaba filas de
                    # otra empresa. MEDIDO el 16/12 en el banco. El id de factura de la fila no sirve de filtro: es el
                    # del intento que la reservó, y después de un choque el reintento confirma otra factura.
                    (move_id, move[0] if move[0] and move[0] != "/" else None, move[1], move[2], custody_id, custody_id),
                )
        except Exception:
            # La factura ya está confirmada con su CAE; si esto falla, la reparación de _bl_find_for_sale lo
            # completa en la próxima lectura.
            _logger.exception("No se pudo marcar como aplicada la custodia %s", custody_id)

    # ------------------------------------------------------------------ lectura, siempre por conexión aparte
    @api.model
    def _bl_find_for_sale(self, sale_key):
        """CAE ya dado para la venta, buscado sin número: el reintento calcula último de ARCA + 1 y no
        encontraría N. Devuelve un diccionario o None.

        Se repara sola: una fila «Con CAE» que ya tiene una factura confirmada con ese CAE pasa a «Aplicada».
        """
        with bl_separate_env(self.env) as env:
            cr = env.cr
            cr.execute(
                # «Con error» también se devuelve: frena la venta hasta que la revise un administrador (A13).
                "SELECT %s FROM bl_afip_cae_custody WHERE sale_key = %%s "
                "AND state IN ('authorized', 'applied', 'mismatch') "
                "ORDER BY (state = 'mismatch') DESC, (state = 'authorized') DESC, id DESC LIMIT 1" % _ROW_COLUMNS,
                (sale_key,),
            )
            row = cr.dictfetchone()
            if row and row["state"] == "authorized" and row["cae"]:
                cr.execute(
                    # De la misma empresa, como la marca de aplicada (un CAE repetido de la ARCA de prueba cruzaba empresas).
                    "SELECT id, name FROM account_move WHERE afip_auth_code = %s AND state = 'posted' AND company_id = %s "
                    "ORDER BY id LIMIT 1",
                    (row["cae"], row["company_id"]),
                )
                move = cr.fetchone()
                if move:
                    cr.execute(
                        """UPDATE bl_afip_cae_custody
                              SET state = 'applied', move_id_int = %s, move_name = %s,
                                  applied_at = now() at time zone 'UTC', write_date = now() at time zone 'UTC'
                            WHERE id = %s AND state = 'authorized'""",
                        (move[0], move[1], row["id"]),
                    )
                    row.update(state="applied", move_id_int=move[0], move_name=move[1])
        return row

    @api.model
    def _bl_move_with_cae(self, cae, exclude_move_id):
        """Otra factura que ya tiene ese CAE en la base: (id, número) o None."""
        with bl_separate_env(self.env) as env:
            env.cr.execute(
                "SELECT id, name FROM account_move WHERE afip_auth_code = %s AND id != %s ORDER BY id LIMIT 1",
                (cae, exclude_move_id),
            )
            return env.cr.fetchone()

    @api.model
    def _bl_differences(self, saved, values):
        """Lo que no coincide entre el CAE guardado y la factura que lo quiere tomar (vacío si coinciden)."""
        checks = [
            ("empresa", saved.get("company_id"), values.get("company_id")),
            ("ambiente", saved.get("env_type"), values.get("env_type")),
            ("servicio", saved.get("afip_ws"), values.get("afip_ws")),
            ("punto de venta", saved.get("pos_number") or 0, values.get("pos_number") or 0),
            ("tipo de comprobante", saved.get("document_code") or "", values.get("document_code") or ""),
            ("receptor", saved.get("partner_vat") or "", values.get("partner_vat") or ""),
            ("fecha", saved.get("invoice_date"), values.get("invoice_date")),
        ]
        differences = [label for label, before, now in checks if before != now]
        if float_compare(float(saved.get("amount_total") or 0.0), float(values.get("amount_total") or 0.0), 2):
            differences.append("importe")
        return differences
