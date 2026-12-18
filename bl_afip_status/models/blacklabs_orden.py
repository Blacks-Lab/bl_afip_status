"""Número de las tarjetas de Ajustes: orden de instalación o el elegido.

Vale para «Módulos BlackLabs» del Punto de Venta y para la solapa «BlackLabs».
Este archivo es idéntico en todos los módulos con tarjeta y no se edita por módulo: no hay módulo
común. Cada copia trabaja sobre la vista ya armada y la más externa deja todo bien, se instale lo que
se instale. Una tarjeta se declara en la vista con data-bl-module="<nombre técnico del módulo>".
"""
import json

from lxml import etree

from odoo import _, api, models
from odoo.exceptions import AccessError

GRUPOS = {
    # Punto de venta: cada tarjeta es un <setting> dentro del recuadro «Módulos BlackLabs».
    "pos": {"app": "point_of_sale", "tarjeta": "setting", "parametro": "blacklabs.orden_pos",
            "numero": "bl-num", "cabecera": "bl-card-head", "titulo": "bl-card-title"},
    # Solapa «BlackLabs»: cada tarjeta es un recuadro entero.
    "blacklabs": {"app": "blacklabs_config", "tarjeta": "block", "parametro": "blacklabs.orden_blacklabs",
                  "numero": "cfg-num", "cabecera": "cfg-cab", "titulo": "cfg-nombre"},
}
SECCION_ID = "bl_modules_section"
SECCION_TITULO = "Módulos BlackLabs"


def _clase(nombre):
    return "contains(concat(' ', normalize-space(@class), ' '), ' %s ')" % nombre


def _orden(env, presentes, grupo):
    """Devuelve (orden que se muestra, orden de instalación) de los módulos presentes."""
    env.cr.execute(
        "SELECT module, min(create_date) FROM ir_model_data WHERE module IN %s GROUP BY module ORDER BY 2, 1",
        [tuple(presentes)])
    fecha = dict(env.cr.fetchall())
    instalacion = list(fecha) + [m for m in presentes if m not in fecha]
    parametro = env["ir.config_parameter"].sudo().search([("key", "=", grupo["parametro"])], limit=1)
    try:
        elegido = json.loads(parametro.value or "[]")
    except ValueError:
        elegido = []
    # Un parámetro editado a mano no puede romper Ajustes: solo cuentan los nombres, cada uno una vez.
    elegido = dict.fromkeys(m for m in elegido if isinstance(m, str)) if isinstance(elegido, list) else {}
    # Lo instalado (o reinstalado) después de elegir el orden va al final.
    orden = [m for m in elegido if m in fecha and fecha[m] <= parametro.write_date]
    return orden + [m for m in instalacion if m not in orden], instalacion


def _tarjetas(raiz, grupo):
    return {n.get("data-bl-module"): n for n in raiz.xpath(".//%s[@data-bl-module]" % grupo["tarjeta"])}


def _en_ajustes(env, grupo):
    """Los módulos que tienen tarjeta en esa pantalla de Ajustes: de ahí salen los números."""
    vista = env.ref("base.res_config_settings_view_form")
    arch = env["res.config.settings"]._get_view(vista.id, "form")[0]
    return [m for app in arch.xpath("//app[@name='%s']" % grupo["app"]) for m in _tarjetas(app, grupo)]


def _cabecera(tarjeta, grupo):
    cabeceras = tarjeta.xpath("(descendant-or-self::*[%s])[1]" % _clase(grupo["cabecera"]))
    return cabeceras[0] if cabeceras else None


def _numerar(tarjeta, numero, grupo):
    cabecera = _cabecera(tarjeta, grupo)
    if cabecera is not None:
        for globo in cabecera.xpath("./span[%s]" % _clase(grupo["numero"]))[:1]:
            globo.text = str(numero)


def _tira(tarjeta, modulo, numero, total, nombre):
    """El botón «Cambiar lugar» de la tarjeta y, al abrirlo, la fila con los lugares posibles."""
    grupo = GRUPOS[nombre]
    cabecera = _cabecera(tarjeta, grupo)
    if cabecera is None:
        return
    for vieja in cabecera.xpath("./div[%s]" % _clase("bl-mover")):
        cabecera.remove(vieja)
    titulo = cabecera.xpath("string(.//*[%s])" % _clase(grupo["titulo"])).strip()
    if "flex-wrap" not in cabecera.get("class", ""):
        cabecera.set("class", cabecera.get("class", "") + " flex-wrap")
    tira_id = "bl_tira_%s" % modulo
    plegar = {"role": "button", "data-bs-toggle": "collapse", "data-bs-target": "#" + tira_id}
    mover = etree.SubElement(cabecera, "div", {"class": "bl-mover ms-auto"})
    etree.SubElement(mover, "a", dict(plegar, **{"class": "btn btn-sm btn-outline-secondary"})).text = "⇅ Cambiar lugar"
    fila = etree.SubElement(cabecera, "div", {"class": "bl-mover collapse w-100", "id": tira_id})
    tira = etree.SubElement(fila, "div", {"class": "d-flex flex-wrap gap-1 justify-content-end align-items-center"})
    etree.SubElement(tira, "span", {"class": "me-1"}).text = "Poner «%s» en el lugar:" % titulo
    for lugar in range(1, total + 1):
        etree.SubElement(tira, "button", {
            "type": "object", "name": "action_bl_mover_tarjeta", "string": str(lugar),
            "class": "btn btn-sm " + ("btn-primary" if lugar == numero else "btn-secondary"),
            "context": "{'bl_grupo': '%s', 'bl_tarjeta': '%s', 'bl_lugar': %d}" % (nombre, modulo, lugar)})
    etree.SubElement(tira, "a", dict(plegar, **{"class": "btn btn-sm btn-link"})).text = "Listo"


def _barra(contenedor, cambiado, nombre):
    """«Orden: …» y el botón para volver al de instalación, arriba de las tarjetas."""
    # Un <div> y no un <setting>: este lleva al costado la raya de las opciones.
    barra = etree.Element("div", {"id": "bl_orden_barra_%s" % nombre,
                                 "class": "col-12 d-flex align-items-center gap-3 justify-content-end py-2 pe-4"})
    etree.SubElement(barra, "span", {"class": "text-muted"}).text = (
        "Orden: cambiado a mano" if cambiado else "Orden: el de instalación")
    etree.SubElement(barra, "button", {
        "type": "object", "name": "action_bl_orden_instalacion", "string": "↺ Volver al orden de instalación",
        "class": "btn btn-sm btn-link" + ("" if cambiado else " disabled"),
        "context": "{'bl_grupo': '%s'}" % nombre})
    contenedor.insert(0, barra)


def _mudar(tarjeta, destino):
    """Lleva la tarjeta a la sección y saca su contenedor propio si quedó vacío."""
    origen = tarjeta.getparent()
    destino.append(tarjeta)
    if origen is not destino and not origen.xpath("*"):
        origen.getparent().remove(origen)


def _ordenar_ajustes(env, app, nombre):
    grupo = GRUPOS[nombre]
    tarjetas = _tarjetas(app, grupo)
    if not tarjetas:
        return
    for vieja in app.xpath(".//*[@id='bl_orden_barra_%s' or @id='bl_orden_bloque_%s']" % (nombre, nombre)):
        vieja.getparent().remove(vieja)
    if nombre == "pos":
        secciones = app.xpath(".//block[@id='%s']" % SECCION_ID)
        destino = secciones[0] if secciones else etree.SubElement(
            app, "block", {"id": SECCION_ID, "title": SECCION_TITULO})
    else:
        destino = app
    orden, instalacion = _orden(env, list(tarjetas), grupo)
    for numero, modulo in enumerate(orden, 1):
        _mudar(tarjetas[modulo], destino)
        _numerar(tarjetas[modulo], numero, grupo)
        _tira(tarjetas[modulo], modulo, numero, len(orden), nombre)
    if nombre != "pos":
        destino = etree.Element("block", {"id": "bl_orden_bloque_%s" % nombre})
        app.insert(0, destino)
    _barra(destino, orden != instalacion, nombre)


def ordenar_ficha(env, arch):
    """La ficha de la caja muestra solo algunas tarjetas: cada una con el número que tiene en Ajustes."""
    grupo = GRUPOS["pos"]
    tarjetas = {n.get("data-bl-module"): n for n in arch.xpath(".//*[@data-bl-module]")}
    if not tarjetas:
        return
    cajas = arch.xpath(".//div[@id='bl_modules_wrap_pos_config']")
    presentes = list(dict.fromkeys(_en_ajustes(env, grupo) + list(tarjetas)))
    for numero, modulo in enumerate(_orden(env, presentes, grupo)[0], 1):
        if modulo in tarjetas:
            if cajas:
                _mudar(tarjetas[modulo], cajas[0])
            _numerar(tarjetas[modulo], numero, grupo)


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    @api.model
    def _get_view(self, view_id=None, view_type="form", **options):
        arch, view = super()._get_view(view_id, view_type, **options)
        if view_type == "form":
            for nombre, grupo in GRUPOS.items():
                for app in arch.xpath("//app[@name='%s']" % grupo["app"]):
                    _ordenar_ajustes(self.env, app, nombre)
        return arch, view

    def _bl_comprobar_admin(self):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Solo un administrador puede cambiar el orden de las tarjetas."))

    def _bl_guardar_orden(self, nombre, valor):
        parametros = self.env["ir.config_parameter"].sudo()
        clave = GRUPOS[nombre]["parametro"]
        # Dos administradores a la vez: el segundo espera acá y Odoo repite su pedido con lo ya guardado.
        # Sin esto, mientras no hay orden elegido los dos crean el parámetro y uno ve un cartel de error.
        self.env.cr.execute("UPDATE ir_config_parameter SET write_date = write_date WHERE key = 'database.uuid'")
        guardado = parametros.search([("key", "=", clave)])
        if guardado and valor:
            # set_param no escribe un valor igual, y la fecha de guardado dice qué se instaló después.
            guardado.write({"value": valor})
        else:
            parametros.set_param(clave, valor)
        # Las vistas quedan guardadas en la caché «templates», que set_param no limpia.
        self.env.registry.clear_cache("templates")
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_bl_mover_tarjeta(self):
        self._bl_comprobar_admin()
        nombre = self.env.context.get("bl_grupo", "pos")
        orden = _en_ajustes(self.env, GRUPOS[nombre])
        modulo = self.env.context.get("bl_tarjeta")
        if modulo not in orden:
            return {"type": "ir.actions.client", "tag": "reload"}
        orden.remove(modulo)
        orden.insert(max(int(self.env.context.get("bl_lugar") or 1), 1) - 1, modulo)
        return self._bl_guardar_orden(nombre, json.dumps(orden))

    def action_bl_orden_instalacion(self):
        self._bl_comprobar_admin()
        return self._bl_guardar_orden(self.env.context.get("bl_grupo", "pos"), False)
