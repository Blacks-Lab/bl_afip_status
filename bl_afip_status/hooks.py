# -*- coding: utf-8 -*-
"""Ítem «BlackLabs» de Ajustes, compartido por todos los módulos que tienen configuración.

BLOQUE FIJO: se copia textual en cada módulo. Solo cambia MODULO.

Por qué está hecho así (medido contra el núcleo de Odoo 18):

- El ítem es una vista creada por código y no un registro de un XML: así no es de un módulo
  solo y ningún módulo necesita a otro para tenerlo.
- Cada módulo anota su propia fila de id externo sobre la MISMA vista
  (`<modulo>.blacklabs_config_app`). Al desinstalar, Odoo no borra un registro que todavía
  tiene id externo de otro módulo (`ir_model.py`, `_module_data_uninstall`): el ítem vive
  mientras quede un módulo instalado y se va con el último.
- La fila va con `noupdate=True`: al actualizar, Odoo borra lo que tiene id externo del módulo
  y no vino en sus archivos de datos, salvo que sea `noupdate` (`ir_model.py`, `_process_end`).
- La sección de cada módulo cuelga directo de esta vista. Al instalar o actualizar, Odoo solo
  combina las vistas de los módulos ya cargados más las antecesoras de la que valida
  (`ir_ui_view.py`, `_filter_loaded_views`): colgando del ítem, el ítem siempre está.
- El ítem cuelga de la vista de `base_setup` con prioridad 90: queda justo debajo de
  «Opciones generales».
- El ícono va embebido: Odoo arma el ícono con el atributo `logo` o con un archivo del módulo
  que se llama como el ítem (`settings_form_compiler.js`); un archivo de un módulo se pierde
  cuando ese módulo se desinstala.
- La vista nunca se reescribe: el primero que llega la crea y los demás solo se anotan.
"""

MODULO = "bl_afip_status"

ITEM_NOMBRE = "blacklabs_config"
ITEM_XMLID = "blacklabs_config_app"
ITEM_VISTA = "res.config.settings.view.form.blacklabs.config"
ITEM_PADRE = "base_setup.res_config_settings_view_form"
ITEM_PRIORIDAD = 90
ITEM_LOGO = "data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNTYgMjU2IiByb2xlPSJpbWciIGFyaWEtbGFiZWw9IkJsYWNrTGFicyI+CiAgPGRlZnM+CiAgICA8bGluZWFyR3JhZGllbnQgaWQ9ImciIHgxPSIwIiB5MT0iMCIgeDI9IjEiIHkyPSIxIj4KICAgICAgPHN0b3Agb2Zmc2V0PSIwJSIgc3RvcC1jb2xvcj0iIzBiMGIwZCIvPgogICAgICA8c3RvcCBvZmZzZXQ9IjEwMCUiIHN0b3AtY29sb3I9IiMyMzI2MmIiLz4KICAgIDwvbGluZWFyR3JhZGllbnQ+CiAgPC9kZWZzPgogIDxyZWN0IHdpZHRoPSIyNTYiIGhlaWdodD0iMjU2IiByeD0iNTYiIGZpbGw9InVybCgjZykiLz4KICA8cmVjdCB4PSI0NCIgeT0iNDQiIHdpZHRoPSIxNjgiIGhlaWdodD0iMTY4IiByeD0iMzIiIGZpbGw9IiNmZmZmZmYiIG9wYWNpdHk9IjAuMDgiLz4KICA8cGF0aCBkPSJNODQgNzhoMzljMjkgMCA0NCAxNSA0NCAzNCAwIDEzLTcgMjQtMTkgMjkgMTUgNSAyNCAxNyAyNCAzMiAwIDI0LTE4IDM5LTUwIDM5SDg0Vjc4em0zNSA1NWMxMiAwIDE5LTYgMTktMTVzLTctMTQtMTktMTRoLTd2MjloN3ptNSA1NGMxNCAwIDIxLTcgMjEtMTcgMC0xMS04LTE3LTIxLTE3aC0xMnYzNGgxMnoiIGZpbGw9IiNmNmY3ZjkiLz4KPC9zdmc+Cg=="
ITEM_ARCH = (
    '<xpath expr="//form" position="inside">'
    '<app name="%s" string="BlackLabs" data-string="BlackLabs" logo="%s"/>'
    "</xpath>"
) % (ITEM_NOMBRE, ITEM_LOGO)


def asegurar_item_blacklabs(env, modulo=MODULO):
    """Deja creado el ítem «BlackLabs» y a `modulo` anotado como uno de sus dueños.

    Se puede llamar las veces que haga falta: si el ítem existe no lo toca.
    """
    Vista = env["ir.ui.view"].sudo().with_context(active_test=False)
    Dato = env["ir.model.data"].sudo()
    filas = Dato.search([("model", "=", "ir.ui.view"), ("name", "=", ITEM_XMLID)], order="id")
    # el ítem es solo la vista con su nombre y el modelo de Ajustes: una fila puede haber quedado
    # apuntando a otra cosa
    items = Vista.browse(filas.mapped("res_id")).exists().filtered(
        lambda v: v.name == ITEM_VISTA and v.model == "res.config.settings"
    )
    vista = items[:1]
    if not vista:
        vista = Vista.search(
            [("name", "=", ITEM_VISTA), ("model", "=", "res.config.settings")], order="id", limit=1
        )
    if not vista:
        vista = Vista.create({
            "name": ITEM_VISTA,
            "model": "res.config.settings",
            "inherit_id": env.ref(ITEM_PADRE).id,
            "priority": ITEM_PRIORIDAD,
            "arch": ITEM_ARCH,
        })
    # Una fila que quedó apuntando a una vista que ya no existe, o a una que no es el ítem (alguien
    # la borró o la cambió a mano), se reapunta al ítem: si no, su módulo no se puede volver a
    # actualizar. MEDIDO: con la vista borrada, actualizar a ese módulo cortaba la carga de la base.
    filas.filtered(lambda f: f.res_id not in items.ids and f.res_id != vista.id).write({"res_id": vista.id})
    if not filas.filtered(lambda f: f.module == modulo):
        Dato.create({
            "module": modulo,
            "name": ITEM_XMLID,
            "model": "ir.ui.view",
            "res_id": vista.id,
            "noupdate": True,
        })
    return vista


def pre_init_hook(env):
    asegurar_item_blacklabs(env)
