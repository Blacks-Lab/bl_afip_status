# Copyright 2026 Ernesto Bernis - BlackLabs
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
# Si ARCA no contestó la lista de puntos de venta, Ajustes no se la vuelve a pedir antes de este tiempo: la
# pantalla no se queda esperando a ARCA cada vez que se abre.
POS_LIST_RETRY = timedelta(minutes=10)


class PosConfig(models.Model):
    _inherit = "pos.config"

    def _bl_afip_journal(self):
        """Diario electrónico con el que factura la caja.

        Normalmente el diario de facturas de la caja. Con el modo de diario alternativo (otro módulo de la casa) el
        principal puede no ser electrónico y el electrónico es el segundo: MEDIDO el 16/12 en una caja de prueba, que
        factura por el segundo diario; en otra base, las 4 cajas facturan por el principal.
        """
        self.ensure_one()
        journal = self.invoice_journal_id
        if journal.afip_ws:
            return journal
        if self._fields.get("bl_enable_secondary_invoice_journal_mode") and self._fields.get(
            "bl_secondary_invoice_journal_id"
        ):
            secondary = self.bl_secondary_invoice_journal_id
            if self.bl_enable_secondary_invoice_journal_mode and secondary.afip_ws:
                return secondary
        return journal

    # ------------------------------------------------------------------ caja mal configurada
    def _bl_config_warning(self):
        """Advertencia de configuración de la caja, para Ajustes: `(texto, diarios a revisar)`.

        Sin texto si la caja está bien o no se puede saber. Nunca se muestra en la caja: es para el administrador.
        Dos motivos, que no se dan juntos: el diario con el que factura no es electrónico y la empresa sí factura
        electrónico (MEDIDO en producción: tres cajas facturaron con el diario preimpreso hasta el 15/12), o su punto
        de venta no está habilitado en ARCA. El primero no consulta a ARCA; el segundo usa la lista guardada.
        """
        self.ensure_one()
        nothing = ("", self.env["account.journal"])
        journal = self._bl_afip_journal()
        if not journal:
            return nothing
        if journal.afip_ws:
            text = self._bl_pos_number_warning(journal)
            return (text, journal) if text else nothing
        electronic_systems = list(self.env["account.journal"]._get_type_mapping())
        has_electronic = self.env["account.journal"].sudo().search_count(
            [("company_id", "=", self.company_id.id), ("type", "=", "sale"),
             ("l10n_ar_afip_pos_system", "in", electronic_systems)],
            limit=1,
        )
        if not has_electronic:
            return nothing
        secondary = self.env["account.journal"]
        if self._fields.get("bl_enable_secondary_invoice_journal_mode") and self._fields.get(
            "bl_secondary_invoice_journal_id"
        ):
            if self.bl_enable_secondary_invoice_journal_mode:
                secondary = self.bl_secondary_invoice_journal_id
        if secondary and secondary != journal:
            # Con el modo de diario alternativo ninguno de los dos es electrónico. El principal puede ser de
            # presupuestos a propósito: se nombran los dos para que se revise el que corresponde.
            return (
                _(
                    "Esta caja factura con los diarios «%(journal)s» y «%(secondary)s», y ninguno es electrónico: las "
                    "facturas salen sin CAE. Se puede vender igual.",
                    journal=journal.name,
                    secondary=secondary.name,
                ),
                journal | secondary,
            )
        return (
            _(
                "Esta caja factura con el diario «%(journal)s», que no es electrónico: las facturas salen sin CAE. "
                "Se puede vender igual.",
                journal=journal.name,
            ),
            journal,
        )

    # Aviso descartado: se guarda el texto en un parámetro del sistema por caja, no en la caja (escribirla cambiaría su
    # fecha de modificación, y con ella qué caja abre Ajustes por defecto). El aviso vuelve solo si cambia el problema
    # (otro diario, otro motivo): un texto distinto no coincide con el descartado.
    def _bl_warning_dismissed_key(self):
        return "bl_afip_status.pos_warning_dismissed.%s" % self.id

    def _bl_warning_dismissed(self, text):
        self.ensure_one()
        params = self.env["ir.config_parameter"].sudo()
        return bool(text) and params.get_param(self._bl_warning_dismissed_key()) == text

    def _bl_warning_dismiss(self, text):
        self.ensure_one()
        self.env["ir.config_parameter"].sudo().set_param(self._bl_warning_dismissed_key(), text or False)

    def _bl_pos_number_warning(self, journal):
        """Texto si el punto de venta del diario no sirve para pedir CAE según ARCA, o "" si figura bien o no se sabe.

        No se sabe si ARCA no responde, si la homologación no tiene lista o si es modo de prueba. La lista de ARCA se
        guarda y se vuelve a pedir pasado un día.
        """
        journal = journal.sudo()
        pos_number = journal.l10n_ar_afip_pos_number
        if journal.afip_ws != "wsfe" or not pos_number:
            return ""
        status_model = self.env["bl.afip.status"].sudo()
        if status_model._bl_test_block_active():
            return ""
        # Solo se lee: Ajustes no escribe la fila de estado. Si todavía no existe, la crea otro camino.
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
            "El punto de venta %(pos)s del diario «%(journal)s» %(reason)s: ARCA va a rechazar las facturas "
            "electrónicas. Se puede vender igual.",
            pos="%05d" % pos_number,
            journal=journal.name,
            reason=reason,
        )

    def _bl_pos_numbers(self, row, journal):
        """{número: {emission, blocked, removed}} según ARCA, guardado un día en la fila de estado."""
        fresh = row and row.bl_pos_numbers_at and row.bl_pos_numbers_at > fields.Datetime.now() - POS_LIST_TTL
        if fresh or (row and row.bl_pos_numbers and self._bl_pos_numbers_failed_lately(journal.company_id)):
            # Lista vigente, o vencida pero ARCA falló hace poco: se usa la que hay y no se la vuelve a pedir ahora.
            raw = row.bl_pos_numbers
        elif self._bl_pos_numbers_failed_lately(journal.company_id):
            return {}
        else:
            started = time.monotonic()
            try:
                ws = journal.company_id.get_connection("wsfe").connect()
                lines = journal.wsfe_pyafipws_point_of_sales(ws)
            except Exception as error:  # noqa: BLE001 - es solo un aviso: sin respuesta, Ajustes sigue sin él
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

    def _bl_pos_numbers_failed_lately(self, company):
        """¿ARCA no contestó la lista de puntos de venta hace menos de `POS_LIST_RETRY`? Lo dice la bitácora de consultas."""
        return bool(
            self.env["bl.afip.arca.event"].sudo().search_count(
                [
                    ("company_id", "=", company.id),
                    ("operation", "=", "pos_numbers"),
                    ("result", "=", "fallo"),
                    ("at", ">", fields.Datetime.now() - POS_LIST_RETRY),
                ],
                limit=1,
            )
        )

    def _bl_save_pos_numbers(self, company, raw):
        """Guarda la lista de ARCA en la fila de estado por una conexión aparte. Nunca lanza.

        Ajustes no escribe la fila: si está tomada, o si la creó otra operación que todavía no confirmó, no se la
        espera y la lista no se guarda (es un recuerdo de un día; la próxima vez se vuelve a pedir). Misma precaución
        que el registro aislado de fallas (bl_afip_status.py, _bl_isolated_row_free).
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
        except Exception:  # noqa: BLE001 - es un recuerdo: sin guardarlo, Ajustes sigue igual
            _logger.warning(
                "bl_afip_status_pos: no se pudo guardar la lista de puntos de venta de %s", company.name, exc_info=True
            )
            return False

    def _bl_note_pos_numbers_failure(self, company, error, response_time):
        """Deja en el registro de consultas la de puntos de venta que falló. Nunca lanza."""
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
        except Exception:  # noqa: BLE001 - el registro nunca corta Ajustes
            _logger.warning("bl_afip_status_pos: no se pudo registrar la falla de puntos de venta", exc_info=True)
