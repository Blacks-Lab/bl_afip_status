# Copyright 2026 Ernesto Bernis - BlackLabs
"""Facturas en espera de la caja.

Con ARCA caído y la caja en «cobrar y dejar la factura en espera» (o si la cajera eligió «Cobrar y facturar después»),
la venta queda cobrada y su factura en espera, sin número ni CAE. Cuando el estado guardado vuelve a operativo, una
tarea las factura solas con el camino de Odoo (`_generate_pos_order_invoice`), que aplica los pagos y, con la sesión
cerrada, hace la reversa del cierre. El pedido del CAE pasa por la custodia del módulo: una venta nunca queda con dos CAE.
"""
import logging
import re
import time

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.bl_afip_status.models.account_move import CONCURRENCY_ERRORS
from odoo.addons.bl_afip_status.models.bl_afip_cursor import BlAfipRetry

_logger = logging.getLogger(__name__)

# Los maneja solo el servidor: la caja manda todos los campos de la venta y no los pisa.
QUEUE_FIELDS = (
    "bl_invoice_pending",
    "bl_invoice_queue_state",
    "bl_invoice_attempts",
    "bl_invoice_last_result",
    "bl_invoice_queued_at",
    "bl_invoice_entered_at",
    "bl_invoice_waits_for_id",
)
# Fallas del servicio o de su configuración (certificado, conexión segura, permisos): no son de la factura, así que
# la venta vuelve a esperar en lugar de quedar «Con error». Un rechazo con motivo queda como «unknown».
SERVICE_PROBLEM_TYPES = ("tls", "auth", "config", "soap_fault")
# Una vuelta de la tarea no pasa de 4 minutos: la siguiente sigue donde quedó.
RUN_SECONDS = 240


class PosOrder(models.Model):
    _inherit = "pos.order"

    bl_invoice_later = fields.Boolean(
        string="Facturar después",
        copy=False,
        help="La cajera eligió «Cobrar y facturar después» con ARCA caído.",
    )
    bl_invoice_pending = fields.Boolean(string="Factura en espera", index=True, copy=False, readonly=True)
    bl_invoice_queue_state = fields.Selection(
        [
            ("waiting", "En espera"),
            ("processing", "Saliendo"),
            ("done", "Salió"),
            ("error", "Con error"),
            ("cancelled", "Sacada de la cola"),
        ],
        string="Estado de la factura en espera",
        copy=False,
        readonly=True,
    )
    bl_invoice_attempts = fields.Integer(string="Intentos", copy=False, readonly=True)
    bl_invoice_last_result = fields.Char(string="Último resultado", copy=False, readonly=True)
    bl_invoice_queued_at = fields.Datetime(string="Cobrada", copy=False, readonly=True)
    # Hora en que la venta entró a la cola: una caja sin conexión la manda más tarde que el cobro.
    bl_invoice_entered_at = fields.Datetime(string="Entró a la cola", copy=False, readonly=True)
    bl_invoice_waits_for_id = fields.Many2one(
        "pos.order",
        string="Espera a la factura de",
        copy=False,
        readonly=True,
        index="btree_not_null",
    )

    # ------------------------------------------------------------------ entrada desde la caja
    @api.model
    def _process_order(self, order, existing_order):
        for name in QUEUE_FIELDS:
            order.pop(name, None)
        return super()._process_order(order, existing_order)

    def _process_saved_order(self, draft):
        # La marca dice que la factura la pide la caja al cobrar: solo ahí la venta puede quedar en espera.
        return super(PosOrder, self.with_context(bl_pos_sync=True))._process_saved_order(draft)

    def _generate_pos_order_invoice(self):
        if self.env.context.get("bl_queue_run"):
            return super()._generate_pos_order_invoice()
        waiting = self.browse()
        for order in self:
            reason = order._bl_queue_reason()
            if reason:
                order._bl_queue_enter(reason)
                waiting |= order
        rest = self - waiting
        if not rest:
            return {}
        result = super(PosOrder, rest)._generate_pos_order_invoice()
        # Factura hecha a mano (botón Factura de la orden) de una venta que estaba en la cola.
        rest.filtered(lambda order: order.bl_invoice_pending and order.account_move)._bl_queue_done()
        return result

    def _bl_queue_original(self):
        """La venta original de esta devolución, si todavía espera su factura."""
        self.ensure_one()
        originals = self.lines.refunded_orderline_id.order_id
        return originals.filtered(lambda order: order.bl_invoice_pending and not order.account_move)[:1]

    def _bl_afip_journal(self):
        """Diario por el que sale la factura de esta venta.

        Con el modo de diario alternativo (otro módulo de la casa) cada venta elige el suyo: la que se cobró en el modo
        alternativo factura por el segundo diario y el resto por el principal, que puede no ser electrónico. Es la
        misma regla con la que ese módulo arma la factura. MEDIDO el 16/12 en una caja de prueba: 600 ventas por el
        segundo diario (electrónico) y 245 por el principal (presupuesto, sin ARCA).
        """
        self.ensure_one()
        config = self.config_id
        if (
            "bl_use_alternate_einvoice_mode" in self._fields
            and "bl_enable_secondary_invoice_journal_mode" in config._fields
            and config.bl_enable_secondary_invoice_journal_mode
            and self.bl_use_alternate_einvoice_mode
            and config.bl_secondary_invoice_journal_id
        ):
            return config.bl_secondary_invoice_journal_id
        return config.invoice_journal_id

    def _bl_queue_reason(self):
        """Por qué la factura de esta venta queda en espera en lugar de pedirse ahora; False si sale ahora."""
        self.ensure_one()
        if self.account_move:
            return False
        journal = self._bl_afip_journal()
        if not journal.afip_ws:
            return False
        # La devolución de una venta en espera sale después de la factura de su original, como nota de crédito
        # (D4 = A, D5): sin la factura original la nota no tiene a qué asociarse.
        original = self._bl_queue_original()
        if original:
            if not self.env.context.get("bl_pos_sync"):
                raise UserError(_(
                    "La venta %(venta)s todavía no tiene factura: primero sale su factura y después esta nota de crédito.",
                    venta=original.name,
                ))
            return "original"
        if self.bl_invoice_pending or not self.env.context.get("bl_pos_sync"):
            return False
        if self.bl_invoice_later:
            return "later"
        status = self.env["bl.afip.status"]
        if status._get_param("pos_down_mode", "block") == "queue" and self._bl_service_state(journal) == "down":
            return "down"
        return False

    def _bl_queue_enter(self, reason):
        self.ensure_one()
        vals = {
            "bl_invoice_pending": True,
            "bl_invoice_queue_state": "waiting",
            "bl_invoice_queued_at": self.date_order or fields.Datetime.now(),
            "bl_invoice_entered_at": fields.Datetime.now(),
            "bl_invoice_last_result": _("todavía no se probó"),
        }
        if reason == "original":
            original = self._bl_queue_original()
            vals["bl_invoice_waits_for_id"] = original.id
            vals["bl_invoice_last_result"] = _("Espera a la factura de %s", original.name)
        self.write(vals)
        _logger.info("bl_afip_status_pos: %s queda con la factura en espera (%s)", self.name, reason)
        detail = {
            "later": _("Se cobró con la factura en espera"),
            "down": _("ARCA caído: se cobró y la factura queda en espera"),
        }.get(reason, vals["bl_invoice_last_result"])
        self._bl_queue_log("entro", detail)

    def _bl_queue_log(self, action, detail=None, count=1):
        """Anota lo que hizo la cola con esta venta (para el registro de cortes de ARCA).

        Se guarda por conexión aparte y recién cuando se confirma la operación de la venta: si se vuelve atrás no queda
        nada, y anotar nunca demora ni corta a la venta ni a la tarea de la cola."""
        try:
            self.ensure_one()
            vals = {
                "company_id": self.company_id.id,
                "at": fields.Datetime.now(),
                "action": action,
                "pos_order_id_int": self.id,
                "order_ref": self.name,
                "amount": self.amount_total,
                "count": count,
                "detail": detail or False,
            }
            actions = self.env["bl.afip.queue.action"].sudo()
            self.env.cr.postcommit.add(lambda: actions._bl_record(vals))
        except Exception:
            _logger.warning("bl_afip_status_pos: no se pudo anotar lo que hizo la cola", exc_info=True)

    def _bl_queue_freno(self, reason):
        """La venta probó y ARCA no respondió: la cola frena las demás ventas de ese servicio hasta la vuelta siguiente."""
        try:
            waiting = self._bl_queue_waiting_count()
        except Exception:
            waiting = 0
        self._bl_queue_log("freno", _("%(motivo)s: la cola frena hasta la vuelta siguiente · %(n)d en espera",
                                      motivo=reason, n=waiting), count=waiting)

    def _bl_queue_waiting_count(self):
        """Ventas de la empresa que esperan su factura en la cola."""
        self.ensure_one()
        return self.search_count([
            ("company_id", "=", self.company_id.id),
            ("bl_invoice_pending", "=", True),
            ("bl_invoice_queue_state", "in", ("waiting", "processing")),
        ])

    def _bl_service_row(self, journal):
        """Fila de estado guardada del servicio del diario. No consulta a ARCA."""
        status = self.env["bl.afip.status"].sudo()
        env_type = self.env["res.company"]._get_environment_type()
        return status.search(status._status_domain(journal.company_id.id, journal.afip_ws, env_type), limit=1)

    def _bl_service_state(self, journal):
        # Con una simulación del modo de prueba se ve caído sin tocar la fila.
        row = self._bl_service_row(journal)
        return row._bl_effective_state() if row else False

    # ------------------------------------------------------------------ salidas
    def _bl_queue_done(self):
        for order in self:
            move = order.account_move
            cae = move.afip_auth_code if "afip_auth_code" in move._fields else False
            result = _("Salió con CAE %s", cae) if cae else _("Salió")
            order.write({
                "bl_invoice_pending": False,
                "bl_invoice_queue_state": "done",
                "bl_invoice_last_result": result,
            })
            order._bl_queue_log("facturo", result)

    def _bl_queue_exit(self):
        """Si la venta ya no tiene que pedir su factura: (estado, motivo). Si tiene que pedirla: None."""
        self.ensure_one()
        if self.state == "cancel":
            return "cancelled", _("Venta anulada: salió de la cola")
        move = self.account_move
        if not move:
            return None
        if move.state == "cancel":
            return "cancelled", _("Factura cancelada: salió de la cola")
        if move.state == "posted":
            return "done", None
        return "error", self._bl_draft_message(move)

    def _bl_draft_message(self, move):
        """Motivo de una venta cuya factura quedó en borrador. Si tiene CAE lo dice: no se pide otro."""
        if move.afip_auth_code:
            return _(
                "Tiene su CAE %(cae)s, pero la factura quedó en borrador sin terminar: hay que revisarla a mano. "
                "No se pide otro CAE.",
                cae=move.afip_auth_code,
            )
        return _("La factura quedó en borrador: hay que revisarla a mano")

    def _bl_queue_close(self, state, message):
        self.ensure_one()
        if state == "done":
            self._bl_queue_done()
            return
        self.write({
            "bl_invoice_pending": state == "error",
            "bl_invoice_queue_state": state,
            "bl_invoice_last_result": message,
        })
        self._bl_queue_log("error" if state == "error" else "salio", message)

    # ------------------------------------------------------------------ tarea de la cola
    @api.model
    def _bl_cron_process_queue(self):
        status = self.env["bl.afip.status"]
        if not status._get_param("queue_auto", True):
            return
        batch = max(1, status._get_param("queue_batch", 20))
        self._bl_queue_release_stale()
        deadline = time.monotonic() + RUN_SECONDS
        done_by_config = {}
        blocked = set()
        skipped = set()
        while time.monotonic() < deadline:
            orders = self._bl_queue_pick(batch, blocked, skipped)
            if not orders:
                break
            orders.write({"bl_invoice_queue_state": "processing"})
            for config in orders.config_id:
                done_by_config.setdefault(config.id, 0)
            self.env.cr.commit()
            self._bl_queue_notify(done_by_config, finished=False)
            for order_id in orders.ids:
                outcome, key, config_id = self._bl_queue_process_one(order_id, blocked)
                if outcome == "down":
                    # ARCA no responde: las demás ventas de la empresa en ese servicio esperan a la vuelta siguiente.
                    blocked.add(key)
                elif outcome == "retry":
                    # La falla pasajera es de esta venta: solo ella espera a la vuelta siguiente (sin esto la misma
                    # vuelta la vuelve a tomar enseguida y gira hasta el plazo). Frenar la empresa entera dejaba la
                    # cola trabada detrás de la venta más vieja. MEDIDO el 16/12 en el banco.
                    skipped.add(order_id)
                elif outcome == "done":
                    done_by_config[config_id] = done_by_config.get(config_id, 0) + 1
                self.env.cr.commit()
            self._bl_queue_notify(done_by_config, finished=False)
            self.env.cr.commit()
        if done_by_config:
            self._bl_queue_notify(done_by_config, finished=True)
            self.env.cr.commit()

    @api.model
    def _bl_queue_release_stale(self):
        # ir.cron corre una sola vuelta a la vez: una venta «saliendo» al empezar quedó de una vuelta cortada.
        stale = self.search([("bl_invoice_queue_state", "=", "processing")])
        if stale:
            stale.write({"bl_invoice_queue_state": "waiting"})
            self.env.cr.commit()

    @api.model
    def _bl_queue_pick(self, batch, blocked, skipped=()):
        """Las siguientes N ventas que pueden salir, de la más vieja a la más nueva."""
        candidates = self.search(
            [("bl_invoice_pending", "=", True), ("bl_invoice_queue_state", "=", "waiting")],
            order="bl_invoice_queued_at, id",
        )
        picked = self.browse()
        states = {}
        for order in candidates:
            if order.id in skipped:
                continue
            # Una venta anulada sale de la cola aunque ARCA siga caído.
            exit_info = order._bl_queue_exit()
            if exit_info:
                order._bl_queue_close(*exit_info)
                continue
            if order.bl_invoice_waits_for_id.bl_invoice_pending:
                continue
            journal = order._bl_afip_journal()
            key = (journal.company_id.id, journal.afip_ws)
            if key in blocked:
                continue
            # Igual que el freno de Validar: solo «caído» frena sin intentar.
            if journal.afip_ws:
                if key not in states:
                    states[key] = order._bl_service_state(journal)
                if states[key] == "down":
                    continue
            picked |= order
            if len(picked) >= batch:
                break
        return picked

    def _bl_queue_tz(self):
        """La zona horaria que habría tenido la venta en la caja: la del cajero; si no tiene, la de la empresa."""
        self.ensure_one()
        return self.user_id.tz or self.company_id.partner_id.tz or "America/Argentina/Buenos_Aires"

    def _bl_queue_date_behind(self, message):
        """ARCA rechazó la fecha del cobro (10016: anterior a la última autorizada del punto de venta) y hoy es otro día.

        Pasa cuando el corte cruza la medianoche y una venta directa del día nuevo salió antes que la cola. Con la sesión
        cerrada Odoo ya factura con la fecha del día, así que ahí no hay nada que corregir."""
        self.ensure_one()
        if not re.search(r"\b10016\b", message or "") or self.session_id.state == "closed":
            return False
        tz = self._bl_queue_tz()
        cobro = pytz.utc.localize(self.date_order).astimezone(pytz.timezone(tz)).date()
        return cobro < fields.Date.context_today(self.with_context(tz=tz))

    def _prepare_invoice_vals(self):
        vals = super()._prepare_invoice_vals()
        if self.env.context.get("bl_invoice_date_today"):
            # Decisión del dueño (16/12): la factura en espera sale con la fecha del cobro; si ARCA la rechaza por la
            # fecha, se vuelve a pedir una vez con la del día.
            vals["invoice_date"] = fields.Date.context_today(self)
        return vals

    @api.model
    def _bl_queue_process_one(self, order_id, blocked):
        """Pide la factura de una venta, en su propia operación. Devuelve (resultado, servicio, caja)."""
        cr = self.env.cr
        cr.execute(
            "SELECT id FROM pos_order WHERE id = %s AND bl_invoice_queue_state = 'processing' FOR UPDATE SKIP LOCKED",
            [order_id],
        )
        if not cr.fetchone():
            return "skip", None, None
        order = self.browse(order_id)
        order = order.with_company(order.company_id)
        journal = order._bl_afip_journal()
        key = (journal.company_id.id, journal.afip_ws)
        config_id = order.config_id.id
        exit_info = order._bl_queue_exit()
        if exit_info:
            order._bl_queue_close(*exit_info)
            return exit_info[0], key, config_id
        if key in blocked:
            order.write({"bl_invoice_queue_state": "waiting"})
            return "skip", key, config_id
        attempts = order.bl_invoice_attempts + 1
        order.write({"bl_invoice_attempts": attempts})
        try:
            # Con la zona horaria de la caja: la tarea corre sin zona y Odoo fechaba la factura con el día en UTC
            # (point_of_sale, _prepare_invoice_vals). MEDIDO el 16/12 en el banco: entre las 21 y las 24 la factura
            # salía con fecha del día siguiente, y ARCA rechaza (10016) las ventas directas que van después con fecha
            # anterior.
            order.with_context(bl_queue_run=True, tz=order._bl_queue_tz())._generate_pos_order_invoice()
        except Exception as error:  # noqa: BLE001 -- cualquier falla deja la venta cobrada y en la cola
            message = ((str(error) or error.__class__.__name__).strip().splitlines() or [""])[0][:250]
            cr.rollback()
            self.env.invalidate_all()
            order = self.browse(order_id).with_company(self.browse(order_id).company_id)
            vals = {"bl_invoice_attempts": attempts}
            if order.account_move.state == "posted":
                # El CAE quedó guardado y falló algo después (pagos, PDF): no se vuelve a pedir; lo revisa una persona.
                vals.update({
                    "bl_invoice_queue_state": "error",
                    "bl_invoice_last_result": _("Salió con su CAE, pero no se terminó: %s", message),
                })
                order.write(vals)
                _logger.warning("bl_afip_status_pos: %s salió con CAE y falló después: %s", order.name, message)
                order._bl_queue_log("error", vals["bl_invoice_last_result"])
                return "error", key, config_id
            if order.account_move.afip_auth_code:
                # adhoc guarda el CAE antes de confirmar (l10n_ar_afipws_fe, account_move.py:328) y la confirmación
                # falló después: la factura queda en borrador con su CAE. Tampoco se vuelve a pedir. Visto en el banco el
                # 16/12: el número que autorizó ARCA ya existía en Odoo y el motivo mostraba el error de la base.
                vals.update({
                    "bl_invoice_queue_state": "error",
                    "bl_invoice_last_result": order._bl_draft_message(order.account_move),
                })
                order.write(vals)
                _logger.warning("bl_afip_status_pos: %s tiene CAE %s y la factura quedó en borrador: %s",
                                order.name, order.account_move.afip_auth_code, message)
                order._bl_queue_log("error", vals["bl_invoice_last_result"])
                return "error", key, config_id
            if isinstance(error, (BlAfipRetry, *CONCURRENCY_ERRORS)):
                # Pasajera: otro proceso con la misma venta o el mismo número, o un choque al guardar. No se pidió
                # otro CAE, o el que dio ARCA quedó en custodia y la vuelta siguiente lo toma (FR-023, FR-024). Antes
                # quedaba «Con error» y nadie la reintentaba; visto en el banco el 16/12 con un choque: el CAE quedó
                # en custodia y la venta, sin factura.
                vals.update({
                    "bl_invoice_queue_state": "waiting",
                    "bl_invoice_last_result": _("Vuelve a probar sola: %s", message)[:250],
                })
                order.write(vals)
                # Si la falla dejó caído el servicio (ARCA no respondió), frena a las demás como cualquier caída.
                row = order._bl_service_row(journal) if journal.afip_ws else self.env["bl.afip.status"]
                down = bool(row) and row._bl_effective_state() == "down"
                if down:
                    order._bl_queue_freno(_("ARCA no responde"))
                else:
                    order._bl_queue_log("reintento", vals["bl_invoice_last_result"])
                return ("down" if down else "retry"), key, config_id
            # La falla ya quedó registrada en la fila de estado por su conexión aparte: se lee confirmada.
            row = order._bl_service_row(journal) if journal.afip_ws else self.env["bl.afip.status"]
            if row and row._bl_effective_state() == "down":
                vals.update({
                    "bl_invoice_queue_state": "waiting",
                    "bl_invoice_last_result": _("ARCA no responde: vuelve a probar sola"),
                })
                order.write(vals)
                order._bl_queue_freno(_("ARCA no responde"))
                return "down", key, config_id
            if row.state == "error" and row.last_error_type in SERVICE_PROBLEM_TYPES:
                vals.update({
                    "bl_invoice_queue_state": "waiting",
                    # Mismo nombre que la pastilla: «Falla de configuración» o «ARCA responde con error».
                    "bl_invoice_last_result": _("%(estado)s: vuelve a probar sola. %(motivo)s",
                                                estado=row._bl_state_label(), motivo=message)[:250],
                })
                order.write(vals)
                order._bl_queue_freno(vals["bl_invoice_last_result"])
                return "down", key, config_id
            if not self.env.context.get("bl_invoice_date_today") and order._bl_queue_date_behind(message):
                # ARCA no autorizó nada (rechazo): se pide de nuevo, ya, con la fecha del día. Una sola vez.
                order.write(vals)
                _logger.info("bl_afip_status_pos: %s rechazada por la fecha del cobro; sale con la fecha del día: %s",
                             order.name, message)
                return self.with_context(bl_invoice_date_today=True)._bl_queue_process_one(order_id, blocked)
            # Rechazo de ARCA con motivo u otro error de la factura: no se reintenta solo.
            vals.update({"bl_invoice_queue_state": "error", "bl_invoice_last_result": message})
            order.write(vals)
            order._bl_queue_log("error", message)
            _logger.info("bl_afip_status_pos: %s con error en la cola: %s", order.name, message)
            return "error", key, config_id
        order._bl_queue_done()
        return "done", key, config_id

    # ------------------------------------------------------------------ estado para la caja
    @api.model
    def _bl_queue_counts(self, config_id):
        base = [("config_id", "=", config_id), ("bl_invoice_pending", "=", True)]
        return {
            state: self.search_count(base + [("bl_invoice_queue_state", "=", state)])
            for state in ("waiting", "processing", "error")
        }

    @api.model
    def _bl_queue_notify(self, done_by_config, finished):
        for config_id, done in done_by_config.items():
            payload = dict(self._bl_queue_counts(config_id), config_id=config_id, done=done, finished=finished)
            self.env["bus.bus"]._sendone("bl_afip_status", "bl_afip_status/queue", payload)

    @api.model
    def bl_pos_queue_state(self, config_id):
        """Facturas en espera de una caja. La caja lo pide al abrir y cuando llega el aviso de la cola."""
        counts = self._bl_queue_counts(int(config_id))
        counts["running"] = bool(counts["processing"])
        return counts
