import copy
import logging
import re
import time
from datetime import datetime
from functools import partial

import psycopg2
from psycopg2 import errors as pg_errors

from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY
from odoo.tools import float_compare

from odoo.addons.l10n_ar_afipws_fe.afip_utils import get_invoice_number_from_response

from .afip_error import classify_afip_error
from .bl_afip_cursor import BlAfipAbort, BlAfipRetry

_logger = logging.getLogger(__name__)

# Errores de concurrencia de PostgreSQL: se dejan subir sin tocar para que Odoo repita la operación entera
# (odoo/service/model.py, retrying) y el reintento tome el CAE en custodia. MEDIDO: convertirlos en aviso
# hacía que la caja mandara la venta otra vez, saliera N+1 y el CAE de N quedara sin factura (59 casos).
CONCURRENCY_ERRORS = tuple(PG_CONCURRENCY_EXCEPTIONS_TO_RETRY) + (
    pg_errors.SerializationFailure,
    pg_errors.DeadlockDetected,
    pg_errors.LockNotAvailable,
)
# Fallas de la base que se van solas (bloqueo, choque, conexión cortada). Con otra falla antes de pedir el CAE, el
# reintento daría lo mismo: la venta queda «Con error» con el motivo.
TRANSIENT_ERRORS = CONCURRENCY_ERRORS + (psycopg2.OperationalError, psycopg2.InterfaceError)

# Servicios en los que se puede preguntar a ARCA por un comprobante (pyafipws wsfev1.CompConsultar). En los
# demás, ante una falla sin respuesta, el pedido sigue como lo resuelve adhoc.
CONSULT_SERVICES = ("wsfe",)
# Errores internos de ARCA (manual WSFEv1): no dicen si autorizó; se consulta antes de reintentar, como un corte.
ARCA_INTERNAL_CODES = {"500", "501", "502"}
# Rechazos que no son de la factura sino de las credenciales (600, ValidacionDeToken: la CUIT no está en la lista de
# relaciones del certificado): frenan todas las facturas de la empresa hasta que se corrigen.
CREDENTIAL_CODES = {"600"}


def bl_local_failure(note):
    """Falla que detecta la custodia del módulo (datos distintos del CAE ya dado), no ARCA: va a la bitácora como rechazo
    y no abre un corte de ARCA."""
    error = UserError(note)
    error.bl_local = True
    return error

# Código de ARCA para «no existen datos» en la consulta de un comprobante.
ARCA_NOT_FOUND = "602"


def _ws_text(ws, name):
    value = getattr(ws, name, "")
    if isinstance(value, bytes):
        # pyafipws entrega XmlRequest y XmlResponse en bytes: str() daría "b'<?xml…'", que no se puede leer como XML
        # y el número de la respuesta guardada no saldría. MEDIDO el 16/12 contra ARCA de homologación.
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else (str(value) if value else "")


def _ws_due_date(ws):
    for name in ("FchVencCAE", "Vencimiento"):
        value = _ws_text(ws, name)
        if value:
            try:
                return datetime.strptime(value, "%Y%m%d").date()
            except ValueError:
                continue
    return None


def _ws_message(ws, error=None):
    text = "\n".join(part for part in (_ws_text(ws, "Obs"), _ws_text(ws, "ErrMsg")) if part)
    return text or _ws_text(ws, "Excepcion") or (str(error) if error else "")


def _ws_outcome(ws, error=None):
    """Qué respondió ARCA al pedido de CAE.

    - `authorized`: CAE y resultado «A».
    - `rejected`: ARCA respondió y no autorizó (resultado «R» o errores en la respuesta). Tiene motivo: no se
      reintenta.
    - `unknown`: corte, tiempo agotado, respuesta ilegible o error interno de ARCA (códigos 500 a 502, que el
      manual da para reintentar). No se sabe si autorizó. pyafipws lanza la excepción: cada conexión nace con
      LanzarExcepciones = True (utils.py:262), y un corte de red llega como `TypeError` con el motivo en la
      causa (utils.py:193).
    """
    if _ws_text(ws, "CAE") and _ws_text(ws, "Resultado") == "A":
        return "authorized"
    if error is None and not _ws_text(ws, "Excepcion"):
        # pyafipws une los códigos con un espacio (wsfev1.py:184): "500 10016" es un error interno junto con otro.
        codes = set(re.split(r"[\s,;]+", _ws_text(ws, "ErrCode").strip())) - {""}
        if codes & ARCA_INTERNAL_CODES:
            return "unknown"
        if _ws_text(ws, "Resultado") == "R" or _ws_text(ws, "ErrCode") or _ws_text(ws, "ErrMsg") or _ws_text(ws, "Obs"):
            return "rejected"
    return "unknown"


class AccountMove(models.Model):
    _inherit = "account.move"

    def _bl_afip_first_move_with_ws(self):
        for move in self:
            if move.journal_id.afip_ws and move.company_id.country_id.code == "AR":
                return move
        return self[:1]

    # ------------------------------------------------------------------ datos de la custodia
    def _bl_sale_key(self):
        """Clave de la venta que no cambia entre reintentos: `pos:<uuid>` en la caja, `move:<id>` en el sistema."""
        self.ensure_one()
        if "pos_order_ids" in self._fields:
            order = self.pos_order_ids[:1]
            if order and order.uuid:
                return "pos:%s" % order.uuid
        return "move:%s" % self.id

    def _bl_event_source(self):
        """Origen del pedido para la bitácora de consultas: «caja» si viene de una venta de la caja o de su cola."""
        self.ensure_one()
        if self.env.context.get("bl_queue_run") or self._bl_sale_key().startswith("pos:"):
            return "caja"
        return "factura"

    def _bl_cae_event(self, afip_ws, result, elapsed, error=None, message=None):
        """Deja en la bitácora un pedido de CAE que no pasa por `_register_failure`. Nunca lanza.

        Va después de que la custodia confirmó lo suyo, por su propia conexión aparte.
        """
        try:
            info = {}
            if result == "fallo":
                info = classify_afip_error(error or UserError(message or _("ARCA no respondió")))
                if self.env["bl.afip.status"]._bl_test_block_active():
                    info["test_mode"] = True
            elif result == "rechazo":
                info = {"summary": message or _("ARCA rechazó el comprobante")}
            ref = self._bl_sale_key()
            if self.name and self.name != "/":
                ref = "%s %s" % (ref, self.name)
            self.env["bl.afip.status"]._bl_note_consult(
                self.company_id.id, afip_ws, "CAESolicitar", result, source=self._bl_event_source(), info=info,
                response_time=elapsed, move=self, move_ref=ref,
            )
        except Exception:
            _logger.warning("bl_afip_status: no se pudo guardar el pedido de CAE en la bitácora", exc_info=True)

    def _bl_custody_values(self, ws, afip_ws):
        self.ensure_one()
        sale_key = self._bl_sale_key()
        if self.env.context.get("bl_queue_run"):
            source = "queue"
        else:
            source = "pos" if sale_key.startswith("pos:") else "backend"
        # Número intentado: último de ARCA + 1, el mismo que adhoc cargó en el comprobante de pyafipws.
        invoice = getattr(ws, "factura", None)
        number = None
        if isinstance(invoice, dict):
            number = invoice.get("cbt_desde") or invoice.get("cbte_nro")
        return {
            "sale_key": sale_key,
            "company_id": self.company_id.id,
            "env_type": self.env["res.company"]._get_environment_type(),
            "afip_ws": afip_ws,
            "pos_number": self.journal_id.l10n_ar_afip_pos_number or 0,
            "document_code": self.l10n_latam_document_type_id.code or "",
            "number": int(number) if number else None,
            "move_id_int": self.id,
            "amount_total": self.amount_total,
            "partner_vat": self.commercial_partner_id.vat or "",
            # La misma fecha que manda adhoc (account_move_ws.py: `invoice_date or fields.Date.today()`, el día del
            # servidor): es la que devuelve la consulta. Con la del usuario, una factura sin fecha validada de 21 a 24
            # no coincidía con lo autorizado y el CAE quedaba sin tomar.
            "invoice_date": self.invoice_date or fields.Date.today(),
            "source": source,
        }

    def _bl_stale_seconds(self):
        # Un pedido sin respuesta más viejo que esto ya no está en curso (R7, A8).
        return 2 * self.env["bl.afip.status"]._http_timeout() + 30

    @staticmethod
    def _bl_other_process_message():
        return _(
            "Esta venta se está facturando en otro proceso. Esperá unos segundos y reintentá; "
            "no se pidió otro CAE a ARCA."
        )

    # ------------------------------------------------------------------ consulta a ARCA
    def _bl_consult_arca(self, ws, afip_ws, document_code, pos_number, number):
        """Pregunta a ARCA si el comprobante quedó autorizado.

        Devuelve un diccionario con la respuesta si está autorizado, False si ARCA dice que no existe y None si
        no se pudo saber (sin consulta para el servicio, sin número o sin respuesta).
        """
        if afip_ws not in CONSULT_SERVICES or not number or not document_code or not pos_number:
            return None
        # CompConsultar rearma ws.factura con lo que tiene ARCA (wsfev1.py:658): se guarda y se repone, porque
        # el reintento manda el comprobante cargado por adhoc.
        invoice = copy.deepcopy(getattr(ws, "factura", None))
        currency_code = None
        try:
            ws.CompConsultar(int(document_code), int(pos_number), int(number))
            consulted = getattr(ws, "factura", None)
            currency_code = consulted.get("moneda_id") if isinstance(consulted, dict) else None
        except CONCURRENCY_ERRORS:
            raise
        except Exception as error:
            _logger.warning("No se pudo consultar en ARCA el comprobante %s-%s-%s: %s", document_code, pos_number, number, error)
            return None
        finally:
            ws.factura = invoice
        cae = _ws_text(ws, "CAE")
        if cae and _ws_text(ws, "Resultado") == "A":
            response = _ws_text(ws, "XmlResponse")
            # pyafipws no guarda la hora de proceso al consultar (wsfev1.py:741-765): se lee de la respuesta.
            processed = re.search(r"<FchProceso>(\d{14})</FchProceso>", response)
            return {
                "cae": cae,
                "cae_due_date": _ws_due_date(ws),
                "total": getattr(ws, "ImpTotal", None),
                "date": _ws_text(ws, "FechaCbte"),
                "processed": processed.group(1) if processed else "",
                "currency_code": currency_code or "",
                "xml_request": _ws_text(ws, "XmlRequest"),
                "xml_response": response,
            }
        codes = _ws_text(ws, "ErrCode").split() or [_ws_text(ws, "ErrMsg")[:3]]
        if not _ws_text(ws, "Excepcion") and ARCA_NOT_FOUND in codes:
            return False
        _logger.warning(
            "La consulta en ARCA del comprobante %s-%s-%s no fue concluyente: %s",
            document_code,
            pos_number,
            number,
            _ws_message(ws),
        )
        return None

    @staticmethod
    def _bl_consult_differences(found, amount_total, invoice_date):
        """Lo que no coincide entre el comprobante que tiene ARCA y la venta (importe y fecha)."""
        differences = []
        if found.get("total") not in (None, ""):
            try:
                if float_compare(float(found["total"]), float(amount_total or 0.0), 2):
                    differences.append("importe")
            except (TypeError, ValueError):
                differences.append("importe")
        if found.get("date") and invoice_date:
            if str(found["date"]).replace("-", "") != invoice_date.strftime("%Y%m%d"):
                differences.append("fecha")
        return differences

    # ------------------------------------------------------------------ custodia del CAE
    def _bl_keep_cae(self, ws, custody_id, note=None, source=None):
        """Guarda el CAE por la conexión aparte antes de que adhoc escriba la factura y confirme
        (account_move.py:317-328), y marca la fila «Aplicada» después de confirmar."""
        custody = self.env["bl.afip.cae.custody"]
        custody._bl_mark_authorized(
            custody_id,
            {
                "cae": _ws_text(ws, "CAE"),
                "cae_due_date": _ws_due_date(ws),
                "afip_result": "A",
                "xml_request": _ws_text(ws, "XmlRequest"),
                "xml_response": _ws_text(ws, "XmlResponse"),
                "note": note or None,
                "source": source,
            },
        )
        self.env.cr.postcommit.add(partial(custody._bl_mark_applied, custody_id, self.id))

    @staticmethod
    def _bl_load_ws(ws, cae, due_date, xml_request, xml_response, result="A"):
        """Carga en `ws` una respuesta de ARCA como si acabara de llegar. adhoc escribe la factura con lo que lee
        de `ws` (CAE, Resultado, Vencimiento, XmlRequest, XmlResponse, Obs, ErrMsg) y toma el número de
        `XmlResponse` (_set_next_sequence)."""
        due_text = due_date.strftime("%Y%m%d") if due_date else ""
        ws.CAE = cae
        ws.Resultado = result or "A"
        ws.Vencimiento = due_text
        if hasattr(ws, "FchVencCAE"):
            ws.FchVencCAE = due_text
        ws.XmlRequest = xml_request or ""
        ws.XmlResponse = xml_response or ""
        ws.Obs = ""
        ws.ErrMsg = ""
        ws.Excepcion = ""

    def _bl_adopt_cae(self, ws, saved, values):
        """Toma el CAE ya guardado para la venta, sin llamar a ARCA (A6, A9)."""
        custody = self.env["bl.afip.cae.custody"]
        if saved["state"] == "mismatch":
            raise BlAfipAbort(
                _(
                    "ARCA ya autorizó un comprobante para esta venta (CAE %(cae)s) con otros datos. "
                    "No se pidió otro CAE. Lo tiene que revisar un administrador en «CAE en custodia».",
                    cae=saved.get("cae") or "",
                )
            )
        if saved["state"] == "applied":
            other = custody._bl_move_with_cae(saved["cae"], self.id)
            if other:
                raise BlAfipAbort(
                    _(
                        "Esta venta ya tiene el comprobante %(name)s con el CAE %(cae)s. No se pidió otro CAE a ARCA.",
                        name=other[1] or saved.get("move_name") or "",
                        cae=saved["cae"],
                    )
                )
        differences = custody._bl_differences(saved, values)
        number = saved.get("number")
        if number and get_invoice_number_from_response(saved.get("xml_response") or "", values["afip_ws"]) != number:
            # El número de la factura sale de la respuesta guardada: si no lo trae, no se adopta a ciegas.
            differences.append("número en la respuesta de ARCA")
        if differences:
            note = _("Datos distintos al tomar el CAE %(cae)s: %(fields)s.", cae=saved["cae"], fields=", ".join(differences))
            custody._bl_mark_mismatch(saved["id"], note)
            raise BlAfipAbort(
                _(
                    "ARCA ya autorizó un comprobante para esta venta (CAE %(cae)s) con otros datos: %(fields)s. "
                    "No se pidió otro CAE. Quedó registrado para que lo revise un administrador.",
                    cae=saved["cae"],
                    fields=", ".join(differences),
                ),
                failure=bl_local_failure(note),
            )
        self._bl_load_ws(
            ws,
            saved["cae"],
            saved.get("cae_due_date"),
            saved.get("xml_request"),
            saved.get("xml_response"),
            saved.get("afip_result") or "A",
        )
        _logger.info(
            "CAE %s tomado de la custodia %s para %s (número %s), sin pedir otro a ARCA",
            saved["cae"],
            saved["id"],
            values["sale_key"],
            number,
        )
        self.env.cr.postcommit.add(partial(custody._bl_mark_applied, saved["id"], self.id))

    def _bl_reserve(self, ws, afip_ws, values):
        """Anota el pedido. Devuelve el id de la fila, o False si la venta tomó un CAE de un pedido anterior que
        había quedado sin respuesta (ya cargado en `ws`). Si otro proceso está pidiendo, corta sin llamar a ARCA."""
        custody = self.env["bl.afip.cae.custody"]
        custody_id = custody._bl_reserve(values)
        if custody_id:
            return custody_id
        blocking = custody._bl_find_blocking(values, self._bl_stale_seconds())
        if not blocking:
            # La fila que trababa se resolvió entre medio.
            custody_id = custody._bl_reserve(values)
            if custody_id:
                return custody_id
            raise BlAfipAbort(self._bl_other_process_message(), retry=True)
        same_sale = blocking["sale_key"] == values["sale_key"]
        if not blocking["stale"]:
            if same_sale:
                raise BlAfipAbort(self._bl_other_process_message(), retry=True)
            raise BlAfipAbort(
                _(
                    "Otro comprobante está usando el número %(number)s de este punto de venta. "
                    "Esperá unos segundos y reintentá; no se pidió otro CAE a ARCA.",
                    number=values["number"],
                ),
                retry=True,
            )
        # Pedido sin respuesta y vencido: el proceso murió o perdió la respuesta. Se pregunta a ARCA (R7, A8).
        found = self._bl_consult_arca(
            ws, afip_ws, blocking["document_code"], blocking["pos_number"], blocking["number"]
        )
        if found is None and afip_ws in CONSULT_SERVICES:
            raise BlAfipAbort(
                _(
                    "Hay un pedido anterior de esta venta o de este número sin respuesta de ARCA y no se pudo "
                    "confirmar si quedó autorizado. No se pidió otro CAE. Reintentá en unos minutos."
                ),
                retry=True,
            )
        if found:
            differences = self._bl_consult_differences(found, blocking["amount_total"], blocking["invoice_date"])
            if differences:
                note = _(
                    "ARCA tiene el comprobante %(number)s con otros datos: %(fields)s.",
                    number=blocking["number"],
                    fields=", ".join(differences),
                )
                custody._bl_mark_mismatch(blocking["id"], note)
                raise BlAfipAbort(
                    _("%(note)s No se pidió otro CAE. Quedó registrado para que lo revise un administrador.", note=note),
                    failure=bl_local_failure(note),
                )
            custody._bl_mark_authorized(
                blocking["id"],
                {
                    "cae": found["cae"],
                    "cae_due_date": found["cae_due_date"],
                    "afip_result": "A",
                    "xml_request": found["xml_request"],
                    "xml_response": found["xml_response"],
                    "note": _("Pedido sin respuesta; la consulta a ARCA confirmó que se autorizó."),
                    "source": "consult",
                },
            )
            if same_sale:
                self._bl_adopt_cae(ws, custody._bl_find_for_sale(values["sale_key"]), values)
                return False
            # El CAE es de otra venta y queda guardado para ella; este número ya no sirve para esta.
            raise BlAfipAbort(
                _(
                    "El número %(number)s ya quedó autorizado para otra venta. Reintentá: se pide el siguiente.",
                    number=blocking["number"],
                ),
                retry=True,
            )
        # ARCA confirmó que no existe (o el servicio no tiene consulta): el pedido viejo se da por rechazado.
        custody._bl_mark_rejected(
            blocking["id"],
            _("Pedido sin respuesta; la consulta a ARCA confirmó que no se autorizó.")
            if found is False
            else _("Pedido sin respuesta en un servicio sin consulta a ARCA."),
        )
        custody_id = custody._bl_reserve(values)
        if not custody_id:
            raise BlAfipAbort(self._bl_other_process_message(), retry=True)
        return custody_id

    def _bl_request_cae(self, ws, afip_ws, values, custody_id, retry):
        """Pide el CAE con la fila anotada. Ante una falla sin respuesta pregunta a ARCA antes de reintentar
       ."""
        custody = self.env["bl.afip.cae.custody"]
        invoice = copy.deepcopy(getattr(ws, "factura", None))
        error = None
        result = None
        # Cada pedido deja una sola consulta en la bitácora: la escribe este método cuando el pedido termina acá, o
        # `_register_failure` cuando sale con una falla para registrar (con el tiempo que lleva la excepción).
        started = time.monotonic()
        try:
            result = super().pyafipws_request_autorization(ws, afip_ws)
        except CONCURRENCY_ERRORS:
            raise
        except Exception as exc:
            error = exc
        elapsed = round(time.monotonic() - started, 3)
        outcome = _ws_outcome(ws, error)
        message = _ws_message(ws, error)
        if outcome == "authorized":
            self._bl_keep_cae(ws, custody_id, message)
            self._bl_cae_event(afip_ws, "ok", elapsed)
            return result
        if outcome == "rejected":
            # Rechazo con motivo: no se reintenta y no se confirma nada. adhoc confirmaría la factura con
            # «/» y la venta de la caja quedaría facturada sin CAE.
            custody._bl_mark_rejected(custody_id, message or _("ARCA rechazó el comprobante sin informar el motivo."))
            # Un rechazo con motivo es de esa factura, no del servicio: no cambia el estado de ARCA ni avisa «caído» a
            # todos. Sí el de credenciales, que frena a todas. MEDIDO el 16/12 en el banco: un rechazo 10015 dejaba el
            # servicio en «Error», con un incidente y el aviso de caído.
            codes = set(re.split(r"[\s,;]+", _ws_text(ws, "ErrCode").strip())) - {""}
            credential = bool(codes & CREDENTIAL_CODES)
            if not credential:
                # El de credenciales lo deja `_register_failure`, como falla de configuración.
                self._bl_cae_event(afip_ws, "rechazo", elapsed, message=message)
            raise BlAfipAbort(
                _("ARCA rechazó el comprobante: %(reason)s", reason=message or _("sin motivo informado")),
                failure=UserError(message or _("ARCA rechazó el comprobante")) if credential else None,
                response_time=elapsed,
            )
        if afip_ws not in CONSULT_SERVICES:
            # Sin consulta posible: queda como lo resuelve adhoc hoy.
            custody._bl_mark_rejected(custody_id, message or _("Sin respuesta de ARCA, en un servicio sin consulta."))
            if error is not None:
                # La registra `do_pyafipws_request_cae`, con este tiempo.
                error.bl_response_time = elapsed
                raise error
            return result
        request_xml = _ws_text(ws, "XmlRequest")
        failure = error or UserError(message or _("ARCA no respondió"))
        found = self._bl_consult_arca(ws, afip_ws, values["document_code"], values["pos_number"], values["number"])
        if found:
            differences = self._bl_consult_differences(found, values["amount_total"], values["invoice_date"])
            if differences:
                note = _(
                    "ARCA tiene el comprobante %(number)s con otros datos: %(fields)s.",
                    number=values["number"],
                    fields=", ".join(differences),
                )
                custody._bl_mark_mismatch(custody_id, note)
                raise BlAfipAbort(
                    _("%(note)s No se pidió otro CAE. Quedó registrado para que lo revise un administrador.", note=note),
                    failure=bl_local_failure(note),
                    response_time=elapsed,
                )
            self._bl_load_ws(ws, found["cae"], found["cae_due_date"], request_xml or found["xml_request"], found["xml_response"])
            self._bl_keep_cae(ws, custody_id, _("Sin respuesta al pedir; la consulta a ARCA confirmó el CAE."), source="consult")
            # El pedido no tuvo respuesta aunque ARCA lo autorizó: es una falla del pedido.
            self._bl_cae_event(afip_ws, "fallo", elapsed, error=failure)
            return result
        if found is None:
            # No se sabe si autorizó: la fila queda «Pidiendo» y nadie pide otro CAE para esta venta ni este número
            # hasta que se pueda consultar (fila vencida, R7).
            raise BlAfipAbort(
                _(
                    "ARCA no respondió y no se pudo confirmar si autorizó el comprobante. No se pidió otro CAE: "
                    "la venta quedó sin facturar. Reintentá en unos minutos."
                ),
                failure=failure,
                retry=True,
                response_time=elapsed,
            )
        custody._bl_mark_rejected(
            custody_id, _("Sin respuesta de ARCA; la consulta confirmó que no se autorizó. %s") % (message or "")
        )
        if not retry:
            raise BlAfipAbort(
                _(
                    "ARCA no respondió dos veces seguidas y el comprobante no quedó autorizado. La venta quedó sin "
                    "facturar. Reintentá cuando el indicador de ARCA esté en verde."
                ),
                failure=failure,
                retry=True,
                response_time=elapsed,
            )
        # Un solo reintento, con una fila nueva. El primer pedido queda en la bitácora; el reintento deja el suyo.
        self._bl_cae_event(afip_ws, "fallo", elapsed, error=failure)
        new_id = custody._bl_reserve(values)
        if not new_id:
            raise BlAfipAbort(self._bl_other_process_message(), retry=True)
        ws.factura = invoice
        return self._bl_request_cae(ws, afip_ws, values, new_id, retry=False)

    def pyafipws_request_autorization(self, ws, afip_ws):
        """Custodia del CAE alrededor del pedido a ARCA (l10n_ar_afipws_fe, account_move_ws.py:293).

        Antes: si la venta ya tiene CAE guardado, se toma sin llamar a ARCA; si no, se anota el pedido y sin
        anotación no se llama. Después: con CAE, se guarda por la conexión aparte antes de que adhoc escriba la
        factura y confirme; sin respuesta, se pregunta a ARCA antes de reintentar.
        """
        if len(self) != 1:
            return super().pyafipws_request_autorization(ws, afip_ws)
        try:
            try:
                values = self._bl_custody_values(ws, afip_ws)
                saved = self.env["bl.afip.cae.custody"]._bl_find_for_sale(values["sale_key"])
                if saved:
                    self._bl_adopt_cae(ws, saved, values)
                    return None
                custody_id = self._bl_reserve(ws, afip_ws, values)
            except Exception as error:  # noqa: BLE001 -- BlAfipAbort no entra: hereda de BaseException
                # Todavía no se pidió el CAE; lo que se haya consultado o guardado quedó en la custodia por su conexión
                # aparte, y el reintento lo toma. Si esto sube, adhoc lo atrapa y confirma la factura rechazada con
                # «/» y sin aviso (account_move.py:281-309). MEDIDO el 16/12 en el banco: la venta quedó facturada con
                # «/», sin CAE, y el reintento de la caja no la volvía a facturar.
                _logger.exception("bl_afip_status: falló la custodia antes de pedir el CAE de %s", self.display_name)
                if isinstance(error, TRANSIENT_ERRORS):
                    raise BlAfipAbort(
                        _("No se pudo anotar el pedido del CAE y no se pidió otro CAE a ARCA. Reintentá en unos segundos."),
                        retry=True,
                    ) from error
                # Una falla fija (de los datos de la venta o del programa) daría lo mismo en cada vuelta de la cola:
                # queda «Con error», con el motivo, para que la vea una persona. MEDIDO el 16/12 en el banco: como
                # pasajera giraba cada minuto, y frenaba a las demás ventas de la empresa en cada vuelta.
                detail = ((str(error) or error.__class__.__name__).strip().splitlines() or [""])[0][:150]
                raise BlAfipAbort(
                    _("No se pudo anotar el pedido del CAE y no se pidió otro CAE a ARCA (%s). Avisá a un administrador.",
                      detail),
                ) from error
            if not custody_id:
                return None
            return self._bl_request_cae(ws, afip_ws, values, custody_id, retry=True)
        except BlAfipAbort as abort:
            if not self.env.context.get("bl_afip_batch"):
                raise
            # Varias facturas juntas: adhoc deja en borrador las que no tienen CAE, con el motivo, y confirma las
            # demás (account_move.py:212-223). Se respeta: esta queda sin CAE y el lote sigue.
            ws.CAE = ""
            ws.Obs = ""
            ws.ErrMsg = abort.message
            if abort.failure is not None:
                self.env["bl.afip.status"]._register_failure(
                    self.company_id, afip_ws, abort.failure, operation="CAESolicitar", move=self,
                    response_time=abort.response_time,
                )
            return None

    def _post(self, soft=True):
        # adhoc corta con un aviso solo cuando se confirma una factura sola; con varias deja las fallidas en
        # borrador y sigue con las demás. La marca le dice a la custodia cuál de los dos casos es.
        if len(self) > 1:
            posted = super(AccountMove, self.with_context(bl_afip_batch=True))._post(soft)
        else:
            posted = super()._post(soft)
        # La fila de la custodia pasa a «Aplicada» recién con la factura confirmada y con su número: adhoc confirma la
        # operación con la factura todavía en borrador (account_move.py:328) y esa marca no alcanza. MEDIDO el 16/12 en
        # el banco: 518 de 518 filas «Aplicada» sin comprobante, y 12 con la factura en borrador.
        custody = self.env["bl.afip.cae.custody"]
        for move in self.filtered(lambda m: m.state == "posted" and m.afip_auth_code and m.journal_id.afip_ws):
            self.env.cr.postcommit.add(partial(custody._bl_mark_applied, None, move.id))
        return posted

    # ------------------------------------------------------------------ pedido de CAE
    def do_pyafipws_request_cae(self):
        status_model = self.env["bl.afip.status"]

        down = status_model._precheck_before_invoicing(self)
        if down and status_model._get_param("block_invoice_when_down", True):
            message = down[0]._bl_effective_message() or _(
                "ARCA no está disponible temporalmente para emitir comprobantes electrónicos."
            )
            raise UserError(
                _(
                    "%s\n\nEl comprobante quedó sin emitir. Cuando el indicador ARCA de la barra superior vuelva a estar en verde, reintentá la facturación."
                )
                % message
            )

        try:
            # adhoc llama acá también cuando ningún comprobante del lote pide CAE (presupuesto, preimpreso): la lista
            # llega vacía (l10n_ar_afipws_fe, account_move.py:213-220). Esos no pasan por ARCA y la simulación no los
            # frena. Visto en el navegador el 16/12: un presupuesto no se podía cobrar con la prueba activa.
            if (
                any(move.journal_id.afip_ws for move in self)
                and status_model._bl_test_block_active()
                and status_model._get_param("test_block_mode", "soft") == "soft"
            ):
                raise RuntimeError("HTTP 503 simulado por el modo de prueba de BlackLabs")
            # Con la marca, el último número que no informa ARCA frena el pedido en lugar de usar el de Odoo. El origen
            # va a la bitácora de la consulta del último número.
            first = self._bl_afip_first_move_with_ws()
            source = first._bl_event_source() if first else "factura"
            return super(
                AccountMove, self.with_context(bl_afip_requesting=True, bl_afip_source=source)
            ).do_pyafipws_request_cae()
        except BlAfipAbort as abort:
            # Corta antes de que adhoc confirme: la operación vuelve atrás entera y no queda una factura con «/».
            message = abort.message
            move = self._bl_afip_first_move_with_ws()
            if abort.failure is not None and move and move.journal_id.afip_ws:
                info = status_model._register_failure(
                    move.company_id,
                    move.journal_id.afip_ws,
                    abort.failure,
                    operation="CAESolicitar",
                    move=move,
                    response_time=abort.response_time,
                )
                if info.get("error_type") not in (None, "unknown") and info.get("summary"):
                    message = "%s\n\n%s" % (message, info["summary"])
            # La pasajera sale con su propia clase: la cola la vuelve a «En espera» en lugar de dejarla «Con error».
            raise (BlAfipRetry if abort.retry else UserError)(message) from None
        except CONCURRENCY_ERRORS:
            raise
        except UserError as error:
            if getattr(error, "bl_registered", False):
                raise
            move = self._bl_afip_first_move_with_ws()
            if not move or not move.journal_id.afip_ws:
                raise
            info = status_model._register_failure(
                move.company_id,
                move.journal_id.afip_ws,
                error,
                operation="CAESolicitar",
                move=move,
                response_time=getattr(error, "bl_response_time", None),
            )
            if info.get("error_type") == "unknown":
                raise
            raise UserError("%s\n\n%s" % (info["message"], info["summary"])) from error
        except Exception as error:
            move = self._bl_afip_first_move_with_ws()
            if not move or not move.journal_id.afip_ws:
                raise
            info = status_model._register_failure(
                move.company_id,
                move.journal_id.afip_ws,
                error,
                operation="CAESolicitar",
                move=move,
                response_time=getattr(error, "bl_response_time", None),
            )
            raise UserError("%s\n\n%s" % (info["message"], info["summary"])) from error
