import json
import logging
import time
from datetime import timedelta

from odoo import _, fields, models

from odoo.addons.bl_afip_status.models.afip_error import classify_afip_error
from odoo.addons.bl_afip_status.models.bl_afip_cursor import bl_separate_env

_logger = logging.getLogger(__name__)

POS_LIST_TTL = timedelta(days=1)
# La lista es un recuerdo de un día: si la fila de estado está tomada no se la espera más que esto, y no se guarda.
POS_LIST_LOCK_TIMEOUT = "1s"


class PosSession(models.Model):
    _inherit = "pos.session"

    def _load_pos_data(self, data):
        result = super()._load_pos_data(data)
        if result.get("data"):
            result["data"][0]["_bl_afip"] = self._bl_afip_pos_info()
        return result

    def _bl_afip_journal(self):
        """Diario electrónico con el que factura la caja.

        Normalmente el diario de facturas de la caja. Con el modo de diario alternativo (otro módulo de la casa) el
        principal puede no ser electrónico y el electrónico es el segundo: MEDIDO el 16/12 en una caja de prueba, que
        factura por el segundo diario; en otra base, las 4 cajas facturan por el principal.
        """
        config = self.config_id
        journal = config.invoice_journal_id
        if journal.afip_ws:
            return journal
        if config._fields.get("bl_enable_secondary_invoice_journal_mode") and config._fields.get(
            "bl_secondary_invoice_journal_id"
        ):
            secondary = config.bl_secondary_invoice_journal_id
            if config.bl_enable_secondary_invoice_journal_mode and secondary.afip_ws:
                return secondary
        return journal

    def _bl_afip_pos_info(self):
        """Estado inicial de ARCA para la caja: el guardado, sin consultar a ARCA al abrir."""
        config = self.config_id
        journal = self._bl_afip_journal()
        state = {}
        warn_config = self.env["bl.afip.status"]._get_param("pos_warn_config", True)
        if self.env.user._is_internal():
            try:
                state = self.env["bl.afip.status"]._systray_payload()
            except Exception:  # noqa: BLE001 - la caja abre igual; la pastilla queda en «SIN DATOS»
                _logger.exception("bl_afip_status_pos: no se pudo leer el estado de ARCA al abrir la caja %s", config.id)
        return {
            "company_id": config.company_id.id,
            "afip_ws": journal.afip_ws or False,
            "pos_number": journal.l10n_ar_afip_pos_number or 0,
            "config_name": config.name or "",
            "state": state,
            "warn_config": warn_config,
            "config_warning": self._bl_config_warning() if warn_config else "",
        }

    # ------------------------------------------------------------------ caja mal configurada
    def _bl_config_warning(self):
        """Aviso sin consultar a ARCA: la caja factura con un diario que no es electrónico y la empresa sí factura
        electrónico. MEDIDO en producción: tres cajas facturaron con el diario preimpreso hasta el 15/12."""
        config = self.config_id
        journal = self._bl_afip_journal()
        if not journal or journal.afip_ws:
            return ""
        electronic_systems = list(self.env["account.journal"]._get_type_mapping())
        has_electronic = self.env["account.journal"].sudo().search_count(
            [("company_id", "=", config.company_id.id), ("type", "=", "sale"),
             ("l10n_ar_afip_pos_system", "in", electronic_systems)],
            limit=1,
        )
        if not has_electronic:
            return ""
        secondary = self.env["account.journal"]
        if config._fields.get("bl_enable_secondary_invoice_journal_mode") and config._fields.get(
            "bl_secondary_invoice_journal_id"
        ):
            if config.bl_enable_secondary_invoice_journal_mode:
                secondary = config.bl_secondary_invoice_journal_id
        if secondary and secondary != journal:
            # Con el modo de diario alternativo ninguno de los dos es electrónico. El principal puede ser de
            # presupuestos a propósito: se nombran los dos para que se revise el que corresponde.
            return _(
                "Esta caja factura con los diarios «%(journal)s» y «%(secondary)s», y ninguno es electrónico: las "
                "facturas salen sin CAE. Se puede vender igual; avisale al administrador para que revise la "
                "configuración de la caja.",
                journal=journal.name,
                secondary=secondary.name,
            )
        return _(
            "Esta caja factura con el diario «%(journal)s», que no es electrónico: las facturas salen sin CAE. Se puede "
            "vender igual; avisale al administrador para que revise la configuración de la caja.",
            journal=journal.name,
        )

    def bl_afip_check_pos_number(self):
        """Llamada de la caja después de abrir: ¿su punto de venta está habilitado en ARCA para pedir CAE?

        Devuelve el texto del aviso, o "" si figura bien o no se puede saber (ARCA no responde, homologación sin lista,
        modo de prueba). La lista de ARCA se guarda y se vuelve a pedir pasado un día.
        """
        self.ensure_one()
        journal = self._bl_afip_journal().sudo()
        pos_number = journal.l10n_ar_afip_pos_number
        if journal.afip_ws != "wsfe" or not pos_number:
            return ""
        status_model = self.env["bl.afip.status"].sudo()
        if not status_model._get_param("pos_warn_config", True):
            return ""
        if status_model._bl_test_block_active():
            return ""
        # Solo se lee: la apertura no escribe la fila de estado. Si todavía no existe, la crea otro camino.
        env_type = self.env["res.company"]._get_environment_type()
        row = status_model.search(status_model._status_domain(journal.company_id.id, "wsfe", env_type), limit=1)
        entries = self._bl_pos_numbers(row, journal)
        if not entries:
            return ""
        entry = entries.get(pos_number)
        if not entry:
            reason = _("no figura en ARCA")
        elif entry["blocked"]:
            reason = _("está bloqueado en ARCA")
        elif entry["removed"]:
            reason = _("está dado de baja en ARCA")
        elif entry["emission"].upper().startswith("CAEA"):
            reason = _("está dado de alta en ARCA para CAEA, no para CAE")
        else:
            return ""
        return _(
            "El punto de venta %(pos)s del diario «%(journal)s» %(reason)s: ARCA va a rechazar las facturas electrónicas. "
            "Se puede vender igual; avisale al administrador.",
            pos="%05d" % pos_number,
            journal=journal.name,
            reason=reason,
        )

    def _bl_pos_numbers(self, row, journal):
        """{número: {emission, blocked, removed}} según ARCA, guardado un día en la fila de estado."""
        fresh = row and row.bl_pos_numbers_at and row.bl_pos_numbers_at > fields.Datetime.now() - POS_LIST_TTL
        if fresh:
            raw = row.bl_pos_numbers
        else:
            started = time.monotonic()
            try:
                ws = journal.company_id.get_connection("wsfe").connect()
                lines = journal.wsfe_pyafipws_point_of_sales(ws)
            except Exception as error:  # noqa: BLE001 - es solo un aviso: sin respuesta, la caja sigue sin él
                _logger.warning("bl_afip_status_pos: ARCA no informó los puntos de venta de %s: %s", journal.company_id.name, error)
                self._bl_note_pos_numbers_failure(journal.company_id, error, time.monotonic() - started)
                return {}
            raw = json.dumps(lines if isinstance(lines, list) else [])
            self._bl_save_pos_numbers(journal.company_id, raw)
        try:
            lines = json.loads(raw or "[]")
        except ValueError:
            lines = []
        entries = {}
        for line in lines:
            # pyafipws: «Nro EmisionTipo:X Bloqueado:S/N FchBaja:...» con el separador pedido (wsfev1.py ParamGetPtosVenta)
            parts = str(line).split(" ") if "|" not in str(line) else str(line).split("|")
            values = dict(part.split(":", 1) for part in parts[1:] if ":" in part)
            try:
                number = int(parts[0])
            except (TypeError, ValueError):
                continue
            removed = (values.get("FchBaja") or "").strip().upper()
            entries[number] = {
                "emission": (values.get("EmisionTipo") or "").strip(),
                "blocked": (values.get("Bloqueado") or "").strip().upper() == "S",
                "removed": bool(removed) and removed not in ("NULL", "NONE"),
            }
        return entries

    def _bl_save_pos_numbers(self, company, raw):
        """Guarda la lista de ARCA en la fila de estado por una conexión aparte. Nunca lanza.

        La apertura de la caja no escribe la fila: si está tomada, o si la creó otra operación que todavía no
        confirmó, no se la espera y la lista no se guarda (es un recuerdo de un día; la próxima apertura la vuelve
        a pedir). Misma precaución que el registro aislado de fallas (bl_afip_status.py, _bl_isolated_row_free).
        """
        caller = self.env["bl.afip.status"].sudo()
        try:
            with bl_separate_env(self.env, lock_timeout=POS_LIST_LOCK_TIMEOUT) as env:
                status = env["bl.afip.status"]
                env_type = env["res.company"]._get_environment_type()
                if not status._bl_isolated_row_free(caller, company.id, "wsfe", env_type):
                    return False
                row = status.search(status._status_domain(company.id, "wsfe", env_type), limit=1)
                if not row:
                    return False
                row.write({"bl_pos_numbers": raw, "bl_pos_numbers_at": fields.Datetime.now()})
            return True
        except Exception:  # noqa: BLE001 - es un recuerdo: sin guardarlo, la caja sigue igual
            _logger.warning(
                "bl_afip_status_pos: no se pudo guardar la lista de puntos de venta de %s", company.name, exc_info=True
            )
            return False

    def _bl_note_pos_numbers_failure(self, company, error, response_time):
        """Deja en el registro de consultas la de puntos de venta que falló al abrir la caja. Nunca lanza."""
        try:
            info = classify_afip_error(error)
            self.env["bl.afip.arca.event"]._bl_note({
                "company_id": company.id,
                "afip_ws": "wsfe",
                "env_type": self.env["res.company"]._get_environment_type(),
                "operation": "pos_numbers",
                "source": "caja",
                "result": "fallo",
                "error_type": info.get("error_type"),
                "error_summary": info.get("summary"),
                "http_status": info.get("http_status"),
                "response_time": response_time,
            })
        except Exception:  # noqa: BLE001 - el registro nunca corta la apertura
            _logger.warning("bl_afip_status_pos: no se pudo registrar la falla de puntos de venta", exc_info=True)
