import logging
import re
import time

from odoo import _, models

from .bl_afip_cursor import BlAfipRegistered

_logger = logging.getLogger(__name__)


class AccountJournal(models.Model):
    _inherit = "account.journal"

    def get_pyafipws_last_invoice(self, document_type):
        """Último número autorizado en ARCA.

        Al pedir el CAE (contexto `bl_afip_requesting`), sin ese dato no se sigue: adhoc le suma 1 y pediría un
        número que no corresponde (account_move_ws.py:337-339). Se trata como caído y se frena. En cualquier
        otro uso (el nombre que se muestra en un borrador) queda el último número que tiene Odoo.
        """
        self.ensure_one()
        if not self.afip_ws:
            return super().get_pyafipws_last_invoice(document_type)

        status_model = self.env["bl.afip.status"]
        requesting = bool(self.env.context.get("bl_afip_requesting"))
        # Origen para la bitácora: el que pide el CAE lo deja en el contexto (caja o factura); si no, es el asistente.
        source = (self.env.context.get("bl_afip_source") or "factura") if requesting else "asistente"
        started = time.monotonic()
        try:
            if status_model._bl_test_block_active() and status_model._get_param("test_block_mode", "soft") == "soft":
                raise RuntimeError("HTTP 503 simulado por el modo de prueba de BlackLabs")
            result = super().get_pyafipws_last_invoice(document_type)
        except Exception as error:
            elapsed = round(time.monotonic() - started, 3)
            info = status_model._register_failure(
                self.company_id,
                self.afip_ws,
                error,
                operation="CompUltimoAutorizado",
                journal=self,
                document_type=document_type,
                degraded=not requesting,
                response_time=elapsed,
                source=source,
            )
            if requesting:
                raise BlAfipRegistered(
                    _(
                        "ARCA no informó el último comprobante autorizado y sin ese dato no se pide el CAE: la venta "
                        "quedó sin facturar.\n\n%(message)s\n\n%(summary)s",
                        message=info.get("message") or "",
                        summary=info.get("summary") or "",
                    )
                ) from error
            _logger.warning(
                "ARCA no informó el último número del diario %s; se muestra el de Odoo: %s",
                self.display_name,
                error,
            )
            return self._bl_afip_local_last_invoice(document_type)

        status_model._register_success(
            self.company_id,
            self.afip_ws,
            operation="CompUltimoAutorizado",
            response_time=round(time.monotonic() - started, 3),
            source=source,
        )
        return result

    def _bl_afip_local_last_invoice(self, document_type):
        """Último número con CAE que tiene Odoo en este diario. Solo para mostrar: nunca para pedir el CAE."""
        self.ensure_one()
        move = self.env["account.move"].sudo().search(
            [
                ("journal_id", "=", self.id),
                ("l10n_latam_document_type_id", "=", document_type.id),
                ("afip_auth_code", "!=", False),
                ("state", "!=", "cancel"),
                ("name", "!=", "/"),
            ],
            order="id desc",
            limit=1,
        )
        if not move or not move.name:
            return 0
        match = re.search(r"(\d+)\s*$", move.name.strip())
        return int(match.group(1)) if match else 0
