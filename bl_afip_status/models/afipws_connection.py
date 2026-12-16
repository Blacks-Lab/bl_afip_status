import functools
import socket
import ssl

from odoo import api, models

# Posición de `timeout` en pyafipws BaseWS.Conectar(cache, wsdl, proxy, wrapper, cacert, timeout, soap_server).
CONECTAR_TIMEOUT_POSITION = 5


def _bl_no_retry_on_timeout(http):
    """Sin el segundo intento de pysimplesoap cuando venció el tiempo.

    `Httplib2Transport._conn_request` (pysimplesoap/transport.py:111-134), ante cualquier `IOError`, repite el pedido
    bajando a TLS 1.0. Un tiempo vencido también es `IOError`: con ARCA colgado la espera se duplicaba (MEDIDO: dos
    conexiones de 8 s, 16 s en un solo pedido del último número). Ante otro error de protocolo se conserva su vuelta
    atrás tal cual.
    """
    if not hasattr(http, "_conn_request") or not hasattr(http, "ssl_version"):
        return
    transport_cls = type(http)
    base_conn_request = None
    for klass in transport_cls.__mro__[1:]:
        if "_conn_request" in vars(klass):
            base_conn_request = vars(klass)["_conn_request"]
            break
    if base_conn_request is None:
        return

    def _conn_request(conn, request_uri, method, body, headers):
        try:
            return base_conn_request(http, conn, request_uri, method, body, headers)
        except socket.timeout:
            raise
        except (ssl.SSLError, IOError):
            if hasattr(ssl, "PROTOCOL_TLSv1_2") and http.ssl_version == ssl.PROTOCOL_TLSv1_2:
                http.ssl_version = ssl.PROTOCOL_TLSv1
                return transport_cls._conn_request(http, conn, request_uri, method, body, headers)
            raise

    http._conn_request = _conn_request


class AfipwsConnection(models.Model):
    _inherit = "afipws.connection"

    @api.model
    def _get_ws(self, afip_ws):
        """Objeto de pyafipws con la espera acotada al ajuste «Espera máxima».

        adhoc conecta sin pasar tiempo (`ws.Conectar("", wsdl, "")`) y pyafipws usa 30 s de fábrica; además el
        transporte repetía el pedido al vencer el tiempo. MEDIDO con ARCA colgado: 122 s hasta que la venta siguió.
        """
        ws = super()._get_ws(afip_ws)
        timeout = self.env["bl.afip.status"].sudo()._get_param("http_timeout", 8)
        if not ws or not hasattr(ws, "Conectar") or timeout <= 0:
            return ws
        conectar = ws.Conectar

        @functools.wraps(conectar)
        def _conectar_con_espera(*args, **kwargs):
            if len(args) <= CONECTAR_TIMEOUT_POSITION:
                kwargs.setdefault("timeout", timeout)
            result = conectar(*args, **kwargs)
            _bl_no_retry_on_timeout(getattr(getattr(ws, "client", None), "http", None))
            return result

        ws.Conectar = _conectar_con_espera
        return ws
