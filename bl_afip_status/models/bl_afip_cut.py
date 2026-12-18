"""Cortes de ARCA y ratos lentos, armados a partir de la bitácora de consultas.

Un corte empieza con la primera consulta que falla y termina con la primera que vuelve a responder. Un rato lento son
respuestas correctas que tardan más que el umbral: ARCA sigue facturando.
"""
import logging
import os
import re
from datetime import datetime, timedelta

import pytz
from dateutil.relativedelta import relativedelta

from odoo import api, fields, models

from .afip_error import CONFIG_CUT_TYPES, CUT_TYPES
from .bl_afip_arca_event import CLOSED_BY_OPERATION, ENV_TYPE_SELECTION, ERROR_TYPE_SELECTION
from .bl_afip_cursor import bl_separate_env, bl_try_advisory_lock
from .bl_afip_cut_log import bl_cut_file_dir, bl_cut_file_log_lines, bl_cut_file_path, bl_cut_file_write
from .bl_afip_format import bl_ar_number, bl_company_tz, bl_duration, bl_local, bl_money

_logger = logging.getLogger(__name__)

# Tope de espera de un bloqueo al armar los cortes: nunca demora a quien consultó a ARCA más que esto.
FOLD_LOCK_TIMEOUT = "2s"
# Fallas que abren un corte (las de configuración lo marcan aparte).
OPENING_TYPES = CUT_TYPES + CONFIG_CUT_TYPES
# Respuestas correctas que cierran un corte, y cómo queda anotado el cierre.
CLOSED_BY = CLOSED_BY_OPERATION
# Vueltas del armado: si mientras ordena llegan consultas nuevas de la misma clave, las ordena también.
FOLD_ROUNDS = 5
DEFAULT_TZ = "America/Argentina/Buenos_Aires"
# Cómo volvió, para la cabecera de la ficha («Volvió con …»).
CLOSED_LABEL = {"factura": "una factura autorizada", "control": "un control del servicio", "corte": "un corte de ARCA"}
# Las líneas del log de un corte: su franja, más lo que tardó su peor consulta antes (el pedido empieza antes de que se
# guarde la consulta) y este margen a cada lado.
LOG_MARGIN_SECONDS = 2
# Cuánto se guarda: cortes, ratos lentos, acciones de la cola, incidentes y archivos, 3 meses; las
# consultas que no quedaron en un corte, 30 días (las que toma el umbral de lento).
RETENTION = relativedelta(months=3)
LOOSE_EVENT_RETENTION = timedelta(days=30)


class BlAfipCut(models.Model):
    _name = "bl.afip.cut"
    _description = "Corte de ARCA"
    _order = "started_at desc, id desc"
    _rec_name = "started_at"

    company_id = fields.Many2one("res.company", string="Empresa", required=True, index=True)
    afip_ws = fields.Char(string="Servicio", required=True)
    env_type = fields.Selection(ENV_TYPE_SELECTION, string="Ambiente", required=True, default="production")
    kind = fields.Selection([("corte", "Corte"), ("lento", "Lento")], string="Tipo", required=True, default="corte")
    is_config = fields.Boolean(string="Falla de configuración", default=False)
    test_mode = fields.Boolean(string="Simulación", default=False)
    started_at = fields.Datetime(string="Inicio", required=True)
    ended_at = fields.Datetime(string="Fin")
    duration_seconds = fields.Integer(string="Duración (s)")
    closed_by = fields.Selection(
        [("factura", "Volvió con una factura"), ("control", "Volvió con un control"), ("corte", "Siguió un corte")],
        string="Cómo terminó",
    )
    query_count = fields.Integer(string="Consultas", default=0)
    worst_response_time = fields.Float(string="Peor tiempo (s)", digits=(10, 3))
    type_changes = fields.Text(string="Cambios de tipo")
    log_lines = fields.Text(string="Líneas del log")
    file_path = fields.Char(string="Archivo")
    file_failed = fields.Boolean(string="Faltan consultas en el archivo", default=False)
    live_log = fields.Text(string="Líneas del log hasta ahora", compute="_compute_live_log")
    event_ids = fields.One2many("bl.afip.arca.event", "cut_id", string="Consultas registradas")

    def init(self):
        super().init()
        # Un solo corte (o rato lento) abierto por empresa, servicio y ambiente: dos procesos que pliegan a la vez no
        # pueden abrir dos. Las simulaciones tienen su propio lugar y nunca tocan uno real. Odoo 18 no arma índices
        # únicos parciales (odoo/tools/sql.py: create_unique_index no acepta WHERE).
        for name, condition in (
            ("bl_afip_cut_one_open_real", "NOT test_mode"),
            ("bl_afip_cut_one_open_test", "test_mode"),
        ):
            self.env.cr.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {self._table} (company_id, afip_ws, env_type, kind) "
                f"WHERE ended_at IS NULL AND {condition}"
            )

    # ------------------------------------------------------------------ armado de cortes (plegado)
    @api.model
    def _bl_fold_lock_text(self, company_id, afip_ws, env_type, test_mode):
        return "bl_afip_cut.fold:%s:%s:%s:%s" % (company_id, afip_ws, env_type, int(bool(test_mode)))

    @api.model
    def _bl_key_domain(self, key):
        company_id, afip_ws, env_type, test_mode = key
        return [
            ("company_id", "=", company_id),
            ("afip_ws", "=", afip_ws),
            ("env_type", "=", env_type),
            ("test_mode", "=", bool(test_mode)),
        ]

    @api.model
    def _bl_fold_safe(self, company_id, afip_ws, env_type, test_mode=False):
        """Ordena en cortes lo pendiente de una clave, en una conexión propia. Nunca lanza."""
        try:
            with bl_separate_env(self.env, lock_timeout=FOLD_LOCK_TIMEOUT, read_committed=True) as env:
                return env[self._name]._bl_fold(company_id, afip_ws, env_type, test_mode)
        except Exception:
            _logger.warning("bl_afip_status: no se pudieron ordenar las consultas a ARCA en cortes", exc_info=True)
            return False

    @api.model
    def _bl_end_simulation(self, stale=False):
        """Cierra los cortes de prueba abiertos al terminar una simulación del modo de prueba. Nunca lanza.

        Después de la simulación ninguna consulta de prueba vuelve a cerrarlos: quedarían abiertos para siempre. Primero
        se ordena lo pendiente de la simulación y después se cierran a la hora en que terminó, «Volvió con un control»
        (al levantarla se consulta a ARCA de verdad).

        `stale`: cierra los que quedaron abiertos sin simulación en curso, cada uno a la hora de su última consulta. Al
        levantarla, otra caja que todavía la ve activa (el fin se confirma después de este cierre) puede anotar una
        falla simulada que abre un corte nuevo. MEDIDO el 17/12 en el banco: quedaba abierto y la simulación siguiente
        se le sumaba.
        """
        try:
            with bl_separate_env(self.env, lock_timeout=FOLD_LOCK_TIMEOUT, read_committed=True) as env:
                Cut, Event = env[self._name], env["bl.afip.arca.event"]
                open_domain = [("test_mode", "=", True), ("ended_at", "=", False)]
                keys = {(cut.company_id.id, cut.afip_ws, cut.env_type) for cut in Cut.search(open_domain)}
                for company, afip_ws, env_type in Event._read_group(
                    [("folded", "=", False), ("test_mode", "=", True)], ["company_id", "afip_ws", "env_type"]
                ):
                    keys.add((company.id, afip_ws, env_type))
                for company_id, afip_ws, env_type in keys:
                    Cut._bl_fold(company_id, afip_ws, env_type, True)
                now = fields.Datetime.now()
                for cut in Cut.search(open_domain):
                    at = now
                    if stale:
                        last = Event.search([("cut_id", "=", cut.id)], order="at desc, id desc", limit=1)
                        at = last.at or cut.started_at
                    Cut._bl_close(cut, None, closed_by="control", at=max(at, cut.started_at))
        except Exception:
            _logger.warning("bl_afip_status: no se pudieron cerrar los cortes de la simulación", exc_info=True)

    @api.model
    def _bl_fold(self, company_id, afip_ws, env_type, test_mode=False):
        """Ordena en cortes las consultas sin plegar de una clave. False si otro proceso la está ordenando.

        Corre con el bloqueo consultivo de la clave: dos procesos nunca ordenan la misma a la vez, y el que llega
        segundo no espera. Lo suyo lo ordena el que tiene el bloqueo (vuelve a buscar antes de soltarlo) o la
        consulta siguiente.
        """
        key = (company_id, afip_ws, env_type, bool(test_mode))
        if not bl_try_advisory_lock(self.env.cr, self._bl_fold_lock_text(*key)):
            return False
        Event = self.env["bl.afip.arca.event"]
        for _round in range(FOLD_ROUNDS):
            events = Event.search(self._bl_key_domain(key) + [("folded", "=", False)], order="at, id")
            if not events:
                break
            for event in events:
                cut = self._bl_fold_event(event, key)
                event.write({"folded": True, "cut_id": cut.id or event.cut_id.id})
            self.env.flush_all()
        return True

    def _bl_open_cut(self, key):
        return self.search(self._bl_key_domain(key) + [("kind", "=", "corte"), ("ended_at", "=", False)], limit=1)

    def _bl_open_slow(self, key):
        return self.search(self._bl_key_domain(key) + [("kind", "=", "lento"), ("ended_at", "=", False)], limit=1)

    def _bl_fold_event(self, event, key):
        """Pliega una consulta. Devuelve el corte en el que queda (vacío si no queda en ninguno)."""
        if event.result == "fallo" and event.error_type in OPENING_TYPES:
            return self._bl_fold_failure(event, key)
        open_cut = self._bl_open_cut(key)
        if not open_cut and event.result == "ok" and event.operation in CLOSED_BY:
            # Sin corte, una factura o un control dicen si ARCA está lenta.
            return self._bl_fold_slow(event, key)
        if not open_cut or event.at < open_cut.started_at:
            # Sin corte, o una respuesta de antes de que empezara (llegó tarde): no abre ni cierra nada.
            return self.browse()
        if event.result == "ok" and event.operation in CLOSED_BY:
            if open_cut.is_config and event.operation != "cae":
                # Falla de configuración (certificado, autenticación): un control prueba que ARCA contesta, no que el
                # certificado sirva. La cierra la primera factura autorizada. MEDIDO el 17/12 en el banco: un control
                # de 0,1 s cerraba a los 12 s un corte por autenticación, y la factura siguiente abría otro.
                return self.browse()
            if not self._bl_close(open_cut, event):
                return self.browse()
        # El último número y los rechazos no cierran: se suman al detalle del corte.
        open_cut._bl_add_event(event)
        return open_cut

    def _bl_fold_slow(self, event, key):
        """Rato lento: ARCA factura, pero tarda más que el umbral de ese tipo de consulta.

        Lo abre la primera respuesta que pasa el umbral, lo siguen las que también lo pasan y lo cierra la primera por
        debajo, que queda como su última consulta. Un rechazo o un último número no abren ni cierran.
        """
        slow = self._bl_open_slow(key)
        if slow and event.at < slow.started_at:
            # Llegó tarde, de antes de que empezara.
            return self.browse()
        threshold = self.env["bl.afip.slow.threshold"]._bl_slow_threshold(key[1], key[2], event.operation)
        if (event.response_time or 0.0) > threshold:
            if not slow:
                return self._bl_open(event, key, kind="lento")
            slow._bl_add_event(event)
            return slow
        if slow and self._bl_close(slow, event):
            slow._bl_add_event(event)
            return slow
        return self.browse()

    def _bl_fold_failure(self, event, key):
        Event = self.env["bl.afip.arca.event"]
        slow = self._bl_open_slow(key)
        if slow and slow.started_at <= event.at:
            # El rato lento termina donde empieza el corte.
            self._bl_close(slow, event, closed_by="corte")
        domain = self._bl_key_domain(key) + [("kind", "=", "corte")]
        # Un corte que ya cubre la hora del fallo: abierto que empezó antes, o cerrado que lo abarca.
        cover = self.search(
            domain + [("started_at", "<=", event.at), "|", ("ended_at", "=", False), ("ended_at", ">=", event.at)],
            order="started_at desc, id desc",
            limit=1,
        )
        if cover:
            cover._bl_add_event(event)
            return cover
        # Fallo que se confirmó tarde: la primera respuesta correcta posterior dice hasta cuándo duró. Si es de
        # configuración, solo una factura autorizada dice que se arregló.
        closers = ["cae"] if event.error_type in CONFIG_CUT_TYPES else list(CLOSED_BY)
        ok = Event.search(
            self._bl_key_domain(key)
            + [
                ("result", "=", "ok"),
                ("operation", "in", closers),
                "|", ("at", ">", event.at), "&", ("at", "=", event.at), ("id", ">", event.id),
            ],
            order="at, id",
            limit=1,
        )
        open_cut = self._bl_open_cut(key)
        if open_cut and (not ok or ok.at >= open_cut.started_at):
            # El corte abierto empezó después y nada respondió en el medio: empezó con este fallo.
            open_cut._bl_add_event(event)
            return open_cut
        if ok:
            if ok.cut_id.kind == "corte":
                # Esa respuesta cerró un corte: empezó con este fallo.
                ok.cut_id._bl_add_event(event)
                return ok.cut_id
            cut = self.create({
                "company_id": key[0],
                "afip_ws": key[1],
                "env_type": key[2],
                "test_mode": key[3],
                "kind": "corte",
                "started_at": event.at,
                "ended_at": ok.at,
                "duration_seconds": int((ok.at - event.at).total_seconds()),
                "closed_by": CLOSED_BY[ok.operation],
                "file_path": self._bl_file_path_for(event.at, key[3]),
            })
            cut._bl_file_later("ABRE")
            cut._bl_file_later("CIERRA")
            cut._bl_add_event(event)
            if not ok.cut_id:
                cut._bl_add_event(ok)
                ok.cut_id = cut
            return cut
        return self._bl_open(event, key)

    def _bl_open(self, event, key, kind="corte"):
        """Abre el corte (o el rato lento) de la clave. Si otro ya lo abrió, suma la consulta a ese."""
        company_id, afip_ws, env_type, test_mode = key
        self.env.flush_all()
        # Falla de configuración: el fallo que abre el corte es de certificado, clave, CUIT o permisos.
        is_config = kind == "corte" and event.result == "fallo" and event.error_type in CONFIG_CUT_TYPES
        # SQL a propósito (decidido en el diseño): el ORM no tiene INSERT … ON CONFLICT. Si ya hay un
        # corte abierto de la clave, el índice único parcial descarta este sin excepción ni ERROR en el log; con
        # `create` quedaría la operación abortada y un «bad query» en el log por cada choque.
        self.env.cr.execute(
            """
            INSERT INTO bl_afip_cut (company_id, afip_ws, env_type, kind, is_config, test_mode, started_at, query_count,
                                     file_failed, file_path, create_uid, write_uid, create_date, write_date)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 0, false, %s, %s, %s,
                    now() at time zone 'UTC', now() at time zone 'UTC')
            ON CONFLICT DO NOTHING
            RETURNING id
            """,
            (company_id, afip_ws, env_type, kind, is_config, bool(test_mode), event.at,
             self._bl_file_path_for(event.at, test_mode), self.env.uid, self.env.uid),
            log_exceptions=False,
        )
        row = self.env.cr.fetchone()
        cut = self.browse(row[0]) if row else (self._bl_open_cut(key) if kind == "corte" else self._bl_open_slow(key))
        if row:
            cut._bl_file_later("ABRE")
        if cut:
            cut._bl_add_event(event)
        return cut

    def _bl_close(self, cut, event, closed_by=None, at=None):
        """Cierra el corte (o el rato lento) con esta consulta. True si lo cerró esta vuelta.

        Por omisión cierra a la hora de la consulta y según su operación; un rato lento que sigue con un corte se cierra
        con `closed_by = "corte"`. El fin de una simulación cierra sin consulta, a la hora `at`.

        Un rato lento dura lo que se vio lento: termina en su última respuesta lenta, y la que lo cierra (la primera normal
        o el fallo de un corte) queda anotada como su cierre. Decidido el 17/12: un rato del sábado a la noche que cerraba
        la primera consulta del lunes quedaba de 35 h.
        """
        closed_by = closed_by or CLOSED_BY[event.operation]
        at = at or event.at
        self.env.flush_all()
        if cut.kind == "lento":
            at = cut._bl_last_event_at() or at
        # SQL a propósito (decidido en el diseño): solo cierra si sigue abierto, así un corte se cierra
        # una sola vez aunque dos procesos lleguen juntos, sin excepción ni ERROR en el log.
        self.env.cr.execute(
            """
            UPDATE bl_afip_cut
               SET ended_at = %s, duration_seconds = %s, closed_by = %s, write_uid = %s,
                   write_date = now() at time zone 'UTC'
             WHERE id = %s AND ended_at IS NULL
            """,
            (at, max(0, int((at - cut.started_at).total_seconds())), closed_by, self.env.uid, cut.id),
            log_exceptions=False,
        )
        closed = self.env.cr.rowcount == 1
        cut.invalidate_recordset(["ended_at", "duration_seconds", "closed_by", "write_uid", "write_date"])
        if closed:
            cut._bl_file_later("CIERRA")
        return closed

    def _bl_last_event_at(self):
        """Hora de la última consulta que quedó en el corte (o en el rato lento); False si todavía no tiene ninguna."""
        self.ensure_one()
        last = self.env["bl.afip.arca.event"].search([("cut_id", "=", self.id)], order="at desc, id desc", limit=1)
        return last.at

    def _bl_file_path_for(self, started_at, test_mode):
        """Ruta del archivo aparte donde empieza un corte (el mes de su inicio). Las simulaciones no van al archivo."""
        return False if test_mode else bl_cut_file_path(self.env.cr.dbname, started_at)

    def _bl_file_later(self, kind):
        """Anota `ABRE` o `CIERRA` en el archivo aparte cuando se confirme el plegado que lo hizo.

        Se escribe solo si esta transacción se confirma: si el plegado se deshace, el siguiente lo vuelve a hacer y la
        línea queda una sola vez. Las simulaciones no se escriben.
        """
        self.ensure_one()
        if self.test_mode:
            return
        env, cut_id = self.env, self.id
        self.env.cr.postcommit.add(lambda: env[self._name]._bl_file_cut_line(cut_id, kind))

    @api.model
    def _bl_file_cut_line(self, cut_id, kind):
        """Escribe `ABRE` o `CIERRA` de un corte ya confirmado. Al cerrar copia al corte las líneas del log de su
        franja, para que queden en la base aunque falte el archivo. Nunca lanza."""
        # Lectura confirmada: si otro plegado está escribiendo el mismo corte, se espera a que termine en vez de chocar
        # (con lectura repetible, MEDIDO el 17/12: «could not serialize access» y el corte sin sus líneas del log).
        try:
            with bl_separate_env(self.env, read_committed=True) as env:
                cut = env[self._name].browse(cut_id).exists()
                if not cut:
                    return
                dbname = env.cr.dbname
                vals = {}
                if not cut.file_path:
                    vals["file_path"] = bl_cut_file_path(dbname, cut.started_at)
                if kind == "ABRE":
                    detail = "%s · id %d" % (cut.kind_label, cut.id)
                else:
                    detail = "id %d · %s · %d consultas · volvió con %s" % (
                        cut.id, bl_duration(cut.duration_seconds), cut.query_count,
                        CLOSED_LABEL.get(cut.closed_by, "—"))
                if not bl_cut_file_write(dbname, [(kind, detail, cut.company_id.id, cut.afip_ws, cut.env_type)]):
                    vals["file_failed"] = True
                if kind == "CIERRA":
                    vals["log_lines"] = cut._bl_read_log_lines() or False
                if vals:
                    env.cr.execute("SET LOCAL lock_timeout = %s", (FOLD_LOCK_TIMEOUT,))
                    cut.write(vals)
        except Exception:
            _logger.warning("bl_afip_status: no se pudo anotar el corte de ARCA en el archivo aparte", exc_info=True)

    def _bl_read_log_lines(self):
        """Las líneas `LOG` del archivo aparte en la franja del corte, en hora local y enmascaradas."""
        self.ensure_one()
        before = timedelta(seconds=(self.worst_response_time or 0.0) + LOG_MARGIN_SECONDS)
        end = self.ended_at or fields.Datetime.now()
        return bl_cut_file_log_lines(self.env.cr.dbname, self.started_at - before,
                                     end + timedelta(seconds=LOG_MARGIN_SECONDS), bl_company_tz(self.company_id))

    @api.depends("started_at", "ended_at", "test_mode")
    def _compute_live_log(self):
        """Un corte abierto lee las líneas del archivo al mirarlo; uno cerrado ya las tiene copiadas."""
        for cut in self:
            cut.live_log = cut._bl_read_log_lines() if cut.started_at and not cut.ended_at else False

    def _bl_add_event(self, event):
        """Suma una consulta al corte: cantidad, peor tiempo, inicio y cambios de tipo de falla."""
        self.ensure_one()
        vals = {"query_count": self.query_count + 1}
        if event.response_time and event.response_time > (self.worst_response_time or 0.0):
            vals["worst_response_time"] = event.response_time
        if event.at < self.started_at:
            vals["started_at"] = event.at
            if self.ended_at:
                vals["duration_seconds"] = int((self.ended_at - event.at).total_seconds())
        if event.result == "fallo":
            changes = self._bl_type_changes_with(event)
            if changes != self.type_changes:
                vals["type_changes"] = changes
        if event.file_failed and not self.file_failed:
            vals["file_failed"] = True
        self.write(vals)

    def _bl_type_changes_with(self, event):
        """Cadena «10:42 no responde → 10:51 sin red» del corte, con este fallo."""
        Event = self.env["bl.afip.arca.event"]
        domain = [("cut_id", "=", self.id), ("result", "=", "fallo"), ("id", "!=", event.id)]
        last = Event.search(domain, order="at desc, id desc", limit=1)
        if not last:
            return self._bl_type_step(event)
        if (event.at, event.id) > (last.at, last.id):
            if event.error_type == last.error_type:
                return self.type_changes or self._bl_type_step(last)
            return "%s → %s" % (self.type_changes or self._bl_type_step(last), self._bl_type_step(event))
        # Un fallo que llegó tarde: la cadena se rehace en orden.
        steps, previous = [], None
        for item in (Event.search(domain) | event).sorted(lambda e: (e.at, e.id)):
            if item.error_type != previous:
                steps.append(self._bl_type_step(item))
                previous = item.error_type
        return " → ".join(steps)

    def _bl_type_step(self, event):
        tz_name = self.company_id.partner_id.tz or DEFAULT_TZ
        try:
            tz = pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            tz = pytz.timezone(DEFAULT_TZ)
        local = pytz.utc.localize(event.at).astimezone(tz)
        label = dict(ERROR_TYPE_SELECTION).get(event.error_type) or event.error_type or ""
        if label[:2] != label[:2].upper():
            # «No responde» → «no responde»; «ARCA da error» queda igual.
            label = label[:1].lower() + label[1:]
        return "%s %s" % (local.strftime("%H:%M"), label)

    # ------------------------------------------------------------------ pantalla de cortes (calculado, solo lectura)
    # Sale de lo ya guardado: no escribe nada en la venta, la factura ni la caja.
    kind_label = fields.Char(string="Tipo de corte", compute="_compute_labels")
    title_label = fields.Char(string="Título", compute="_compute_labels")
    ws_label = fields.Char(string="Servicio ARCA", compute="_compute_labels")
    started_label = fields.Char(string="Desde", compute="_compute_labels")
    ended_label = fields.Char(string="Hasta", compute="_compute_labels")
    duration_label = fields.Char(string="Duró", compute="_compute_labels")
    queries_label = fields.Char(string="Consultas a ARCA", compute="_compute_labels")
    state_label = fields.Char(string="Estado", compute="_compute_labels")
    closed_label = fields.Char(string="Volvió con", compute="_compute_labels")
    event_head_ids = fields.Many2many("bl.afip.arca.event", string="Primeras consultas", compute="_compute_events_head")
    events_more_label = fields.Char(string="Más consultas", compute="_compute_events_head")

    has_pos = fields.Boolean(string="Tiene caja", compute="_compute_sales")
    sales_count = fields.Integer(string="Ventas cobradas", compute="_compute_sales")
    sales_amount = fields.Float(string="Importe cobrado (número)", compute="_compute_sales")
    sales_invoiced = fields.Integer(string="Ventas con factura", compute="_compute_sales")
    sales_uninvoiced = fields.Integer(string="Ventas sin factura", compute="_compute_sales")
    invoices_count = fields.Integer(string="Facturas de cliente", compute="_compute_sales")
    invoices_amount = fields.Float(string="Importe facturado (número)", compute="_compute_sales")
    invoices_authorized = fields.Integer(string="Facturas autorizadas", compute="_compute_sales")
    invoices_unauthorized = fields.Integer(string="Facturas sin autorizar", compute="_compute_sales")
    sales_label = fields.Char(string="Ventas en la franja", compute="_compute_sales")
    sales_amount_label = fields.Char(string="Importe cobrado", compute="_compute_sales")
    invoices_amount_label = fields.Char(string="Importe facturado", compute="_compute_sales")

    queue_action_ids = fields.Many2many("bl.afip.queue.action", string="Qué hizo la cola", compute="_compute_queue")
    queue_note = fields.Char(string="Aviso de la cola", compute="_compute_queue")

    def _bl_window(self):
        """Franja del corte: de la primera falla a la vuelta (o a ahora, si sigue abierto)."""
        self.ensure_one()
        return self.started_at, self.ended_at or fields.Datetime.now()

    def _bl_has_pos(self):
        """¿La empresa cobra con caja? Sin caja no hay cola ni ventas de caja: solo facturas."""
        self.ensure_one()
        if "pos.config" not in self.env:
            return False
        return bool(self.env["pos.config"].sudo().with_context(active_test=False).search_count(
            [("company_id", "=", self.company_id.id)], limit=1))

    def _bl_arca_journal_ids(self):
        """Ids de los diarios de la empresa del corte que piden CAE a ARCA."""
        self.ensure_one()
        journals = self.env["account.journal"].sudo().with_context(active_test=False).search(
            [("company_id", "=", self.company_id.id)])
        return set(journals.filtered("afip_ws").ids)

    @api.model
    def _bl_order_journal(self, order):
        """Diario de la factura de una venta de caja: el de su factura o, si todavía la espera, el que va a usar."""
        if order.account_move:
            return order.account_move.journal_id
        if hasattr(order, "_bl_afip_journal"):
            # La misma regla con la que el complemento de caja decide el diario (modo de diario alternativo).
            return order._bl_afip_journal()
        return order.config_id.invoice_journal_id

    @api.model
    def _bl_with_cae_at(self, moves, at):
        """Las facturas de `moves` que ya tenían su CAE de ARCA a la hora `at`.

        La hora es la que guardó la custodia cuando ARCA autorizó el comprobante; una factura con CAE sin custodia
        (anterior a ella) cuenta desde que se creó.
        """
        moves = moves.filtered(lambda move: move.state == "posted" and move.afip_auth_code)
        if not moves:
            return moves
        self.env["bl.afip.cae.custody"].flush_model(["move_id_int", "state", "authorized_at"])
        self.env.cr.execute(
            """
            SELECT move_id_int, MIN(date_trunc('second', authorized_at)) FROM bl_afip_cae_custody
             WHERE move_id_int = ANY(%s) AND state = 'applied' AND authorized_at IS NOT NULL
             GROUP BY move_id_int
            """,
            [moves.ids],
        )
        authorized = dict(self.env.cr.fetchall())
        # Al segundo, como guarda Odoo la hora del corte: la factura que lo cierra tiene su CAE en ese mismo segundo.
        # MEDIDO el 17/12 en el banco: el corte cerraba a las 13:04:37 y la custodia decía 13:04:37,02.
        return moves.filtered(lambda move: (authorized.get(move.id) or move.create_date.replace(microsecond=0)) <= at)

    @api.depends("kind", "is_config", "test_mode", "afip_ws", "started_at", "ended_at", "duration_seconds",
                 "query_count", "worst_response_time", "closed_by")
    def _compute_labels(self):
        services = {"wsfe": "Facturación (wsfe)", "wsaa": "Autenticación (wsaa)"}
        now = fields.Datetime.now()
        for cut in self:
            if cut.test_mode:
                cut.kind_label = "Prueba"
            elif cut.kind == "lento":
                cut.kind_label = "Lento"
            elif cut.is_config:
                cut.kind_label = "Falla de configuración"
            else:
                cut.kind_label = "Corte de ARCA"
            cut.ws_label = services.get(cut.afip_ws, cut.afip_ws or "")
            cut.started_label = bl_local(cut.company_id, cut.started_at)
            cut.ended_label = bl_local(cut.company_id, cut.ended_at) or "—"
            if cut.ended_at:
                cut.duration_label = bl_duration(cut.duration_seconds)
            elif cut.started_at:
                # Un rato lento abierto dura lo visto lento (hasta su última respuesta lenta), no hasta ahora.
                until = now
                if cut.kind == "lento" and cut.id:
                    until = cut._bl_last_event_at() or cut.started_at
                cut.duration_label = bl_duration((until - cut.started_at).total_seconds())
            else:
                cut.duration_label = False
            if cut.kind == "lento":
                cut.queries_label = "%d · la peor %s s" % (cut.query_count, bl_ar_number(cut.worst_response_time, 1))
            else:
                cut.queries_label = str(cut.query_count)
            cut.state_label = "Cerrado" if cut.ended_at else "Abierto"
            cut.closed_label = CLOSED_LABEL.get(cut.closed_by, "") if cut.ended_at else "sigue abierto"
            env_label = dict(ENV_TYPE_SELECTION).get(cut.env_type, cut.env_type or "")
            cut.title_label = "%s · %s · %s" % (cut.kind_label, cut.ws_label, env_label.lower())

    @api.depends("kind", "is_config", "test_mode", "started_at")
    def _compute_display_name(self):
        for cut in self:
            cut.display_name = "%s · %s" % (cut.kind_label, bl_local(cut.company_id, cut.started_at) or "")

    @api.depends("event_ids")
    def _compute_events_head(self):
        shown = 6
        for cut in self:
            events = cut.event_ids.sorted(lambda e: (e.at, e.id))
            cut.event_head_ids = events[:shown]
            rest = events[shown:]
            if rest:
                cut.events_more_label = "… y %d consultas más entre las %s y las %s." % (
                    len(rest), bl_local(cut.company_id, rest[0].at, "%H:%M"), bl_local(cut.company_id, rest[-1].at, "%H:%M"))
            else:
                cut.events_more_label = False

    @api.depends("company_id", "started_at", "ended_at", "kind")
    def _compute_sales(self):
        Move = self.env["account.move"].sudo()
        authorized_field = "afip_auth_code" in Move._fields
        for cut in self:
            values = dict.fromkeys(("sales_count", "sales_invoiced", "sales_uninvoiced", "invoices_count",
                                    "invoices_authorized", "invoices_unauthorized"), 0)
            values.update(sales_amount=0.0, invoices_amount=0.0, has_pos=False)
            if cut.started_at and cut.company_id:
                start, end = cut._bl_window()
                # Solo lo que sale por un diario que pide CAE a ARCA: lo de los demás (como «Varias») queda fuera del
                # resumen. Y «con factura» es lo que tenía su CAE cuando terminó el corte (o ahora, si sigue abierto):
                # lo que la cola facturó después queda «sin factura» y el número no cambia. Decidido el 17/12.
                arca = cut._bl_arca_journal_ids()
                values["has_pos"] = cut._bl_has_pos()
                if values["has_pos"]:
                    orders = self.env["pos.order"].sudo().search(
                        [("company_id", "=", cut.company_id.id), ("date_order", ">=", start), ("date_order", "<=", end),
                         ("state", "in", ("paid", "done", "invoiced"))])
                    orders = orders.filtered(lambda order: cut._bl_order_journal(order).id in arca)
                    with_cae = set(cut._bl_with_cae_at(orders.account_move, end).ids)
                    invoiced = sum(1 for order in orders if order.account_move.id in with_cae)
                    values.update(sales_count=len(orders), sales_amount=sum(orders.mapped("amount_total")),
                                  sales_invoiced=invoiced, sales_uninvoiced=len(orders) - invoiced)
                # Facturas de cliente de la franja; con caja, las de la caja ya están en «con factura».
                move_domain = [("company_id", "=", cut.company_id.id), ("create_date", ">=", start),
                               ("create_date", "<=", end), ("move_type", "in", ("out_invoice", "out_refund")),
                               ("state", "!=", "cancel"), ("journal_id", "in", list(arca))]
                if values["has_pos"] and "pos_order_ids" in Move._fields:
                    move_domain.append(("pos_order_ids", "=", False))
                moves = Move.search(move_domain)
                authorized = len(cut._bl_with_cae_at(moves, end)) if authorized_field else 0
                values.update(invoices_count=len(moves), invoices_amount=sum(moves.mapped("amount_total_signed")),
                              invoices_authorized=authorized, invoices_unauthorized=len(moves) - authorized)
            cut.update(values)
            cut.sales_amount_label = bl_money(values["sales_amount"])
            cut.invoices_amount_label = bl_money(values["invoices_amount"])
            if cut.kind == "lento":
                cut.sales_label = "—"
            elif values["has_pos"]:
                cut.sales_label = "%d · %s" % (values["sales_count"], bl_money(values["sales_amount"])) \
                    if values["sales_count"] else "—"
            else:
                cut.sales_label = "%d · %s" % (values["invoices_count"], bl_money(values["invoices_amount"])) \
                    if values["invoices_count"] else "—"

    @api.depends("company_id", "started_at", "ended_at")
    def _compute_queue(self):
        Action = self.env["bl.afip.queue.action"].sudo()
        mode = self.env["ir.config_parameter"].sudo().get_param("bl_afip_status.pos_down_mode") or "block"
        for cut in self:
            actions = Action.browse()
            if cut.started_at and cut.company_id:
                start, end = cut._bl_window()
                actions = Action.search([("company_id", "=", cut.company_id.id), ("at", ">=", start), ("at", "<=", end)])
                # Lo que la cola terminó de hacer con esas mismas ventas después de la vuelta (se vacía sola).
                orders = set(actions.mapped("pos_order_id_int")) - {0}
                if orders and cut.ended_at:
                    actions |= Action.search([("company_id", "=", cut.company_id.id), ("at", ">", end),
                                              ("pos_order_id_int", "in", list(orders))])
            cut.queue_action_ids = actions.sorted(lambda a: (a.at, a.id))
            if not (cut.company_id and cut._bl_has_pos()):
                cut.queue_note = "Este cliente no tiene caja: no hay cola."
            elif not actions and mode != "queue":
                cut.queue_note = ("Esta caja está en modo «frenar»: con ARCA caído no cobra sin factura, así que la cola "
                                  "no actuó en este corte.")
            elif not actions:
                cut.queue_note = "La cola no tuvo nada que hacer en este corte."
            else:
                cut.queue_note = False

    @api.model
    def bl_action_open_cuts(self):
        """Abre la lista de cortes con lo pendiente ya armado.

        Las consultas que todavía no se ordenaron en un corte (por ejemplo, si quien consultó no pudo tomar el turno
        del armado) se ordenan acá, cada clave por su conexión aparte. La lista se lee en la petición siguiente, que
        ya ve lo armado."""
        Event = self.env["bl.afip.arca.event"].sudo()
        keys = Event._read_group([("folded", "=", False)], ["company_id", "afip_ws", "env_type", "test_mode"])
        for company, afip_ws, env_type, test_mode in keys:
            self._bl_fold_safe(company.id, afip_ws, env_type, test_mode)
        action = self.env["ir.actions.actions"]._for_xml_id("bl_afip_status.action_bl_afip_cut")
        return action

    # ------------------------------------------------------------------ limpieza diaria
    # Cada cosa en su propio método: la limpieza de Odoo los corre en orden de nombre, confirma después de cada uno y,
    # si uno falla, lo deja en el log y vuelve atrás solo ese (odoo/addons/base/models/ir_autovacuum.py:33-42).

    @api.model
    def _bl_retention_limit(self):
        return fields.Datetime.now() - RETENTION

    @api.autovacuum
    def _bl_gc_0_stale_simulation(self):
        """Cierra los cortes de prueba que quedaron abiertos sin una simulación en curso."""
        if not self.env["bl.afip.status"].sudo()._bl_test_block_active():
            self._bl_end_simulation(stale=True)

    @api.autovacuum
    def _bl_gc_1_fold_pending(self):
        """Ordena en cortes las consultas que quedaron pendientes: ninguna se borra sin haber pasado por su corte."""
        Event = self.env["bl.afip.arca.event"].sudo()
        keys = Event._read_group([("folded", "=", False)], ["company_id", "afip_ws", "env_type", "test_mode"])
        for company, afip_ws, env_type, test_mode in keys:
            self._bl_fold_safe(company.id, afip_ws, env_type, test_mode)

    @api.autovacuum
    def _bl_gc_2_cuts(self):
        """Borra los cortes y los ratos lentos que terminaron hace más de 3 meses, con sus consultas. Un abierto queda."""
        old = self.sudo().search([("ended_at", "!=", False), ("ended_at", "<", self._bl_retention_limit())])
        if old:
            _logger.info("bl_afip_status: limpieza diaria, %d cortes de más de 3 meses", len(old))
            old.unlink()

    @api.autovacuum
    def _bl_gc_3_loose_events(self):
        """Borra las consultas sin corte de más de 30 días (ya ordenadas: una pendiente nunca se borra)."""
        limit = fields.Datetime.now() - LOOSE_EVENT_RETENTION
        old = self.env["bl.afip.arca.event"].sudo().search(
            [("cut_id", "=", False), ("folded", "=", True), ("at", "<", limit)]
        )
        if old:
            _logger.info("bl_afip_status: limpieza diaria, %d consultas sin corte de más de 30 días", len(old))
            old.unlink()

    @api.autovacuum
    def _bl_gc_4_queue_actions(self):
        """Borra lo que anotó la cola de la caja hace más de 3 meses."""
        old = self.env["bl.afip.queue.action"].sudo().search([("at", "<", self._bl_retention_limit())])
        if old:
            _logger.info("bl_afip_status: limpieza diaria, %d acciones de la cola de más de 3 meses", len(old))
            old.unlink()

    @api.autovacuum
    def _bl_gc_5_incidents(self):
        """Borra los incidentes de más de 3 meses."""
        old = self.env["bl.afip.incident"].sudo().search([("create_date", "<", self._bl_retention_limit())])
        if old:
            _logger.info("bl_afip_status: limpieza diaria, %d incidentes de más de 3 meses", len(old))
            old.unlink()

    @api.autovacuum
    def _bl_gc_6_files(self):
        """Borra los archivos aparte de esta base de más de 3 meses, contados por el mes del nombre: un archivo se va
        cuando su mes entero quedó afuera de los 3 meses. Los de otras bases que comparten la carpeta no se tocan."""
        folder = bl_cut_file_dir()
        if not os.path.isdir(folder):
            return
        pattern = re.compile(r"^bl_afip_cortes-%s-(\d{4})-(\d{2})\.log$" % re.escape(self.env.cr.dbname))
        limit = self._bl_retention_limit()
        for name in sorted(os.listdir(folder)):
            match = pattern.match(name)
            if not match:
                continue
            try:
                month_end = datetime(int(match.group(1)), int(match.group(2)), 1) + relativedelta(months=1)
            except ValueError:
                continue
            if month_end > limit:
                continue
            path = os.path.join(folder, name)
            try:
                os.remove(path)
                _logger.info("bl_afip_status: limpieza diaria, archivo aparte de más de 3 meses borrado: %s", name)
            except OSError as error:
                _logger.warning("bl_afip_status: no se pudo borrar el archivo aparte %s: %s", path, error)
