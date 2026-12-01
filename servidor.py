#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
API de pago x402 REAL de Olys — servidor HTTP público (equivalente fiel al
artifact "api-de-pago-real").

- Sin cabecera X-PAYMENT: responde HTTP 402 real con los datos de pago x402.
- Con cabecera X-PAYMENT: verifica con el facilitador PayAI (/verify),
  liquida (/settle) y solo entonces entrega el dato real.
- Los pagos van directo a la dirección de Olys en la cadena Base (USDC).
- Este servidor NO custodia nada y NUNCA pide ni guarda las 12 palabras
  ni ninguna clave privada.

Endpoints:
  GET /                                   Página de presentación (español)
  GET /estado                             Dirección de cobro, saldos reales, facilitador, historial
  GET /dolar                              Precio del dólar en MXN — $0.02 USDC
  GET /verificar-direccion?direccion=0x…  Verificación de dirección en Base — $0.03 USDC
  GET /clima                              Clima actual de Ramos Arizpe — $0.05 USDC
  GET /reentrega?tx=0x…                  Vuelve a entregar el dato de un pago ya liquidado
  GET /salud                              {"ok": true}

Solo librería estándar de Python. Sin cuentas, sin claves, sin dinero
gastado por el servidor.
"""

import base64
import hashlib
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- constantes
PAY_TO = "0xba06852ab9f90ba65e51ba7b97a771adc1270466"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
NETWORK = "base"
SCHEME = "exact"
X402_VERSION = 1
MAX_TIMEOUT_SECONDS = 300
FACILITATOR = "https://facilitator.payai.network"
RPC_BASE = "https://mainnet.base.org"
PUERTO = int(os.environ.get("PORT", 8080))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PAGOS_FILE = os.path.join(BASE_DIR, "pagos.json")
_lock = threading.Lock()

RECURSOS = {
    "dolar": {
        "monto": "20000",
        "precio_usd": "0.02",
        "descripcion": "Precio del dólar en pesos mexicanos (USD/MXN), actualizado.",
    },
    "direccion": {
        "monto": "30000",
        "precio_usd": "0.03",
        "descripcion": "Verificación de una dirección en la red Base: saldos de ETH y USDC, si es contrato y número de transacciones.",
    },
    "clima": {
        "monto": "50000",
        "precio_usd": "0.05",
        "descripcion": "Clima actual de Ramos Arizpe, Coahuila: temperatura, humedad, viento y condición.",
    },
}

RAZONES_ES = {
    "invalid_exact_evm_signature": "La firma del pago no es válida.",
    "invalid_signature": "La firma del pago no es válida.",
    "insufficient_funds": "La billetera no tiene fondos suficientes.",
    "invalid_exact_evm_amount": "El monto del pago no coincide con el precio.",
    "invalid_amount": "El monto del pago no coincide con el precio.",
    "invalid_exact_evm_recipient": "El pago no va dirigido a la dirección de cobro correcta.",
    "invalid_recipient": "El pago no va dirigido a la dirección de cobro correcta.",
    "invalid_exact_evm_network": "El pago no es de la red Base.",
    "invalid_network": "El pago no es de la red Base.",
    "invalid_exact_evm_expiration": "El pago venció (pasaron los 300 segundos).",
    "expired": "El pago venció (pasaron los 300 segundos).",
    "invalid_exact_evm_nonce": "La constancia de pago ya se usó o no es válida.",
}

# ---------------------------------------------------------------- utilidades
def ahora_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def http_get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "api-de-pago-x402/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_json(url, cuerpo, timeout=20):
    data = json.dumps(cuerpo).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", "User-Agent": "api-de-pago-x402/1.0"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cargar_pagos():
    try:
        with open(PAGOS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def guardar_pagos(pagos):
    with open(PAGOS_FILE, "w", encoding="utf-8") as f:
        json.dump(pagos, f, ensure_ascii=False, indent=2)


def rpc_base(metodo, params):
    return http_post_json(
        RPC_BASE,
        {"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params},
        timeout=20,
    )


def saldo_usdc_eth(direccion):
    """Devuelve (usdc, eth) como números decimales, leyendo la cadena Base."""
    bal_eth_hex = rpc_base("eth_getBalance", [direccion, "latest"])["result"]
    eth = int(bal_eth_hex, 16) / 1e18
    data = "0x70a08231" + direccion[2:].lower().rjust(64, "0")
    bal_usdc_hex = rpc_base(
        "eth_call",
        [{"to": USDC_BASE, "data": data}, "latest"],
    )["result"]
    usdc = int(bal_usdc_hex, 16) / 1e6
    return usdc, eth


# ---------------------------------------------------------------- datos reales
def dato_dolar():
    r = http_get_json("https://open.er-api.com/v6/latest/USD")
    return {
        "recurso": "dolar",
        "precio_mxn": r["rates"]["MXN"],
        "moneda": "MXN",
        "fecha": r.get("time_last_update_utc", ahora_iso()),
        "fuente": "open.er-api.com",
    }


def dato_clima():
    url = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude=25.5439&longitude=-100.9575"
        "&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m"
        "&timezone=America%2FMonterrey"
    )
    r = http_get_json(url)
    c = r["current"]
    return {
        "recurso": "clima",
        "lugar": "Ramos Arizpe, Coahuila",
        "temperatura_c": c["temperature_2m"],
        "humedad_pct": c["relative_humidity_2m"],
        "viento_kmh": c["wind_speed_10m"],
        "codigo_clima": c["weather_code"],
        "hora": c["time"],
        "fuente": "api.open-meteo.com",
    }


def dato_direccion(direccion):
    bal_eth_hex = rpc_base("eth_getBalance", [direccion, "latest"])["result"]
    codigo = rpc_base("eth_getCode", [direccion, "latest"])["result"]
    txs_hex = rpc_base("eth_getTransactionCount", [direccion, "latest"])["result"]
    data = "0x70a08231" + direccion[2:].lower().rjust(64, "0")
    bal_usdc_hex = rpc_base(
        "eth_call", [{"to": USDC_BASE, "data": data}, "latest"]
    )["result"]
    return {
        "recurso": "direccion",
        "direccion": direccion,
        "saldo_eth": int(bal_eth_hex, 16) / 1e18,
        "saldo_usdc": int(bal_usdc_hex, 16) / 1e6,
        "es_contrato": codigo not in ("0x", "0x0"),
        "transacciones": int(txs_hex, 16),
        "red": "base",
        "fuente": "mainnet.base.org",
    }


def buscar_dato(recurso, direccion=None):
    if recurso == "dolar":
        return dato_dolar()
    if recurso == "clima":
        return dato_clima()
    if recurso == "direccion":
        return dato_direccion(direccion)
    raise ValueError("recurso desconocido")


# ---------------------------------------------------------------- x402
def requisito(recurso, url_recurso):
    info = RECURSOS[recurso]
    return {
        "scheme": SCHEME,
        "network": NETWORK,
        "maxAmountRequired": info["monto"],
        "resource": url_recurso,
        "description": info["descripcion"],
        "mimeType": "application/json",
        "payTo": PAY_TO,
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "asset": USDC_BASE,
        "extra": {"name": "USD Coin", "version": "2"},
    }


def cuerpo_402(recurso, url_recurso):
    return {
        "x402Version": X402_VERSION,
        "error": "X-PAYMENT header is required",
        "accepts": [requisito(recurso, url_recurso)],
    }


def traducir_razon(razon):
    if not razon:
        return "El pago no fue aceptado."
    return RAZONES_ES.get(razon, "El pago no fue aceptado: %s." % razon)


def verificar_y_liquidar(payload, req):
    """Verify -> settle con el facilitador PayAI. Devuelve (tx_hash, error_es)."""
    cuerpo = {
        "x402Version": X402_VERSION,
        "paymentPayload": payload,
        "paymentRequirements": req,
    }
    ver = http_post_json(FACILITATOR + "/verify", cuerpo)
    if not ver.get("isValid"):
        return None, traducir_razon(ver.get("invalidReason"))
    liq = http_post_json(FACILITATOR + "/settle", cuerpo)
    if not liq.get("success"):
        return None, traducir_razon(liq.get("errorReason") or liq.get("error"))
    tx = liq.get("transaction")
    if isinstance(tx, dict):
        tx = tx.get("hash") or tx.get("transactionHash")
    if not tx:
        return None, "El pago se verificó pero no se pudo confirmar la liquidación."
    return str(tx), None


# ---------------------------------------------------------------- HTTP
class Manejador(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # registro sencillo en stdout
        print("[%s] %s" % (ahora_iso(), fmt % args), flush=True)

    # -- helpers de respuesta
    def _responder(self, codigo, cuerpo, tipo="application/json"):
        if isinstance(cuerpo, (dict, list)):
            cuerpo = json.dumps(cuerpo, ensure_ascii=False).encode("utf-8")
        elif isinstance(cuerpo, str):
            cuerpo = cuerpo.encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo + "; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(cuerpo)

    def _url_recurso(self, ruta):
        proto = self.headers.get("X-Forwarded-Proto")
        host = self.headers.get("Host", "localhost:%d" % PUERTO)
        if not proto:
            proto = "https" if ("trycloudflare.com" in host or "lhr.life" in host) else "http"
        return "%s://%s%s" % (proto, host, ruta)

    # -- rutas
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        ruta = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

        if ruta == "/":
            return self._responder(200, PAGINA, "text/html")
        if ruta == "/salud":
            return self._responder(200, {"ok": True})
        if ruta == "/estado":
            return self._estado()
        if ruta == "/reentrega":
            return self._reentrega(query)
        if ruta == "/dolar":
            return self._recurso("dolar")
        if ruta == "/clima":
            return self._recurso("clima")
        if ruta == "/verificar-direccion":
            return self._recurso("direccion", query)
        self._responder(404, {"error": "Ruta no encontrada. Rutas: /dolar, /verificar-direccion, /clima, /estado."})

    def _estado(self):
        try:
            usdc, eth = saldo_usdc_eth(PAY_TO)
        except Exception as e:
            usdc, eth = None, None
            print("estado: no se pudo leer saldos:", e, flush=True)
        try:
            soportados = http_get_json(FACILITATOR + "/supported", timeout=10)
            if isinstance(soportados, dict):
                soportados = soportados.get("kinds", soportados)
            listo = any(
                isinstance(k, dict)
                and k.get("network") == NETWORK
                and k.get("scheme") == SCHEME
                for k in (soportados or [])
            )
        except Exception as e:
            listo = False
            print("estado: no se pudo consultar facilitador:", e, flush=True)
        pagos = cargar_pagos()
        total = sum(int(p.get("montoAtomico", 0)) for p in pagos) / 1e6
        self._responder(
            200,
            {
                "direccion_cobro": PAY_TO,
                "red": NETWORK,
                "moneda": "USDC",
                "saldo_usdc": usdc,
                "saldo_eth": eth,
                "facilitador_listo": listo,
                "facilitador": FACILITATOR,
                "total_cobrado_usdc": total,
                "pagos": pagos,
            },
        )

    def _reentrega(self, query):
        tx = (query.get("tx") or [""])[0]
        if not tx:
            return self._responder(400, {"error": "Falta el parámetro ?tx= con el hash de la transacción."})
        pagos = cargar_pagos()
        for p in pagos:
            if p.get("txHash") == tx:
                if p.get("dato"):
                    return self._responder(200, {"reentrega": True, "txHash": tx, "dato": p["dato"]})
                try:
                    dato = buscar_dato(p["recurso"], p.get("direccion"))
                except Exception as e:
                    return self._responder(502, {"error": "No se pudo obtener el dato ahora mismo: %s" % e, "txHash": tx})
                p["dato"] = dato
                with _lock:
                    guardar_pagos(pagos)
                return self._responder(200, {"reentrega": True, "txHash": tx, "dato": dato})
        return self._responder(404, {"error": "No hay un pago registrado con ese hash."})

    def _recurso(self, recurso, query=None):
        ruta = self.path.split("?")[0]
        url_recurso = self._url_recurso(ruta + (("?" + urllib.parse.urlencode(
            {k: v[0] for k, v in (query or {}).items()})) if query else ""))
        direccion = None
        if recurso == "direccion":
            direccion = ((query or {}).get("direccion") or [""])[0]
            if not re.fullmatch(r"0x[0-9a-fA-F]{40}", direccion or ""):
                return self._responder(
                    400,
                    {"error": "Falta una dirección válida: usa ?direccion=0x… con 40 caracteres hexadecimales."},
                )

        comprobante_b64 = self.headers.get("X-PAYMENT")
        if not comprobante_b64:
            # Sin pago: HTTP 402 real con los datos de pago x402.
            return self._responder(402, cuerpo_402(recurso, url_recurso))

        # Pago repetido: no cobrar dos veces, entregar el dato ya pagado.
        with _lock:
            pagos = cargar_pagos()
            for p in pagos:
                if p.get("comprobante") == comprobante_b64 and p.get("dato"):
                    return self._responder(200, {"dato": p["dato"], "txHash": p["txHash"], "ya_pagado": True})

        try:
            payload = json.loads(base64.b64decode(comprobante_b64).decode("utf-8"))
        except Exception:
            return self._responder(402, {"error": "La constancia de pago (X-PAYMENT) no se pudo leer."})

        # Validación básica antes de llamar al facilitador.
        try:
            aut = payload["payload"]["authorization"]
            if payload.get("network") != NETWORK or payload.get("scheme") != SCHEME:
                return self._responder(402, {"error": "El pago debe ser de la red Base con el esquema exact."})
            if aut.get("to", "").lower() != PAY_TO.lower():
                return self._responder(402, {"error": "El pago no va dirigido a la dirección de cobro correcta."})
            if str(aut.get("value")) != RECURSOS[recurso]["monto"]:
                return self._responder(
                    402,
                    {"error": "El monto del pago no coincide con el precio: debe ser %s unidades atómicas de USDC ($%s USD)."
                     % (RECURSOS[recurso]["monto"], RECURSOS[recurso]["precio_usd"])},
                )
        except (KeyError, TypeError, AttributeError):
            return self._responder(402, {"error": "La constancia de pago no tiene el formato x402 esperado."})

        req = requisito(recurso, url_recurso)
        try:
            tx_hash, error = verificar_y_liquidar(payload, req)
        except Exception as e:
            print("facilitador falló:", e, flush=True)
            return self._responder(502, {"error": "No se pudo verificar el pago con el facilitador. Inténtalo de nuevo."})
        if error:
            return self._responder(402, {"error": error, "pago_aceptado": False, "cobrado": False})

        pagador = aut.get("from", "")
        try:
            dato = buscar_dato(recurso, direccion)
        except Exception as e:
            # El pago YA se cobró pero el dato falló: guardarlo para reentrega.
            with _lock:
                pagos = cargar_pagos()
                pagos.append(
                    {
                        "recurso": recurso,
                        "montoAtomico": RECURSOS[recurso]["monto"],
                        "pagador": pagador,
                        "txHash": tx_hash,
                        "comprobante": comprobante_b64,
                        "direccion": direccion,
                        "fecha": ahora_iso(),
                        "dato": None,
                    }
                )
                guardar_pagos(pagos)
            return self._responder(
                502,
                {
                    "error": "Tu pago se cobró, pero el dato no se pudo obtener ahora mismo. "
                             "Guarda tu hash %s y vuelve a pedirlo en /reentrega?tx=%s sin volver a pagar." % (tx_hash, tx_hash),
                    "txHash": tx_hash,
                },
            )

        with _lock:
            pagos = cargar_pagos()
            pagos.append(
                {
                    "recurso": recurso,
                    "montoAtomico": RECURSOS[recurso]["monto"],
                    "pagador": pagador,
                    "txHash": tx_hash,
                    "comprobante": comprobante_b64,
                    "direccion": direccion,
                    "fecha": ahora_iso(),
                    "dato": dato,
                }
            )
            guardar_pagos(pagos)
        return self._responder(200, {"dato": dato, "txHash": tx_hash, "pagado_usd": RECURSOS[recurso]["precio_usd"]})


PAGINA = """<!DOCTYPE html>
<html lang="es">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>API de pago — x402 real</title>
<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:2em auto;padding:0 1em;line-height:1.6;color:#222}
h1{font-size:1.5em}code{background:#f2f2f2;padding:.1em .35em;border-radius:4px}
.aviso{background:#fff3cd;border:1px solid #e6c200;padding:.8em 1em;border-radius:8px}
table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:.4em .7em;text-align:left}</style></head>
<body>
<h1>API de pago — x402 real</h1>
<p>Esta API cobra por cada dato con USDC en la red Base, usando el protocolo x402.
Pides el dato, el servidor responde <b>402 Pago requerido</b> con los datos del pago,
pagas con tu billetera y recibes el dato.</p>
<div class="aviso"><b>⚠️ Aquí se mueve dinero de verdad.</b> Los pagos son en USDC real
y no se pueden devolver. Prueba solo con los montos mínimos. Nunca compartas
tus 12 palabras ni ninguna clave: esta API solo usa una dirección pública para recibir.</div>
<h2>Precios por consulta</h2>
<table><tr><th>Dato</th><th>Precio</th><th>Endpoint</th></tr>
<tr><td>Precio del dólar en pesos</td><td>$0.02 USDC</td><td><code>GET /dolar</code></td></tr>
<tr><td>Verificar una dirección en Base</td><td>$0.03 USDC</td><td><code>GET /verificar-direccion?direccion=0x…</code></td></tr>
<tr><td>Clima de Ramos Arizpe</td><td>$0.05 USDC</td><td><code>GET /clima</code></td></tr></table>
<h2>Cómo se usa</h2>
<p>1. Pide el dato sin pagar: <code>curl https://ESTA-URL/dolar</code><br>
2. Recibes un <b>HTTP 402</b> con los datos del pago (dirección, monto, USDC, red Base).<br>
3. Pagas con tu billetera (por ejemplo con un cliente x402) y repites la llamada
con la constancia en la cabecera <code>X-PAYMENT</code>.<br>
4. Recibes el dato con el hash de la transacción.</p>
<p>Estado y saldos: <code>GET /estado</code> · Reentrega de un pago ya cobrado: <code>GET /reentrega?tx=0x…</code></p>
<p>La dirección que recibe los pagos es <code>0xba06852ab9f90ba65e51ba7b97a771adc1270466</code> (USDC, red Base).</p>
</body></html>
"""


if __name__ == "__main__":
    servidor = ThreadingHTTPServer(("0.0.0.0", PUERTO), Manejador)
    print("API de pago x402 escuchando en puerto %d" % PUERTO, flush=True)
    servidor.serve_forever()
