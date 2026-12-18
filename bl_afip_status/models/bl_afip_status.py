import logging
import os
import ssl
import subprocess
import time
from datetime import timedelta

import odoo
import requests
from psycopg2 import errors as pg_errors
from requests.adapters import HTTPAdapter
from urllib3 import PoolManager

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import UserError

from .afip_error import (
    AUTH,
    CONFIG,
    CONFIG_CUT_TYPES,
    NETWORK,
    SERVICE_DOWN_TYPES,
    SERVICE_UNAVAILABLE,
    SOAP_FAULT,
    SOAP_PARSE,
    TIMEOUT,
    TLS,
    UNKNOWN,
    classify_afip_error,
)
from .bl_afip_arca_event import DEFAULT_SOURCE, OPERATION_MAP
from .bl_afip_cursor import bl_separate_env, bl_try_advisory_lock

_logger = logging.getLogger(__name__)


# Severidad para agregar el peor estado de todos los servicios.
LEVEL_SEVERITY = {"ok": 0, "loading": 1, "warning": 2, "error": 3, "down": 4}
TEST_BLOCK_PARAM = "bl_afip_status.test_block_until"
TEST_BLOCK_MODE_PARAM = "bl_afip_status.test_block_applied_mode"
# Desde cuándo corre la simulación: la caja muestra «caído desde» con esta hora (la fila no se toca).
TEST_BLOCK_SINCE_PARAM = "bl_afip_status.test_block_since"
BL_AFIP_FIREWALL_SCRIPT = "/usr/local/bin/bl_afip_firewall_block.sh"
# Tope de espera de un bloqueo en el cursor aparte que registra el estado. Si algo lo traba, ese
# registro se pierde (queda en el log) pero el pedido sigue: nunca un proceso colgado 20 minutos.
ISOLATED_LOCK_TIMEOUT = "5s"
# Bloqueo consultivo de la consulta compartida a ARCA: uno solo para toda la base. Lo toman las pastillas,
# «Verificar ahora», el puente de Ventas y la tarea de recuperación; el que no lo consigue usa lo guardado.
SHARED_PROBE_LOCK = "bl_afip_status.shared_probe"


class _CipherAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        context = ssl.create_default_context()
        context.set_ciphers("DEFAULT:@SECLEVEL=1")
        pool_kwargs["ssl_context"] = context
        self.poolmanager = PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)


class BlAfipStatus(models.Model):
    _name = "bl.afip.status"
    _description = "Estado de servicio ARCA"
    _order = "company_id, afip_ws"
    _rec_name = "name"

    name = fields.Char(string="Nombre", compute="_compute_name", store=True)
    company_id = fields.Many2one("res.company", string="Empresa", required=True, ondelete="cascade", index=True)
    afip_ws = fields.Char(string="Servicio", required=True, index=True)
    env_type = fields.Selection(
        [("production", "Producción"), ("homologation", "Homologación")],
        string="Ambiente",
        required=True,
        default="production",
    )
    state = fields.Selection(
        [("ok", "Operativo"), ("down", "Caído"), ("error", "Con error"), ("unknown", "Sin verificar")],
        string="Estado",
        required=True,
        default="unknown",
        index=True,
    )
    endpoint = fields.Char(string="Endpoint")
    last_check = fields.Datetime(string="Última verificación", readonly=True)
    last_ok = fields.Datetime(string="Último OK", readonly=True)
    down_since = fields.Datetime(string="Caído desde", readonly=True)
    consecutive_failures = fields.Integer(string="Fallas seguidas", default=0)
    last_error_type = fields.Selection(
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
        default=UNKNOWN,
    )
    last_error_message = fields.Text(string="Último error", readonly=True)
    last_error_summary = fields.Char(string="Resumen del último error", size=255, readonly=True)
    last_operation = fields.Char(string="Última operación", readonly=True)
    app_server_status = fields.Char(string="Servidor de aplicación", readonly=True)
    db_server_status = fields.Char(string="Servidor de base de datos", readonly=True)
    auth_server_status = fields.Char(string="Servidor de autenticación", readonly=True)
    response_time = fields.Float(string="Tiempo de respuesta (s)", digits=(10, 3), readonly=True)
    # Los incidentes los ve solo el administrador: la ficha del servicio la ven todos los usuarios internos.
    incident_ids = fields.One2many("bl.afip.incident", "status_id", string="Incidentes", groups="base.group_system")
    incident_count = fields.Integer(
        string="Incidentes", compute="_compute_incident_count", groups="base.group_system"
    )

    _sql_constraints = [
        (
            "bl_afip_status_company_ws_env_uniq",
            "unique(company_id, afip_ws, env_type)",
            "Ya existe un estado ARCA para esta compañía, servicio y entorno.",
        )
    ]

    @api.depends("company_id", "afip_ws", "env_type")
    def _compute_name(self):
        for rec in self:
            company = rec.company_id.display_name or "Compañía"
            ws = rec.afip_ws or "-"
            env = "PROD" if rec.env_type == "production" else "HOMO"
            rec.name = f"{company} - {ws} ({env})"

    @api.depends("incident_ids")
    def _compute_incident_count(self):
        grouped = self.env["bl.afip.incident"].read_group(
            [("status_id", "in", self.ids)], ["status_id"], ["status_id"]
        )
        mapped = {item["status_id"][0]: item["status_id_count"] for item in grouped}
        for rec in self:
            rec.incident_count = mapped.get(rec.id, 0)

    @api.model
    def _get_param(self, key, default):
        value = self.env["ir.config_parameter"].sudo().get_param(f"bl_afip_status.{key}")
        # Sin el parámetro guardado, get_param devuelve False (no None): antes ese False llegaba a int() y daba 0,
        # y a los «sí» les daba «no». MEDIDO en producción: success_throttle y slow_threshold_seconds no están
        # guardados y se leían 0 en lugar de 120 y 5.
        if value is None or value is False or value == "":
            return default
        if isinstance(default, bool):
            return str(value).strip().lower() in ("1", "true", "t", "yes", "y", "on")
        if isinstance(default, int):
            try:
                return int(value)
            except Exception:
                return default
        if isinstance(default, float):
            try:
                return float(value)
            except Exception:
                return default
        return value

    @api.model
    def _probe_ttl(self):
        return max(self._get_param("probe_ttl_seconds", 300), 0)

    def _bl_probe_interval(self):
        """Cada cuánto se vuelve a consultar este servicio: más seguido mientras está caído."""
        self.ensure_one()
        if self._bl_effective_state() == "down":
            return max(self._get_param("probe_interval_down_seconds", 60), 10)
        return self._probe_ttl()

    @api.model
    def _bl_due_statuses(self, force=False, companies=None):
        """Filas de estado cuya consulta venció. Con `force` («Verificar ahora»), las de más de
        `verify_reuse_seconds`: una consulta más nueva se reutiliza."""
        domain = []
        if companies:
            company_ids = companies.ids if isinstance(companies, models.BaseModel) else list(companies)
            domain = [("company_id", "in", company_ids)]
        statuses = self.sudo().search(domain)
        due = self.browse()
        if self._bl_test_block_active():
            # Con una simulación en curso no se consulta: toda consulta daría la falla simulada, sin red, y no hay nada
            # que aprender. La caja ve la simulación por `_bl_effective_state`.
            return due, statuses
        now = fields.Datetime.now()
        reuse = max(self._get_param("verify_reuse_seconds", 30), 0)
        for status in statuses:
            limit = reuse if force else status._bl_probe_interval()
            if not status.last_check or (now - status.last_check) >= timedelta(seconds=limit):
                due |= status
        return due, statuses

    @api.model
    def _bl_shared_probe(self, force=False, companies=None):
        """Una sola consulta a ARCA para toda la base.

        Va por una conexión aparte: la operación de quien llama (una venta, una orden, la pastilla) nunca escribe
        la fila de estado. Si otro proceso tiene el bloqueo consultivo, ya está consultando: se usa lo guardado.
        Devuelve True si consultó a ARCA.
        """
        events = []
        probed = False
        try:
            with bl_separate_env(self.env) as env:
                if not bl_try_advisory_lock(env.cr, SHARED_PROBE_LOCK):
                    return False
                probed = env["bl.afip.status"]._bl_probe_locked(force=force, companies=companies, events=events)
        except Exception:
            _logger.exception("bl_afip_status: falló la consulta compartida a ARCA")
            probed = False
        # La bitácora va después de que la fila de estado quedó confirmada, y también si esa escritura falló: la
        # consulta a ARCA se hizo igual.
        if events:
            self.env["bl.afip.arca.event"]._bl_note(events)
        return probed

    @api.model
    def _bl_probe_locked(self, force=False, companies=None, events=None):
        """Parte de `_bl_shared_probe` que corre con el bloqueo tomado, en la conexión aparte.

        En `events` deja una consulta por fila, con el mismo resultado que decide su estado.
        """
        self._ensure_statuses(companies=companies)
        due, _statuses = self._bl_due_statuses(force=force, companies=companies)
        if not due:
            return False
        # Primero todas las consultas HTTP, sin escribir; después todas las escrituras juntas: los bloqueos de
        # fila duran milisegundos y no los segundos que tarda ARCA. Cada dirección se consulta una vez aunque
        # la compartan varias empresas.
        results = {}
        for status in due:
            endpoint = status.endpoint or status._bl_resolve_endpoint(status.afip_ws, status.env_type)
            if endpoint not in results:
                results[endpoint] = status._do_http_probe()
        # Un servicio caído vuelve a «Operativo» con el mismo criterio que la tarea de recuperación: HTTP y FEDummy.
        # MEDIDO el 16/12 en el banco: con solo HTTP, el latido de las pastillas lo levantaba aunque FEDummy dijera que
        # ARCA no estaba bien, y la venta siguiente volvía a fallar.
        dummies = {}
        for status in due:
            endpoint = status.endpoint or status._bl_resolve_endpoint(status.afip_ws, status.env_type)
            if status.state == "down" and status.afip_ws != "wsaa" and results[endpoint].get("ok"):
                dummies[status.id] = status._do_dummy_probe()
        for status in due:
            endpoint = status.endpoint or status._bl_resolve_endpoint(status.afip_ws, status.env_type)
            operation = "FEDummy" if status.id in dummies else "HTTPProbe"
            result = dummies.get(status.id) or results[endpoint]
            if events is not None:
                events.append(status._bl_probe_event(operation, result))
            if result.get("ok"):
                status._apply_success(operation=operation, server_status=result.get("server_status"),
                                      response_time=results[endpoint].get("response_time"))
            else:
                status._apply_failure(result, operation=operation, response_time=results[endpoint].get("response_time"))
        return True

    def _bl_probe_event(self, operation, result, source="sonda"):
        """Consulta de control de una fila, para la bitácora: el tiempo es el de la consulta que decidió."""
        self.ensure_one()
        ok = bool(result.get("ok"))
        return {
            "company_id": self.company_id.id,
            "afip_ws": self.afip_ws,
            "env_type": self.env_type,
            "operation": OPERATION_MAP[operation],
            "source": source,
            "result": "ok" if ok else "fallo",
            "error_type": False if ok else result.get("error_type"),
            "error_summary": False if ok else result.get("summary"),
            "http_status": result.get("http_status"),
            "response_time": result.get("response_time"),
            "test_mode": bool(result.get("test_mode")),
        }

    @api.model
    def _bl_note_consult(self, company_id, afip_ws, operation, result, source=None, info=None, response_time=None,
                         http_status=None, move=None, move_ref=False):
        """Deja en la bitácora una consulta que pasa por `_register_failure` o `_register_success`. Nunca lanza."""
        event_operation = OPERATION_MAP.get(operation)
        if not event_operation or not afip_ws:
            return
        try:
            info = info or {}
            if not source:
                source = DEFAULT_SOURCE.get(operation)
            if not source and move:
                source = move._bl_event_source()
            pos_order_id = False
            if move and "pos_order_ids" in move._fields:
                pos_order_id = move.pos_order_ids[:1].id
            self.env["bl.afip.arca.event"]._bl_note({
                "company_id": company_id,
                "afip_ws": afip_ws,
                "env_type": self.env["res.company"]._get_environment_type(),
                "operation": event_operation,
                "source": source or "factura",
                "result": result,
                "error_type": info.get("error_type") if result == "fallo" else False,
                "error_summary": info.get("summary") if result != "ok" else False,
                "http_status": http_status if http_status not in (None, False) else info.get("http_status"),
                "response_time": response_time,
                "move_id_int": move.id if move else False,
                "move_ref": move_ref,
                "pos_order_id_int": pos_order_id,
                "test_mode": bool(info.get("test_mode")),
            })
        except Exception:
            _logger.warning("bl_afip_status: no se pudo guardar la consulta a ARCA en la bitácora", exc_info=True)

    @api.model
    def _bl_test_block_active(self):
        """True si hay un bloqueo de prueba vigente. Vencido = no bloqueado.

        Con el modo de prueba apagado no hay bloqueo, aunque quede uno guardado: sin el modo de prueba el botón no se ve
        y no habría cómo levantarlo. La tarea de recuperación borra lo que quedó (y quita el firewall si lo había).
        """
        if not self._get_param("test_mode_enabled", False):
            return False
        raw = self.env["ir.config_parameter"].sudo().get_param(TEST_BLOCK_PARAM)
        if not raw:
            return False
        try:
            until = fields.Datetime.from_string(raw)
        except Exception:
            return False
        return bool(until and until > fields.Datetime.now())

    @api.model
    def _bl_test_block_info(self):
        """Datos del bloqueo vigente para el systray y los mensajes."""
        if not self._bl_test_block_active():
            return {}
        params = self.env["ir.config_parameter"].sudo()
        return {
            "active": True,
            "mode": params.get_param("bl_afip_status.test_block_mode", "soft"),
            "until": params.get_param(TEST_BLOCK_PARAM),
        }

    @api.model
    def _bl_test_error(self):
        """Falla simulada, con la misma firma que una caida real de ARCA."""
        info = classify_afip_error(
            RuntimeError("HTTP 503 simulado por el modo de prueba de BlackLabs"),
            response_excerpt="<h1>Service Unavailable</h1> [SIMULADO - modo de prueba BlackLabs]",
            http_status=503,
        )
        info.update(
            {
                "ok": False,
                "response_excerpt": info.get("excerpt"),
                "http_status": "503",
                "response_time": 0.0,
                "test_mode": True,
            }
        )
        return info

    @api.model
    def _http_timeout(self):
        return max(self._get_param("http_timeout", 8), 1)

    @api.model
    def _status_domain(self, company_id, afip_ws, env_type):
        return [("company_id", "=", company_id), ("afip_ws", "=", afip_ws), ("env_type", "=", env_type)]

    @api.model
    def _get_status(self, company_id, afip_ws, env_type=None):
        company = (
            company_id
            if isinstance(company_id, models.BaseModel)
            else self.env["res.company"].browse(int(company_id))
        )
        if not env_type:
            env_type = self.env["res.company"]._get_environment_type()
        status = self.sudo().search(self._status_domain(company.id, afip_ws, env_type), limit=1)
        if status:
            return status
        endpoint = self._bl_resolve_endpoint(afip_ws, env_type)
        return self.sudo().create(
            {
                "company_id": company.id,
                "afip_ws": afip_ws,
                "env_type": env_type,
                "state": "unknown",
                "endpoint": endpoint,
            }
        )

    @api.model
    def _fe_journals(self, companies=None):
        domain = [("type", "=", "sale"), ("l10n_latam_use_documents", "=", True)]
        if companies:
            company_ids = companies.ids if isinstance(companies, models.BaseModel) else companies
            domain.append(("company_id", "in", company_ids))
        journals = self.env["account.journal"].sudo().search(domain)
        return journals.filtered(lambda journal: bool(journal.afip_ws))

    @api.model
    def _ensure_statuses(self, companies=None):
        # _get_status devuelve registros con sudo; el conjunto tiene que ser igual, porque desde la caja el pedido
        # trae solo la empresa de la caja y leer la empresa de un estado de otra daba AccessError.
        statuses = self.sudo().browse()
        for journal in self._fe_journals(companies=companies):
            statuses |= self._get_status(journal.company_id, journal.afip_ws)
        # WSAA autentica a todos los webservices: si se cae no hay token y no
        # se puede facturar aunque WSFE responda. Se monitorea por compania.
        for company in statuses.mapped("company_id"):
            statuses |= self._get_status(company, "wsaa")
        return statuses

    @api.model
    def _bl_resolve_endpoint(self, afip_ws, env_type):
        """WSAA no esta en el mapa de webservices de negocio: su URL sale de
        get_afip_login_url y hay que pedirle el WSDL explicitamente."""
        connection = self.env["afipws.connection"].sudo()
        if afip_ws == "wsaa":
            url = connection.get_afip_login_url(env_type)
            if url and "?" not in url:
                url = "%s?wsdl" % url
            return url
        return connection.get_afip_ws_url(afip_ws, env_type)

    def _do_http_probe(self):
        self.ensure_one()
        if self._bl_test_block_active():
            result = self._bl_test_error()
            result["endpoint"] = self.endpoint or self._bl_resolve_endpoint(self.afip_ws, self.env_type)
            return result

        endpoint = self.endpoint or self._bl_resolve_endpoint(self.afip_ws, self.env_type)
        if not endpoint:
            info = classify_afip_error(UserError("No se pudo determinar el endpoint ARCA"))
            info.update({"ok": False, "response_excerpt": "", "http_status": False, "endpoint": False})
            return info

        session = requests.Session()
        session.mount("https://", _CipherAdapter())

        response_excerpt = ""
        http_status = False
        started = time.monotonic()
        elapsed = 0.0
        try:
            response = session.get(endpoint, timeout=self._http_timeout())
            elapsed = time.monotonic() - started
            http_status = response.status_code
            response_excerpt = (response.text or "")[:2000]
            lower_excerpt = response_excerpt.lower()
            is_xml = lower_excerpt.startswith("<?xml") or "<definitions" in lower_excerpt or "<wsdl:" in lower_excerpt
            if response.status_code == 200 and is_xml:
                return {
                    "ok": True,
                    "response_excerpt": response_excerpt,
                    "http_status": str(response.status_code),
                    "endpoint": endpoint,
                    "response_time": elapsed,
                }
            info = classify_afip_error(
                RuntimeError(f"HTTP {response.status_code} al consultar endpoint ARCA"),
                response_excerpt=response_excerpt,
                http_status=response.status_code,
            )
            info.update(
                {
                    "ok": False,
                    "response_excerpt": response_excerpt,
                    "http_status": str(response.status_code),
                    "endpoint": endpoint,
                    "response_time": elapsed,
                }
            )
            return info
        except Exception as error:
            info = classify_afip_error(error, response_excerpt=response_excerpt, http_status=http_status)
            info.update({"ok": False, "response_excerpt": response_excerpt, "http_status": info.get("http_status"), "endpoint": endpoint, "response_time": time.monotonic() - started})
            return info
        finally:
            session.close()

    def _do_dummy_probe(self):
        """FEDummy con su propio tiempo de respuesta (antes se anotaba el de la consulta HTTP)."""
        self.ensure_one()
        started = time.monotonic()
        result = self._bl_do_dummy_probe()
        result.setdefault("response_time", round(time.monotonic() - started, 3))
        return result

    def _bl_do_dummy_probe(self):
        self.ensure_one()
        if self._bl_test_block_active():
            result = self._bl_test_error()
            result.setdefault(
                "server_status",
                {
                    "app_server_status": "",
                    "db_server_status": "",
                    "auth_server_status": "",
                },
            )
            return result
        if self.afip_ws == "wsaa":
            # WSAA no expone FEDummy: solo se puede validar por HTTP.
            result = self._do_http_probe()
            result.setdefault(
                "server_status",
                {"app_server_status": "", "db_server_status": "", "auth_server_status": ""},
            )
            return result
        try:
            ws = self.company_id.get_connection(self.afip_ws).connect()
            ws.Dummy()
            app = getattr(ws, "AppServerStatus", "")
            db = getattr(ws, "DbServerStatus", "")
            auth = getattr(ws, "AuthServerStatus", "")
            server_status = {
                "app_server_status": app,
                "db_server_status": db,
                "auth_server_status": auth,
            }
            if app == db == auth == "OK":
                return {"ok": True, "server_status": server_status}
            info = classify_afip_error(RuntimeError(f"FEDummy no OK: App={app} Db={db} Auth={auth}"))
            # ARCA contesta que sus servidores no están bien: es una caída, no un error de la factura.
            info.update({"ok": False, "server_status": server_status, "response_excerpt": "", "http_status": False,
                         "error_type": SERVICE_UNAVAILABLE})
            return info
        except Exception as error:
            info = classify_afip_error(error)
            info.update(
                {
                    "ok": False,
                    "server_status": {
                        "app_server_status": "",
                        "db_server_status": "",
                        "auth_server_status": "",
                    },
                    "response_excerpt": "",
                    "http_status": info.get("http_status"),
                }
            )
            return info

    def _apply_failure(
        self,
        info,
        operation=None,
        journal_id=False,
        move_id=False,
        document_type_id=False,
        degraded=False,
        response_time=None,
        move_ref=False,
    ):
        self.ensure_one()
        if move_id and not self.env["account.move"].browse(move_id).exists():
            # Desde la conexión aparte, una factura que todavía no se confirmó (o que se revirtió) no existe:
            # la clave foránea hacía fallar el incidente. MEDIDO: 59 «No se pudo registrar incidente ARCA».
            move_id = False
        now = fields.Datetime.now()
        previous_state = self.state
        new_state = "down" if info.get("error_type") in SERVICE_DOWN_TYPES else "error"

        response_excerpt = info.get("excerpt") or info.get("response_excerpt") or ""
        http_status = info.get("http_status")
        # Sin consulta de evidencia: con ARCA colgado sumaba otra espera completa a la venta. La causa ya
        # viene clasificada de la excepción; la próxima consulta compartida confirma el estado.

        values = {
            "state": new_state,
            "endpoint": self.endpoint or info.get("endpoint") or self.endpoint,
            "last_check": now,
            "last_error_type": info.get("error_type", UNKNOWN),
            "last_error_message": info.get("message") or "",
            "last_error_summary": info.get("summary") or "",
            "last_operation": operation or "",
            "consecutive_failures": (self.consecutive_failures or 0) + 1,
        }
        if response_time is not None:
            values["response_time"] = round(response_time, 3)
        if new_state == "down" and not self.down_since:
            values["down_since"] = now
        if new_state == "error":
            values["down_since"] = False

        incident_values = {
            "status_id": self.id,
            "company_id": self.company_id.id,
            "afip_ws": self.afip_ws,
            "env_type": self.env_type,
            "operation": operation or "",
            "endpoint": self.endpoint,
            "http_status": http_status,
            "error_type": info.get("error_type", UNKNOWN),
            "user_message": info.get("message") or "",
            "error_summary": info.get("summary") or "",
            "response_excerpt": response_excerpt,
            "journal_id": journal_id or False,
            "move_id": move_id or False,
            "move_ref": move_ref or False,
            "document_type_id": document_type_id or False,
            "degraded": degraded,
            "test_mode": bool(info.get("test_mode")),
            "resolved": False,
        }
        if info.get("test_mode"):
            # Simulación del modo de prueba: la fila guarda solo lo real y no se toca. La caja ve la simulación
            # por `_bl_effective_state`; el incidente queda, marcado como prueba, como antes.
            self.env["bl.afip.incident"].create(incident_values)
            return

        self.write(values)
        self.env["bl.afip.incident"].create(incident_values)

        if new_state == "down":
            self._set_cron_active(True)

        if previous_state != new_state:
            self._notify_bus(event="down", downtime=False)

    def _apply_success(self, operation=None, server_status=None, response_time=None):
        self.ensure_one()
        previous_state = self.state
        now = fields.Datetime.now()
        down_since = self.down_since

        values = {
            "state": "ok",
            "last_check": now,
            "last_ok": now,
            "down_since": False,
            "consecutive_failures": 0,
            "last_error_type": UNKNOWN,
            "last_error_message": False,
            "last_error_summary": False,
            "last_operation": operation or "",
        }
        if response_time is not None:
            values["response_time"] = round(response_time, 3)
        if server_status:
            values.update(
                {
                    "app_server_status": server_status.get("app_server_status") or "",
                    "db_server_status": server_status.get("db_server_status") or "",
                    "auth_server_status": server_status.get("auth_server_status") or "",
                }
            )
        self.write(values)

        open_incidents = self.env["bl.afip.incident"].search(
            [("status_id", "=", self.id), ("resolved", "=", False)]
        )
        downtime_seconds = 0
        if down_since:
            downtime_seconds = max(int((now - down_since).total_seconds()), 0)
        for incident in open_incidents:
            incident.write(
                {
                    "resolved": True,
                    "resolved_at": now,
                    "downtime_seconds": downtime_seconds,
                }
            )

        if previous_state in ("down", "error"):
            self._notify_bus(event="recovered", downtime=downtime_seconds)

        if not self.search_count([("state", "=", "down")]):
            self._set_cron_active(False)

    def _probe_http(self, persist=True):
        self.ensure_one()
        result = self._do_http_probe()
        if not persist:
            return result
        if result.get("ok"):
            self._register_success(
                self.company_id,
                self.afip_ws,
                operation="HTTPProbe",
                server_status={
                    "app_server_status": self.app_server_status or "",
                    "db_server_status": self.db_server_status or "",
                    "auth_server_status": self.auth_server_status or "",
                },
                response_time=result.get("response_time"),
                isolated=False,
            )
        else:
            self._register_failure(
                self.company_id,
                self.afip_ws,
                RuntimeError(result.get("summary") or "HTTP probe error"),
                operation="HTTPProbe",
                response_excerpt=result.get("response_excerpt"),
                http_status=result.get("http_status"),
                degraded=False,
                response_time=result.get("response_time"),
                isolated=False,
            )
        return result

    def _probe_dummy(self):
        self.ensure_one()
        result = self._do_dummy_probe()
        if result.get("ok"):
            self._register_success(
                self.company_id,
                self.afip_ws,
                operation="FEDummy",
                server_status=result.get("server_status") or {},
                response_time=result.get("response_time"),
                isolated=False,
            )
        else:
            self._register_failure(
                self.company_id,
                self.afip_ws,
                RuntimeError(result.get("summary") or "FEDummy error"),
                operation="FEDummy",
                response_excerpt=result.get("response_excerpt"),
                http_status=result.get("http_status"),
                degraded=False,
                response_time=result.get("response_time"),
                isolated=False,
            )
        return result

    def probe(self, level="http"):
        if level not in ("http", "dummy"):
            raise UserError(_("Nivel de verificación no soportado: %s") % level)
        results = []
        for status in self:
            if level == "dummy":
                results.append(status._probe_dummy())
            else:
                results.append(status._probe_http(persist=True))
        return results

    @api.model
    def _bl_isolated_row_free(self, caller, company_id, afip_ws, env_type):
        """Dice si el cursor aparte (`self`) puede escribir la fila de estado.

        `caller` es el modelo en el cursor del pedido que registra. La operación de una venta ya no escribe la
        fila (el freno solo lee y la consulta compartida va por su propia conexión): un bloqueo sobre ella es de
        otra conexión aparte que confirma enseguida, y se lo espera hasta ISOLATED_LOCK_TIMEOUT.
        Devuelve False si no se pudo tomar a tiempo, o si la fila la creó el pedido sin confirmarla: tocarla
        desde aquí sería esperar a una transacción que a su vez espera a este cursor. MEDIDO el 2026-12-07 en
        una base nueva: el pedido quedó 20 minutos colgado y el punto de venta pasó a «Funcionalidad limitada».
        """
        domain = self._status_domain(company_id, afip_ws, env_type)
        status = self.search(domain, limit=1)
        if not status:
            # Si el pedido ve una fila que este cursor no ve, la creó él y no la confirmó.
            try:
                return not caller.sudo().search(domain, limit=1)
            except Exception:
                # Transacción del pedido inutilizable: decide el tope de espera del cursor aparte.
                return True
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(
                    "SELECT id FROM bl_afip_status WHERE id = %s FOR UPDATE",
                    (status.id,),
                    log_exceptions=False,
                )
        except pg_errors.LockNotAvailable:
            return False
        return True

    @api.model
    def _register_failure(
        self,
        company,
        afip_ws,
        error,
        operation=False,
        journal=None,
        move=None,
        document_type=None,
        response_excerpt=None,
        http_status=None,
        degraded=False,
        response_time=None,
        isolated=True,
        source=None,
        record_event=True,
    ):
        info = classify_afip_error(error, response_excerpt=response_excerpt, http_status=http_status)
        if self._bl_test_block_active():
            info["test_mode"] = True

        company_id = company.id if isinstance(company, models.BaseModel) else int(company)
        journal_id = journal.id if journal else False
        move_id = move.id if move else False
        move_ref = False
        if move:
            try:
                move_ref = move._bl_sale_key()
                if move.name and move.name != "/":
                    move_ref = "%s %s" % (move_ref, move.name)
            except Exception:
                move_ref = "move:%s" % move.id
        document_type_id = document_type.id if document_type else False
        values = {
            "operation": operation,
            "journal_id": journal_id,
            "move_id": move_id,
            "move_ref": move_ref,
            "document_type_id": document_type_id,
            "degraded": degraded,
            "response_time": response_time,
        }
        # La consulta va a la bitácora antes de tocar la fila de estado: si la fila está tomada, el incidente puede
        # faltar (como en la versión anterior), pero la consulta y el corte quedan.
        if record_event:
            # Una diferencia que detecta la custodia del módulo (`bl_local`) no es una falla de ARCA: queda como rechazo,
            # sin tiempo de respuesta, y no abre corte. MEDIDO el 17/12 en el banco: abría un «Corte de ARCA».
            local = bool(getattr(error, "bl_local", False))
            self._bl_note_consult(company_id, afip_ws, operation, "rechazo" if local else "fallo", source=source,
                                  info=info, response_time=None if local else response_time, http_status=http_status,
                                  move=move, move_ref=move_ref)

        try:
            if isolated:
                with odoo.registry(self.env.cr.dbname).cursor() as cr:
                    cr.execute("SET LOCAL lock_timeout = %s", (ISOLATED_LOCK_TIMEOUT,))
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env_type = env["res.company"]._get_environment_type()
                    isolated_model = env["bl.afip.status"]
                    if isolated_model._bl_isolated_row_free(self, company_id, afip_ws, env_type):
                        status = isolated_model._get_status(company_id, afip_ws, env_type=env_type)
                        status._apply_failure(info, **values)
                    else:
                        # Nunca en la operación del pedido: esa escritura pendiente es la que chocaba con el
                        # registro del CAE. El incidente queda en el log.
                        _logger.warning(
                            "bl_afip_status: fila de estado %s/%s tomada; incidente sin registrar: %s",
                            company_id, afip_ws, info.get("summary"),
                        )
                return info
            env_type = self.env["res.company"]._get_environment_type()
            status = self._get_status(company_id, afip_ws, env_type=env_type)
            status._apply_failure(info, **values)
        except Exception:
            _logger.exception("No se pudo registrar incidente ARCA sin afectar el flujo")

        return info

    @api.model
    def _register_success(
        self,
        company,
        afip_ws,
        operation=False,
        server_status=None,
        response_time=None,
        isolated=True,
        source=None,
        record_event=True,
    ):
        company_id = company.id if isinstance(company, models.BaseModel) else int(company)
        values = {
            "operation": operation,
            "server_status": server_status or {},
            "response_time": response_time,
        }
        # Cada respuesta va a la bitácora, también las que el freno de escrituras no anota en la fila de estado.
        if record_event:
            self._bl_note_consult(company_id, afip_ws, operation, "ok", source=source, response_time=response_time)
        try:
            if isolated:
                with odoo.registry(self.env.cr.dbname).cursor() as cr:
                    cr.execute("SET LOCAL lock_timeout = %s", (ISOLATED_LOCK_TIMEOUT,))
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env_type = env["res.company"]._get_environment_type()
                    isolated_model = env["bl.afip.status"]
                    if isolated_model._bl_isolated_row_free(self, company_id, afip_ws, env_type):
                        status = isolated_model._get_status(company_id, afip_ws, env_type=env_type)
                        now = fields.Datetime.now()
                        throttle_seconds = max(status._get_param("success_throttle", 120), 0)
                        if (
                            status.state == "ok"
                            and status.last_check
                            and throttle_seconds
                            and (now - status.last_check) < timedelta(seconds=throttle_seconds)
                        ):
                            return True
                        status._apply_success(**values)
                        return True
                    _logger.warning(
                        "bl_afip_status: fila de estado %s/%s tomada; respuesta correcta sin registrar",
                        company_id, afip_ws,
                    )
                return False

            env_type = self.env["res.company"]._get_environment_type()
            status = self._get_status(company_id, afip_ws, env_type=env_type)
            now = fields.Datetime.now()
            throttle_seconds = max(status._get_param("success_throttle", 120), 0)
            if (
                status.state == "ok"
                and status.last_check
                and throttle_seconds
                and (now - status.last_check) < timedelta(seconds=throttle_seconds)
            ):
                return True
            status._apply_success(**values)
            return True
        except Exception:
            _logger.exception("No se pudo registrar recuperacion ARCA sin afectar el flujo")
            return False

    @api.model
    def _probe_if_stale(self, companies=None, ttl=None):
        """Consulta vencida, por la consulta compartida (misma firma de antes: la usa el puente de Ventas).

        `ttl=0` pide una consulta ya, como «Verificar ahora». Nada se escribe en la operación de quien llama.
        """
        force = ttl is not None and int(ttl) <= 0
        self._bl_shared_probe(force=force, companies=companies)
        domain = []
        if companies:
            company_ids = companies.ids if isinstance(companies, models.BaseModel) else list(companies)
            domain = [("company_id", "in", company_ids)]
        return self.sudo().search(domain)

    @api.model
    def _precheck_before_invoicing(self, moves):
        """Freno de Validar: solo lee el estado guardado.

        No consulta a ARCA, no crea la fila y no escribe nada en la operación de la venta: esa escritura pendiente
        era la que chocaba con el registro del CAE. Sin fila de estado no frena: intenta facturar. Frena con el
        servicio caído; un error de configuración lo informa el propio intento. Devuelve los estados que frenan.
        """
        keys = set()
        for move in moves:
            if (
                move.company_id.country_id.code == "AR"
                and move.is_invoice()
                and move.move_type in ("out_invoice", "out_refund")
                and move.journal_id.afip_ws
            ):
                keys.add((move.company_id.id, move.journal_id.afip_ws))
        results = self.browse()
        if not keys:
            return results
        env_type = self.env["res.company"]._get_environment_type()
        for company_id, afip_ws in keys:
            status = self.sudo().search(self._status_domain(company_id, afip_ws, env_type), limit=1)
            # Con una simulación en curso frena como en un corte, sin tocar la fila.
            if status and status._bl_effective_state() == "down":
                results |= status
        return results

    @api.model
    def _set_cron_active(self, active):
        cron = self.env.ref("bl_afip_status.ir_cron_bl_afip_status_recovery", raise_if_not_found=False)
        if not cron:
            return False
        if bool(cron.active) == bool(active):
            return True
        progress_id = self.env.context.get("ir_cron_progress_id")
        if not active and progress_id and self.env.context.get("cron_id") == cron.id:
            # Desde la propia tarea: su fila la tiene tomada el que la corre mientras dura (Odoo 18). Se pide apagarla
            # por el aviso de progreso y la apaga él al terminar.
            self.env["ir.cron"].sudo().with_context(ir_cron_progress_id=progress_id)._notify_progress(
                done=0, remaining=0, deactivate=True)
            _logger.info("bl_afip_status: cron de verificacion desactivado al terminar esta vuelta")
            return True
        vals = {"active": bool(active)}
        if active:
            vals["nextcall"] = fields.Datetime.now()
        # try_write toma la fila con NOWAIT dentro de un savepoint y, si está tomada, no escribe. write() en cambio
        # deshace la transacción entera de quien llama (ir.cron._try_lock hace rollback antes del error): MEDIDO el
        # 17/12 contra ARCA de homologación con un corte real, la tarea de recuperación encontró ARCA bien, cerró el
        # corte, y el «ok» de la fila se perdió en cada vuelta: ARCA siguió «caído» y la caja sin facturar.
        if not cron.sudo().try_write(vals):
            # La fila puede estar tomada porque el cron se esta ejecutando, o porque otra transaccion acaba de
            # tocarla. Se reintenta solo en la proxima verificacion.
            _logger.warning(
                "bl_afip_status: no se pudo %s el cron de recuperacion (fila bloqueada). Se reintenta en la proxima verificacion.",
                "activar" if active else "desactivar",
            )
            return False
        _logger.info("bl_afip_status: cron de verificacion %s", "activado" if active else "desactivado")
        return True

    @api.model
    def _cron_check_recovery(self):
        params = self.env["ir.config_parameter"].sudo()
        raw = params.get_param(TEST_BLOCK_PARAM)
        if raw and not self._bl_test_block_active():
            # El bloqueo de prueba vencio: se levanta solo, según el modo con el que se puso (el de Ajustes pudo cambiar
            # mientras tanto). Si el firewall no se levanta, la marca queda y se reintenta en la vuelta siguiente.
            lifted = True
            if (params.get_param(TEST_BLOCK_MODE_PARAM) or self._get_param("test_block_mode", "soft")) == "firewall":
                try:
                    self._bl_apply_firewall(False)
                except Exception:
                    lifted = False
                    _logger.exception("bl_afip_status: no se pudo levantar el bloqueo de firewall vencido")
            if lifted:
                params.set_param(TEST_BLOCK_PARAM, "")
                params.set_param(TEST_BLOCK_MODE_PARAM, "")
                params.set_param(TEST_BLOCK_SINCE_PARAM, "")
                self.env["bl.afip.cut"]._bl_end_simulation()
                _logger.info("bl_afip_status: MODO PRUEBA vencido y levantado automaticamente")
        if self._bl_test_block_active():
            # Simulación en curso: no se consulta (daría la falla simulada) y la tarea sigue activa, porque es la que la
            # levanta al vencer. Antes la mantenía activa la fila caída; ahora la simulación no toca la fila.
            return
        # Una marca que no se pudo levantar (el firewall) también mantiene activa la tarea: se reintenta en la vuelta
        # siguiente.
        test_pending = bool(params.get_param(TEST_BLOCK_PARAM))

        if not bl_try_advisory_lock(self.env.cr, SHARED_PROBE_LOCK):
            # Una pastilla o «Verificar ahora» está consultando ahora mismo: esa consulta alcanza.
            return

        down_statuses = self.sudo().search([("state", "=", "down")])
        if not down_statuses:
            if not test_pending:
                self._set_cron_active(False)
            return

        for status in down_statuses:
            http_result = status._probe_http(persist=False)
            if not http_result.get("ok"):
                status._register_failure(
                    status.company_id,
                    status.afip_ws,
                    RuntimeError(http_result.get("summary") or "HTTP probe error"),
                    operation="CronRecoveryHTTP",
                    response_excerpt=http_result.get("response_excerpt"),
                    http_status=http_result.get("http_status"),
                    response_time=http_result.get("response_time"),
                )
                continue

            dummy_result = status._do_dummy_probe()
            if dummy_result.get("ok"):
                status._register_success(
                    status.company_id,
                    status.afip_ws,
                    operation="CronRecoveryDummy",
                    server_status=dummy_result.get("server_status") or {},
                    response_time=dummy_result.get("response_time"),
                )
            else:
                status._register_failure(
                    status.company_id,
                    status.afip_ws,
                    RuntimeError(dummy_result.get("summary") or "FEDummy error"),
                    operation="CronRecoveryDummy",
                    response_excerpt=dummy_result.get("response_excerpt"),
                    http_status=dummy_result.get("http_status"),
                    response_time=dummy_result.get("response_time"),
                )

        # Reevaluacion final desde la transaccion del cron: el cursor secundario
        # de _apply_success no puede tocar ir_cron mientras el job corre (la fila
        # esta tomada por el runner), asi que el apagado se decide aca.
        if not test_pending and not self.sudo().search_count([("state", "=", "down")]):
            self._set_cron_active(False)

    def _notify_bus(self, event, downtime=False):
        self.ensure_one()
        payload = {
            "refresh": True,
            "event": event,
            "afip_ws": self.afip_ws,
            "company_id": self.company_id.id,
            "downtime": downtime,
        }
        self.env["bus.bus"]._sendone("bl_afip_status", "bl_afip_status/update", payload)

    def _bl_effective_state(self):
        """Estado que ven las pastillas, el freno de Validar y la cola.

        Con una simulación del modo de prueba en curso todo servicio se ve caído, como cuando la simulación escribía la
        fila; la fila guarda solo lo real y no se toca. Al terminar la simulación vuelve a valer la fila.
        """
        self.ensure_one()
        if self._bl_test_block_active():
            return "down"
        return self.state

    def _bl_effective_message(self):
        """Mensaje de la falla que ven la pastilla y el freno de Validar: el de la simulación mientras corre."""
        self.ensure_one()
        if self._bl_test_block_active():
            return self._bl_test_error().get("message") or ""
        return self.last_error_message or ""

    @api.model
    def _bl_test_block_since(self):
        """Hora en que empezó la simulación en curso, o False."""
        raw = self.env["ir.config_parameter"].sudo().get_param(TEST_BLOCK_SINCE_PARAM)
        try:
            return fields.Datetime.from_string(raw) if raw else False
        except Exception:
            return False

    def _bl_effective_down_since(self):
        """Desde cuándo se ve caído: el inicio de la simulación mientras corre."""
        self.ensure_one()
        if self._bl_test_block_active():
            return self._bl_test_block_since()
        return self.down_since

    def _bl_level(self):
        """Traduce el state del registro al vocabulario de niveles del chip POS."""
        self.ensure_one()
        state = self._bl_effective_state()
        if state == "ok":
            servers = [self.app_server_status, self.db_server_status, self.auth_server_status]
            if any(value and value != "OK" for value in servers):
                return "warning"
            if self._bl_slow_open():
                return "warning"
            return "ok"
        if state == "down":
            return "down"
        if state == "error":
            return "error"
        return "loading"

    def _bl_state_label(self, labels=None):
        """Texto del estado que ven la pastilla y la cola. Con error dice de qué: «Falla de configuración» (certificado,
        clave, CUIT o permisos: lo corrige el administrador) o «ARCA responde con error»."""
        self.ensure_one()
        state = self._bl_effective_state()
        if state == "error":
            if self.last_error_type in CONFIG_CUT_TYPES:
                return _("Falla de configuración")
            return _("ARCA responde con error")
        labels = labels or dict(self._fields["state"]._description_selection(self.env))
        return labels.get(state, state)

    def _bl_slow_open(self):
        """Hay un rato lento abierto para este servicio.

        La alerta sale de ahí, con el umbral de cada tipo de consulta, y no del tiempo de la última sonda contra un
        valor fijo. Las simulaciones no cuentan.
        """
        self.ensure_one()
        return bool(
            self.env["bl.afip.cut"].sudo().search_count(
                [
                    ("company_id", "=", self.company_id.id),
                    ("afip_ws", "=", self.afip_ws),
                    ("env_type", "=", self.env_type),
                    ("kind", "=", "lento"),
                    ("test_mode", "=", False),
                    ("ended_at", "=", False),
                ],
                limit=1,
            )
        )

    @api.model
    def _bl_cashier_threshold(self, statuses):
        """El umbral que ve el cajero: el del pedido de factura en wsfe, en el ambiente en uso. Si no hay, el de Ajustes."""
        thresholds = self.env["bl.afip.slow.threshold"]
        if not statuses.filtered(lambda status: status.afip_ws == "wsfe"):
            return thresholds._bl_settings_threshold()
        return thresholds._bl_slow_threshold("wsfe", self.env["res.company"]._get_environment_type(), "cae")

    def _systray_payload(self):
        statuses = self.sudo().search([("company_id", "in", self.env.companies.ids)])
        state_labels = dict(self._fields["state"]._description_selection(self.env))
        test_mode_enabled = self._get_param("test_mode_enabled", False)
        test_info = self._bl_test_block_info()
        test_mode = test_info.get("mode") or self._get_param("test_block_mode", "soft")
        test_until = test_info.get("until") or ""
        level = "ok" if statuses else "loading"
        worst = self.browse()
        services = []
        thresholds = self.env["bl.afip.slow.threshold"]
        for status in statuses:
            status_level = status._bl_level()
            if LEVEL_SEVERITY[status_level] >= LEVEL_SEVERITY[level]:
                level = status_level
                worst = status
            services.append(
                {
                    "id": status.id,
                    "name": status.name,
                    "afip_ws": (status.afip_ws or "").upper(),
                    "company": status.company_id.name,
                    "level": status_level,
                    "state_label": status._bl_state_label(state_labels),
                    "endpoint": status.endpoint or "",
                    "last_check": fields.Datetime.to_string(status.last_check) or "",
                    "last_ok": fields.Datetime.to_string(status.last_ok) or "",
                    "down_since": fields.Datetime.to_string(status._bl_effective_down_since()) or "",
                    "message": status._bl_effective_message(),
                    "failures": status.consecutive_failures,
                    # La pastilla de la caja muestra el servicio de su empresa y su diario.
                    "company_id": status.company_id.id,
                    "afip_ws_code": status.afip_ws or "",
                    "response_time": status.response_time or 0.0,
                    # Rato lento abierto y desde cuánto es lento un pedido de factura de este servicio.
                    "slow": status_level == "warning" and status._bl_slow_open(),
                    "slow_threshold": thresholds._bl_slow_threshold(status.afip_ws, status.env_type, "cae"),
                    "interval_seconds": status._bl_probe_interval(),
                    "next_check_at": fields.Datetime.to_string(
                        status.last_check + timedelta(seconds=status._bl_probe_interval())
                    )
                    if status.last_check
                    else "",
                }
            )
        if worst and level != "ok":
            title = worst.name
            message = worst._bl_effective_message() or _("Revisa el detalle del servicio.")
            app = worst.app_server_status or ""
            db = worst.db_server_status or ""
            auth = worst.auth_server_status or ""
            checked = fields.Datetime.to_string(worst.last_check) or ""
        elif worst:
            title = _("Servicio ARCA operativo")
            message = _("La última verificación fue correcta.")
            app = worst.app_server_status or ""
            db = worst.db_server_status or ""
            auth = worst.auth_server_status or ""
            checked = fields.Datetime.to_string(worst.last_check) or ""
        else:
            title = _("Verificando ARCA")
            message = _("Todavía no hay servicios ARCA verificados.")
            app = db = auth = checked = ""
        if test_info.get("active"):
            message = _("MODO PRUEBA (%s) - vence %s\n%s") % (test_mode, test_until or "-", message)
        next_checks = [
            status.last_check + timedelta(seconds=status._bl_probe_interval())
            for status in statuses
            if status.last_check
        ]
        return {
            "next_check_at": fields.Datetime.to_string(min(next_checks)) if next_checks else "",
            "pos_down_mode": self._get_param("pos_down_mode", "block"),
            "pos_warn_on_pay": self._get_param("pos_warn_on_pay", True),
            "slow_threshold": self._bl_cashier_threshold(statuses),
            "visible": True,
            "level": level,
            "title": title,
            "message": message,
            "app_status": app,
            "db_status": db,
            "auth_status": auth,
            "checked_at": checked,
            "services": services,
            "can_manage": self.env.user.has_group("account.group_account_manager"),
            "can_test": self.env.user.has_group("base.group_system"),
            "test_mode_enabled": test_mode_enabled,
            "test_block_active": bool(test_info.get("active")),
            "test_block_mode": test_mode,
            "test_block_until": test_until,
        }

    @api.model
    def get_systray_state(self):
        if not self.env.user._is_internal():
            return {"visible": False, "level": "loading", "services": []}
        # La pastilla es el latido: sin pastillas abiertas no se consulta a ARCA.
        self._bl_shared_probe(force=False)
        return self._systray_payload()

    @api.model
    def probe_now(self):
        """«Verificar ahora»: consulta ya, salvo que haya una consulta en curso o una muy reciente."""
        if not self.env.user._is_internal():
            return {"visible": False, "level": "loading", "services": []}
        self._bl_shared_probe(force=True)
        return self._systray_payload()

    @api.model
    def _bl_apply_firewall(self, blocked):
        action = "block" if blocked else "unblock"
        if not os.path.exists(BL_AFIP_FIREWALL_SCRIPT):
            raise UserError(
                _("No se encontró el script %s. Instalalo en el servidor para usar el modo Firewall.")
                % BL_AFIP_FIREWALL_SCRIPT
            )
        try:
            subprocess.run(
                ["sudo", BL_AFIP_FIREWALL_SCRIPT, action],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )
        except FileNotFoundError as error:
            raise UserError(
                _("No se encontró el script %s. Instalalo en el servidor para usar el modo Firewall.")
                % BL_AFIP_FIREWALL_SCRIPT
            ) from error
        except subprocess.TimeoutExpired as error:
            raise UserError(
                _("El bloqueo por Firewall no respondió a tiempo. Revisá la conectividad y los permisos de sudo.")
            ) from error
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or error.stdout or "").strip()[:300]
            raise UserError(
                _("No se pudo aplicar el bloqueo por firewall (%s): %s") % (action, detail)
            ) from error

    @api.model
    def bl_toggle_test_block(self, blocked=None):
        """Activa o desactiva el bloqueo de prueba. Solo administrador.

        `blocked` es el estado deseado, no un flip.
        """
        if not self.env.user.has_group("base.group_system"):
            raise UserError(_("Solo un administrador puede simular una caida de ARCA."))
        if not self._get_param("test_mode_enabled", False):
            raise UserError(_("El modo de prueba está apagado. Activalo en Ajustes antes de usarlo."))

        params = self.env["ir.config_parameter"].sudo()
        currently_blocked = self._bl_test_block_active()
        target_blocked = (not currently_blocked) if blocked is None else bool(blocked)

        # Idempotencia: si ya esta en el estado pedido, no cambia nada.
        if target_blocked == currently_blocked:
            return self._systray_payload()

        mode = self._get_param("test_block_mode", "soft")

        # Se levanta según el modo con el que se puso, no el de Ajustes de ahora: con el modo cambiado en el medio, la
        # regla del firewall quedaba puesta y ARCA cortado sin que nada dijera que era la prueba.
        if target_blocked and mode == "firewall":
            self._bl_apply_firewall(True)
        elif not target_blocked and (params.get_param(TEST_BLOCK_MODE_PARAM) or mode) == "firewall":
            self._bl_apply_firewall(False)
        params.set_param(TEST_BLOCK_MODE_PARAM, mode if target_blocked else "")

        now = fields.Datetime.now()
        downtime = False
        if target_blocked:
            # Uno de prueba que quedó abierto de antes no puede sumar lo de esta simulación.
            self.env["bl.afip.cut"]._bl_end_simulation(stale=True)
            minutes = self._get_param("test_block_minutes", 15) or 15
            until = now + timedelta(minutes=minutes)
            params.set_param(TEST_BLOCK_SINCE_PARAM, fields.Datetime.to_string(now))
            params.set_param(TEST_BLOCK_PARAM, fields.Datetime.to_string(until))
            # La tarea de recuperación es la que levanta la simulación al vencer. Antes la activaba la fila caída; ahora
            # la simulación no toca la fila.
            self._set_cron_active(True)
            _logger.info(
                "bl_afip_status: MODO PRUEBA ACTIVADO (%s) por %s hasta %s",
                mode,
                self.env.user.login,
                until,
            )
        else:
            since = self._bl_test_block_since() if currently_blocked else False
            downtime = max(int((now - since).total_seconds()), 0) if since else False
            params.set_param(TEST_BLOCK_PARAM, "")
            params.set_param(TEST_BLOCK_SINCE_PARAM, "")
            self.env["bl.afip.cut"]._bl_end_simulation()
            _logger.info("bl_afip_status: MODO PRUEBA DESACTIVADO por %s", self.env.user.login)

        self._ensure_statuses()
        statuses = self.sudo().search([])
        real_before = {status.id: status.state for status in statuses}
        for status in statuses:
            status._probe_http(persist=True)
        # Las pastillas abiertas se enteran por este aviso, como cuando la simulación cambiaba la fila. Si la consulta
        # cambió la fila de verdad, ya avisó ella.
        for status in statuses:
            if status.state != real_before[status.id] or status.state == "down":
                continue
            if target_blocked:
                status._notify_bus(event="down", downtime=False)
            else:
                status._notify_bus(event="recovered" if status.state == "ok" else "down", downtime=downtime)
        return self._systray_payload()

    def action_probe_http(self):
        self.ensure_one()
        self._probe_http(persist=True)
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_probe_dummy(self):
        self.ensure_one()
        self._probe_dummy()
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_view_incidents(self):
        self.ensure_one()
        action = self.env.ref("bl_afip_status.action_bl_afip_incident").read()[0]
        action["domain"] = [("status_id", "=", self.id)]
        return action
