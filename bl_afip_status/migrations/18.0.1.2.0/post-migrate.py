# Copyright 2026 Ernesto Bernis - BlackLabs
"""Migración a 18.0.1.2.0."""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _install_pos_complement(env):
    """Instala el complemento de la caja en una base que ya tiene Punto de venta.

    El complemento es automático, pero el núcleo instala los automáticos solo cuando se instala otro módulo, no
    cuando se actualiza uno (`button_upgrade`). MEDIDO: al actualizar en una base con Punto de
    venta, el complemento quedaba sin instalar. Marcado acá, el núcleo lo instala en esta misma actualización.
    """
    Module = env["ir.module.module"]
    pos = Module.search([("name", "=", "point_of_sale"), ("state", "in", ("installed", "to upgrade"))], limit=1)
    complement = Module.search([("name", "=", "bl_afip_status_pos"), ("state", "=", "uninstalled")], limit=1)
    if pos and complement:
        complement.button_install()
        _logger.info("bl_afip_status: complemento de la caja marcado para instalar (Punto de venta ya instalado)")


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    _install_pos_complement(env)
    _drop_precheck_param(env)
    _recovery_cron(env)


def _drop_precheck_param(env):
    """El ajuste «Verificar ARCA antes de pedir CAE» desaparece: al facturar ya no se consulta aparte a ARCA y el
    freno lee el estado guardado. Los demás ajustes del cliente quedan como estaban."""
    param = env["ir.config_parameter"].sudo().search([("key", "=", "bl_afip_status.precheck_on_invoice")])
    if param:
        _logger.info("bl_afip_status: se borra el ajuste precheck_on_invoice (valor que tenía: %s)", param.value)
        param.unlink()


def _recovery_cron(env):
    """La tarea de recuperación queda cada 1 minuto, y prendida solo si hay un servicio caído.

    El archivo de la tarea es `noupdate`: actualizar el módulo no le cambia el intervalo. MEDIDO en producción el 16/12:
    cada 5 minutos y apagada.
    """
    cron = env.ref("bl_afip_status.ir_cron_bl_afip_status_recovery", raise_if_not_found=False)
    if not cron:
        return
    down = env["bl.afip.status"].sudo().search_count([("state", "=", "down")])
    vals = {"interval_number": 1, "interval_type": "minutes", "active": bool(down)}
    cron.sudo().write(vals)
    _logger.info("bl_afip_status: tarea de recuperación cada 1 minuto, %s", "prendida (hay un servicio caído)" if down else "apagada")
