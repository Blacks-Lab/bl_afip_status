"""Umbral de lentitud por tipo de consulta, recalculado con lo que tarda ARCA de verdad.

Lento es tardar un 15 % más que lo normal de los últimos 30 días, con un piso de 1 segundo y sin techo: si ARCA se
vuelve más lenta durante semanas, eso pasa a ser lo normal y deja de contar como lento.
"""
import statistics
from datetime import timedelta

from odoo import api, fields, models

from .bl_afip_arca_event import CLOSED_BY_OPERATION, ENV_TYPE_SELECTION, OPERATION_SELECTION
from .bl_afip_format import bl_ar_number, bl_local

# Sin un día entero de muestras, el umbral es el de Ajustes.
MIN_SAMPLE_AGE = timedelta(hours=24)
# Lo normal sale de los tiempos de los últimos 30 días; lento es un 15 % más, nunca menos de 1 s.
WINDOW = timedelta(days=30)
FACTOR = 1.15
FLOOR = 1.0


def bl_seconds(value, decimals=1):
    """1.0 → «1,0 s»."""
    return "%s s" % bl_ar_number(value, decimals)


class BlAfipSlowThreshold(models.Model):
    _name = "bl.afip.slow.threshold"
    _description = "Umbral de lentitud de ARCA"
    _order = "afip_ws, env_type, operation"
    _rec_name = "operation"

    afip_ws = fields.Char(string="Servicio", required=True)
    env_type = fields.Selection(ENV_TYPE_SELECTION, string="Ambiente", required=True, default="production")
    operation = fields.Selection(OPERATION_SELECTION, string="Consulta", required=True)
    typical = fields.Float(string="Lo normal (s)", digits=(10, 3))
    value = fields.Float(string="Lento desde (s)", digits=(10, 3))
    samples = fields.Integer(string="Muestras")
    computed_at = fields.Datetime(string="Calculado")
    first_sample_at = fields.Datetime(string="Primera muestra")

    _sql_constraints = [
        (
            "bl_afip_slow_threshold_unique",
            "unique(afip_ws, env_type, operation)",
            "Ya hay un umbral para ese servicio, ambiente y consulta.",
        ),
    ]

    @api.model
    def _bl_settings_threshold(self):
        return float(self.env["bl.afip.status"]._get_param("slow_threshold_seconds", 5))

    @api.model
    def _bl_slow_threshold(self, afip_ws, env_type, operation):
        """Segundos a partir de los cuales una respuesta correcta cuenta como lenta."""
        row = self.sudo().search(
            [("afip_ws", "=", afip_ws), ("env_type", "=", env_type), ("operation", "=", operation)], limit=1
        )
        if not row or not row._bl_ready():
            return self._bl_settings_threshold()
        return row.value

    def _bl_ready(self):
        """La fila ya vale: tiene un valor y más de un día de muestras."""
        self.ensure_one()
        return bool(
            self.value and self.first_sample_at and self.first_sample_at <= fields.Datetime.now() - MIN_SAMPLE_AGE
        )

    @api.autovacuum
    def _bl_recompute(self):
        """Recalcula el umbral de cada tipo de consulta con los tiempos de los últimos 30 días.

        Corre una vez por día en la limpieza de Odoo, que confirma después de cada tarea y, si una falla, la deja en el
        log y vuelve atrás solo esa. Lo normal es la mediana de las respuestas correctas y de los rechazos (los dos son
        ARCA contestando), sin simulaciones; un tiempo en cero es una consulta sin medir y no entra.
        """
        now = fields.Datetime.now()
        groups = self.env["bl.afip.arca.event"].sudo()._read_group(
            [
                ("result", "in", ("ok", "rechazo")),
                ("test_mode", "=", False),
                ("at", ">=", now - WINDOW),
                ("response_time", ">", 0),
            ],
            ["afip_ws", "env_type", "operation"],
            ["response_time:array_agg", "at:min"],
        )
        rows = {(row.afip_ws, row.env_type, row.operation): row for row in self.sudo().search([])}
        seen = set()
        for afip_ws, env_type, operation, times, first_at in groups:
            if not (afip_ws and env_type and operation and times):
                continue
            typical = statistics.median(times)
            vals = {
                "typical": typical,
                "value": max(FLOOR, round(typical * FACTOR, 3)),
                "samples": len(times),
                "computed_at": now,
                "first_sample_at": first_at,
            }
            key = (afip_ws, env_type, operation)
            seen.add(key)
            if key in rows:
                rows[key].write(vals)
            else:
                self.sudo().create(dict(vals, afip_ws=afip_ws, env_type=env_type, operation=operation))
        # Un tipo que no tuvo consultas en 30 días vuelve a valer lo de Ajustes.
        stale = self.sudo().browse([row.id for key, row in rows.items() if key not in seen and row.samples])
        if stale:
            stale.write({"typical": 0.0, "value": 0.0, "samples": 0, "computed_at": now, "first_sample_at": False})
        return True

    # ------------------------------------------------------------------ textos de la pantalla
    @api.model
    def _bl_today_text(self, afip_ws="wsfe", env_type="production", operation="cae"):
        """«Hoy: 1,0 s · lo habitual 0,21 s · calculado el 17/12 a las 03:00» (opción 14 de Ajustes)."""
        row = self.sudo().search(
            [("afip_ws", "=", afip_ws), ("env_type", "=", env_type), ("operation", "=", operation)], limit=1
        )
        if not row or not row._bl_ready():
            return "Hoy: %s · vale este número hasta juntar un día de tiempos de ARCA" % bl_seconds(
                self._bl_settings_threshold()
            )
        return "Hoy: %s · lo habitual %s · calculado el %s" % (
            bl_seconds(row.value),
            bl_seconds(row.typical, 2),
            bl_local(self.env.company, row.computed_at, "%d/%m a las %H:%M"),
        )

    @api.model
    def bl_band(self):
        """La banda arriba de la lista de cortes: el umbral que vale hoy para cada tipo de consulta."""
        if not self.env.user.has_group("base.group_system"):
            return {"rows": []}
        settings = self._bl_settings_threshold()
        operations = dict(OPERATION_SELECTION)
        environments = dict(ENV_TYPE_SELECTION)
        # Solo los servicios que consultan las empresas abiertas.
        statuses = self.env["bl.afip.status"].sudo().search([("company_id", "in", self.env.companies.ids)])
        services = {(status.afip_ws, status.env_type) for status in statuses}
        rows = []
        computed = False
        # Solo las consultas que pueden abrir un rato lento (factura y control), producción primero y la factura arriba.
        candidates = self.sudo().search([("samples", ">", 0), ("operation", "in", list(CLOSED_BY_OPERATION))])
        candidates = candidates.filtered(lambda row: (row.afip_ws, row.env_type) in services).sorted(
            lambda row: (row.env_type != "production", row.afip_ws != "wsfe", row.operation != "cae", row.afip_ws,
                         row.operation)
        )
        for row in candidates:
            label = "%s · %s" % (operations.get(row.operation, row.operation), (row.afip_ws or "").upper())
            if row.env_type != "production":
                label += " (%s)" % environments.get(row.env_type, row.env_type).lower()
            ready = row._bl_ready()
            rows.append({
                "id": row.id,
                "label": label,
                "value": bl_seconds(row.value if ready else settings),
                "typical": bl_seconds(row.typical, 2),
                "waiting": not ready,
            })
            computed = max(computed, row.computed_at) if computed else row.computed_at
        return {
            "rows": rows,
            "settings": bl_seconds(settings),
            "computed": bl_local(self.env.company, computed, "%d/%m a las %H:%M") if computed else "",
            "before": "fijo en %s" % bl_seconds(settings, 0),
        }
