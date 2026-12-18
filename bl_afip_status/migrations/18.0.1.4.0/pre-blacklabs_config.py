# -*- coding: utf-8 -*-
"""El módulo ya estaba instalado sin el ítem «BlackLabs»: se asegura antes de cargar sus vistas.

BLOQUE FIJO: se copia textual, sin cambios, en `migrations/<versión nueva>/`.

En una instalación nueva lo hace el `pre_init_hook`. En una actualización ese hook no corre
(`odoo/modules/loading.py`: solo con el módulo «a instalar») y la vista de la sección ya
nombra el id externo del ítem. `hooks.py` se carga por su ruta y no importando el módulo: en
este punto Odoo todavía no importó el paquete del módulo.
"""
import importlib.util
import os

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    if not version:
        return
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "hooks.py")
    spec = importlib.util.spec_from_file_location("blacklabs_config_hooks", ruta)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    hooks.asegurar_item_blacklabs(api.Environment(cr, SUPERUSER_ID, {}))
