from . import models
from .models.bl_afip_cut_log import bl_install_cut_log_handler
from . import wizards
from .hooks import pre_init_hook

# Valores de fábrica de los dos controles y de los dos tiempos del sondeo.
_BL_DE_FABRICA = {
    "probe_on_sale_order": "True",
    "block_invoice_when_down": "True",
    "probe_ttl_seconds": "300",
    "http_timeout": "8",
}


# Las líneas del log de ARCA van también al archivo aparte de cortes.
bl_install_cut_log_handler()


def post_init_hook(env):
    env["bl.afip.status"]._ensure_statuses()
    # Solo al instalar, y solo el parámetro que todavía no existe: lo que el
    # cliente ya tenía guardado (también de una instalación anterior) no se
    # pisa. MEDIDO: sin estos valores una base nueva arrancaba con los tres
    # controles apagados, TTL 0 y timeout 1, porque el módulo lee el parámetro
    # ausente como apagado o cero.
    parametros = env["ir.config_parameter"].sudo()
    for clave, valor in _BL_DE_FABRICA.items():
        nombre = "bl_afip_status." + clave
        if not parametros.search_count([("key", "=", nombre)]):
            parametros.set_param(nombre, valor)
