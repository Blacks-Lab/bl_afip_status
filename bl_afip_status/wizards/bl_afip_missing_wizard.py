# Copyright 2026 Ernesto Bernis - BlackLabs
import logging
import time
from datetime import datetime, timedelta

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import formatLang

from ..models.afip_error import classify_afip_error

_logger = logging.getLogger(__name__)

# Sistema de punto de venta de l10n_ar que factura por wsfe (adhoc, account_journal.py:_get_type_mapping). Es el único
# servicio en el que ARCA deja consultar un comprobante por número (CONSULT_SERVICES en account_move.py).
WSFE_POS_SYSTEM = "RAW_MAW"
# Tope de números a consultar en una búsqueda: cada consulta tarda medio segundo o más, y todo corre en un solo pedido
# del navegador. Con más, se pide achicar el rango.
MAX_QUERIES = 500


class BlAfipMissingWizard(models.TransientModel):
    _name = "bl.afip.missing.wizard"
    _description = "ARCA: comprobantes autorizados que Odoo no tiene"

    company_id = fields.Many2one("res.company", string="Empresa", required=True, default=lambda self: self.env.company)
    journal_id = fields.Many2one(
        "account.journal",
        string="Punto de venta",
        required=True,
        default=lambda self: self._default_journal(),
        domain="[('company_id', '=', company_id), ('type', '=', 'sale'), "
        "('l10n_ar_afip_pos_system', '=', '" + WSFE_POS_SYSTEM + "')]",
    )
    date_from = fields.Date(string="Desde", required=True, default=lambda self: self._default_date_from())
    date_to = fields.Date(string="Hasta", required=True, default=fields.Date.context_today)
    searched = fields.Boolean(string="Ya se buscó", readonly=True)
    line_ids = fields.One2many("bl.afip.missing.line", "wizard_id", string="Faltan en Odoo", readonly=True)
    missing_count = fields.Integer(string="Faltan en Odoo", readonly=True)
    odoo_count = fields.Integer(string="Facturas con CAE en Odoo", readonly=True)
    last_count = fields.Integer(string="Últimos números consultados", readonly=True)
    query_count = fields.Integer(string="Consultas hechas a ARCA", readonly=True)
    query_detail = fields.Char(string="Detalle de las consultas", compute="_compute_query_detail")

    @api.model
    def _default_journal(self):
        return self.env["account.journal"].search(
            [("company_id", "=", self.env.company.id), ("type", "=", "sale"), ("l10n_ar_afip_pos_system", "=", WSFE_POS_SYSTEM)],
            order="l10n_ar_afip_pos_number, id",
            limit=1,
        )

    @api.model
    def _default_date_from(self):
        days = self.env["bl.afip.status"]._get_param("missing_days", 30)
        return fields.Date.context_today(self) - timedelta(days=max(int(days or 0), 1))

    @api.depends("last_count", "query_count")
    def _compute_query_detail(self):
        for wizard in self:
            consults = wizard.query_count - wizard.last_count
            if wizard.last_count == 1:
                wizard.query_detail = _("(1 último número + %(count)s)", count=consults)
            else:
                wizard.query_detail = _("(%(last)s últimos números + %(count)s)", last=wizard.last_count, count=consults)

    # ------------------------------------------------------------------ búsqueda
    def action_search(self):
        self.ensure_one()
        if self.date_from > self.date_to:
            raise UserError(_("La fecha «Desde» es posterior a «Hasta»."))
        journal = self.journal_id
        pos_number = journal.l10n_ar_afip_pos_number
        doc_types = self._bl_document_types()
        plans = []
        last_count = 0
        for doc_type in doc_types:
            last = self._bl_arca_last_number(doc_type)
            last_count += 1
            numbers = self._bl_odoo_numbers(doc_type)
            plans.append((doc_type, numbers, self._bl_candidates(numbers, last)))
        total = sum(len(candidates) for _doc, _numbers, candidates in plans)
        if total > MAX_QUERIES:
            raise self._bl_too_many(total)
        ws = None
        if total:
            started = time.monotonic()
            try:
                ws = self.company_id.get_connection("wsfe").connect()
            except Exception as error:
                self._bl_note_failure(error, response_time=time.monotonic() - started)
                raise UserError(
                    _("No se pudo conectar con ARCA: no se puede armar la lista.\n\n%(detail)s", detail=_first_line(error))
                ) from error
        Move = self.env["account.move"]
        lines = []
        consults = 0
        for doc_type, numbers, candidates in plans:
            for number in candidates:
                found = Move._bl_consult_arca(ws, "wsfe", doc_type.code, pos_number, number)
                consults += 1
                if found is None:
                    self._bl_note_failure(
                        summary=_("ARCA no contestó la consulta del comprobante %s", _doc_name(doc_type, pos_number, number))
                    )
                    raise UserError(
                        _(
                            "ARCA no contestó la consulta del comprobante %(number)s: la lista no estaría completa. "
                            "Probá de nuevo en unos minutos.",
                            number=_doc_name(doc_type, pos_number, number),
                        )
                    )
                if not found:
                    continue
                arca_date = _parse_date(found.get("date"))
                if not arca_date or not (self.date_from <= arca_date <= self.date_to):
                    continue
                lines.append(self._bl_line_vals(doc_type, pos_number, number, found, arca_date, numbers))
        self.write(
            {
                "searched": True,
                "line_ids": [Command.clear()] + [Command.create(vals) for vals in lines],
                "missing_count": len(lines),
                "odoo_count": self._bl_odoo_cae_count(doc_types),
                "last_count": last_count,
                "query_count": last_count + consults,
            }
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Comprobantes que ARCA autorizó y Odoo no tiene"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
            "context": self.env.context,
        }

    def _bl_document_types(self):
        """Los tipos de comprobante que este punto de venta ya emitió desde Odoo: los faltantes se buscan en su
        numeración. Un tipo que Odoo nunca emitió no tiene numeración propia contra la cual comparar."""
        self.env.cr.execute(
            """SELECT DISTINCT l10n_latam_document_type_id FROM account_move
               WHERE journal_id = %s AND l10n_latam_document_type_id IS NOT NULL AND name != '/'
                 AND sequence_number > 0""",
            (self.journal_id.id,),
        )
        ids = [row[0] for row in self.env.cr.fetchall()]
        return self.env["l10n_latam.document.type"].browse(ids).filtered(lambda d: (d.code or "").isdigit()).sorted("code")

    def _bl_arca_last_number(self, doc_type):
        journal = self.journal_id
        try:
            # Pasa por el registro de estado del módulo (y por el modo de prueba), igual que al facturar.
            result = journal.with_context(bl_afip_requesting=True).get_pyafipws_last_invoice(doc_type)
            return int(result)
        except Exception as error:
            raise UserError(
                _(
                    "ARCA no informó el último número autorizado de %(doc)s en el punto de venta %(pos)s: no se puede "
                    "armar la lista. Probá de nuevo en unos minutos.\n\n%(detail)s",
                    doc=doc_type.doc_code_prefix or doc_type.name,
                    pos="%05d" % journal.l10n_ar_afip_pos_number,
                    detail=_first_line(error.__cause__ or error),
                )
            ) from error

    def _bl_odoo_numbers(self, doc_type):
        """{número: fecha} de los comprobantes que Odoo tiene en este punto de venta y tipo, en cualquier estado."""
        self.env.cr.execute(
            """SELECT sequence_number, invoice_date FROM account_move
               WHERE journal_id = %s AND l10n_latam_document_type_id = %s AND name != '/' AND sequence_number > 0""",
            (self.journal_id.id, doc_type.id),
        )
        return dict(self.env.cr.fetchall())

    def _bl_candidates(self, numbers, last):
        """Números que Odoo no tiene entre el último de Odoo antes del rango y el primero de Odoo después del rango
        (o el último de ARCA). Sin comprobantes de Odoo antes del rango, se arranca del primero que tiene Odoo: lo
        anterior es numeración de antes de facturar con Odoo, no algo que Odoo perdió."""
        if not last:
            return []
        before = [n for n, d in numbers.items() if d and d < self.date_from]
        after = [n for n, d in numbers.items() if d and d > self.date_to]
        if before:
            low = max(before) + 1
        elif numbers:
            low = min(numbers)
        else:
            low = 1
        high = min(min(after) - 1, last) if after else last
        # Se cuenta antes de armar la lista: con un hueco enorme (un punto de venta que usó otro sistema) serían millones
        # de números. MEDIDO el 16/12 en el banco: con 90 millones de diferencia cortaba con MemoryError, sin el aviso.
        count = (high - low + 1) - sum(1 for n in numbers if low <= n <= high)
        if count > MAX_QUERIES:
            raise self._bl_too_many(count)
        return [n for n in range(low, high + 1) if n not in numbers]

    def _bl_note_failure(self, error=None, summary=None, response_time=None):
        """Deja en el registro de consultas la del asistente que falló, por su conexión aparte: queda aunque
        la búsqueda vuelva atrás con el aviso. Nunca lanza, y el mensaje al usuario sigue igual."""
        try:
            info = classify_afip_error(error) if error is not None else {}
            self.env["bl.afip.arca.event"]._bl_note({
                "company_id": self.company_id.id,
                "afip_ws": "wsfe",
                "env_type": self.env["res.company"]._get_environment_type(),
                "operation": "missing",
                "source": "asistente",
                "result": "fallo",
                "error_type": info.get("error_type") or False,
                "error_summary": summary or info.get("summary"),
                "http_status": info.get("http_status") or False,
                "response_time": response_time,
            })
        except Exception:  # noqa: BLE001 - el registro nunca cambia lo que ve el usuario
            _logger.warning("bl_afip_status: no se pudo registrar la falla del asistente de faltantes", exc_info=True)

    def _bl_too_many(self, count):
        return UserError(
            _(
                "Hay %(count)s números para preguntarle a ARCA en ese rango y el tope es %(max)s: achicá las fechas.",
                count=count,
                max=MAX_QUERIES,
            )
        )

    def _bl_line_vals(self, doc_type, pos_number, number, found, arca_date, numbers):
        currency = self.company_id.currency_id
        code = found.get("currency_code")
        if code and code != "PES":
            currency = self.env["res.currency"].with_context(active_test=False).search(
                [("l10n_ar_afip_code", "=", code)], limit=1
            ) or currency
        processed = found.get("processed") or ""
        if len(processed) == 14:
            when = "%s/%s %s:%s" % (processed[6:8], processed[4:6], processed[8:10], processed[10:12])
        else:
            when = arca_date.strftime("%d/%m")
        try:
            amount = float(found.get("total") or 0.0)
        except (TypeError, ValueError):
            amount = 0.0
        return {
            "document_type_id": doc_type.id,
            "number": number,
            "name": _doc_name(doc_type, pos_number, number),
            "arca_date": arca_date,
            "arca_when": when,
            "cae": found.get("cae") or "",
            "amount": amount,
            "currency_id": currency.id,
            "next_odoo": self._bl_next_in_odoo(doc_type, number, numbers),
        }

    def _bl_next_in_odoo(self, doc_type, number, numbers):
        """La siguiente que tiene Odoo, con su importe: si coincide con la que faltó, puede ser el reintento."""
        later = [n for n in numbers if n > number]
        if not later:
            return ""
        move = self.env["account.move"].search(
            [("journal_id", "=", self.journal_id.id), ("l10n_latam_document_type_id", "=", doc_type.id),
             ("sequence_number", "=", min(later)), ("name", "!=", "/")],
            limit=1,
        )
        if not move:
            return ""
        return "%s %s · %s" % (
            doc_type.doc_code_prefix or doc_type.name,
            min(later),
            formatLang(self.env, move.amount_total, currency_obj=move.currency_id),
        )

    def _bl_odoo_cae_count(self, doc_types):
        if not doc_types:
            return 0
        return self.env["account.move"].search_count(
            [("journal_id", "=", self.journal_id.id), ("l10n_latam_document_type_id", "in", doc_types.ids),
             ("invoice_date", ">=", self.date_from), ("invoice_date", "<=", self.date_to), ("afip_auth_code", "!=", False)]
        )


class BlAfipMissingLine(models.TransientModel):
    _name = "bl.afip.missing.line"
    _description = "ARCA: comprobante autorizado que Odoo no tiene"
    _order = "document_type_id, number"

    wizard_id = fields.Many2one("bl.afip.missing.wizard", string="Búsqueda", required=True, ondelete="cascade")
    document_type_id = fields.Many2one("l10n_latam.document.type", string="Tipo", readonly=True)
    number = fields.Integer(string="Número de comprobante", readonly=True)
    name = fields.Char(string="Número", readonly=True)
    arca_date = fields.Date(string="Fecha (ARCA)", readonly=True)
    arca_when = fields.Char(string="Fecha y hora (ARCA)", readonly=True)
    cae = fields.Char(string="CAE", readonly=True)
    currency_id = fields.Many2one("res.currency", string="Moneda", readonly=True)
    amount = fields.Monetary(string="Importe según ARCA", currency_field="currency_id", readonly=True)
    next_odoo = fields.Char(string="Siguiente en Odoo (posible reintento)", readonly=True)


def _doc_name(doc_type, pos_number, number):
    return "%s %05d-%08d" % (doc_type.doc_code_prefix or doc_type.name, pos_number, number)


def _parse_date(value):
    text = str(value or "").replace("-", "")
    try:
        return datetime.strptime(text[:8], "%Y%m%d").date() if len(text) >= 8 else None
    except ValueError:
        return None


def _first_line(error):
    text = str(error or "").strip()
    return text.splitlines()[0] if text else ""
