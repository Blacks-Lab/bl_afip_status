# -*- coding: utf-8 -*-
"""Número y buscador de las tarjetas del ítem «BlackLabs» de Ajustes.

BLOQUE FIJO: se copia textual en cada módulo.

NÚMERO. El número no va escrito en la sección de cada módulo: sale del lugar que ocupa la tarjeta
dentro del ítem. Todas las secciones cuelgan del ítem con la misma prioridad, y Odoo ordena las
vistas heredadas por prioridad y después por id (`ir_ui_view.py`, `_get_inheriting_views`): el
lugar es el orden en que se instaló cada módulo. El primero que se instaló muestra el 1, el
segundo el 2. Si un módulo se desinstala, los que siguen se corren y no quedan huecos.

BUSCADOR. El buscador de Ajustes solo mira el título del recuadro y las opciones armadas con
`<setting>` (`settings_block.js`, `searchable_setting.js`); las opciones de una tarjeta no lo son.
MEDIDO: al buscar «Timeout» o «Redond» la tarjeta que tiene esa opción no aparecía; solo aparecía
al buscar el nombre del módulo. Por eso cada recuadro del ítem recibe un `<setting>` que no se ve
(`d-none`) y que lleva, como texto para buscar, todos los textos de su tarjeta: al buscar el
nombre de una opción el recuadro queda a la vista, entero y con el texto resaltado. Sin buscar,
la pantalla es la misma.

Lo hacen todos los módulos y el resultado es el mismo: cada uno vuelve a contar desde 1, y el
texto para buscar se agrega una sola vez por recuadro.
"""
from lxml import etree

from odoo import api, models

from ..hooks import ITEM_NOMBRE

TARJETAS = (
    "//app[@name='%s']//*[contains(concat(' ', normalize-space(@class), ' '), ' cfg-num ')]" % ITEM_NOMBRE
)
RECUADROS = "//app[@name='%s']/block" % ITEM_NOMBRE
BUSCAR_CLASE = "cfg-buscar"
YA_TIENE = "./setting[contains(concat(' ', normalize-space(@class), ' '), ' %s ')]" % BUSCAR_CLASE


def texto_para_buscar(recuadro):
    """Los textos de un recuadro en una sola línea, sin los números de tarjeta ni de opción.

    Solo el texto de los elementos: el de los comentarios de la vista no se muestra y no se busca.
    El cliente arma este texto como una plantilla de JavaScript: una barra invertida o un `${`
    escritos en una descripción romperían la pantalla entera de Ajustes, así que no pasan.
    """
    textos = (" ".join(t.split()) for t in recuadro.itertext(etree.Element))
    textos = [t for t in textos if t and not t.isdigit()]
    return " · ".join(textos).replace("\\", " ").replace("${", "$ {")


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    @api.model
    def _get_view(self, view_id=None, view_type="form", **options):
        arch, view = super()._get_view(view_id, view_type, **options)
        if view_type == "form":
            for lugar, tarjeta in enumerate(arch.xpath(TARJETAS), 1):
                tarjeta.text = str(lugar)
            for recuadro in arch.xpath(RECUADROS):
                if recuadro.xpath(YA_TIENE):
                    continue
                texto = texto_para_buscar(recuadro)
                if texto:
                    etree.SubElement(recuadro, "setting", {"class": "d-none " + BUSCAR_CLASE, "string": texto})
        return arch, view
