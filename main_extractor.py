from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import quote_plus, unquote, urlparse

import requests
from supabase import Client, create_client

OUTPUT_JSON = "urls_con_ean_verificado.json"
OUTPUT_TXT = "urls_verificadas.txt"
PRINT_LOCK = threading.Lock()

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}

MARCAS_PROPIAS_EXCLUIR = {
    "CARREFOUR", "DIA", "DÍA", "GREAT VALUE", "BELL'S", "BELLS",
    "PRIMER PRECIO", "CHECKS", "ARO", "SIN MARCA", "GENERICO",
}

DOMINIOS_IGNORAR = {
    "google.com", "google.com.ar", "duckduckgo.com", "bing.com", "yahoo.com",
    "yimg.com", "mercadolibre.com.ar", "mercadolibre.com", "youtube.com",
    "facebook.com", "instagram.com", "tiktok.com", "wikipedia.org",
    "amazon.com", "ebay.com", "pinterest.com", "preciosclaros.gob.ar",
    "argentina.gob.ar", "vtex.com", "whatsapp.com", "twitter.com", "x.com",
    "linkedin.com", "apple.com", "tiendanube.com", "mitiendanube.com",
}

EXTENSIONES_IGNORAR = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".xml", ".xls", ".xlsx", ".csv")


def obtener_cliente_supabase() -> Optional[Client]:
    url = os.getenv("SUPABASE_URL", "").strip()
    key = os.getenv("SUPABASE_KEY", "").strip() or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url or not key:
        return None
    return create_client(url, key)


def limpiar_netloc(netloc: str) -> str:
    limpio = netloc.strip().lower()
    if ":" in limpio:
        limpio = limpio.split(":")[0]
    return limpio


def extraer_dominio(url: str) -> str:
    try:
        return limpiar_netloc(urlparse(url.strip()).netloc)
    except Exception:
        return ""


def dominio_raiz(netloc: str) -> str:
    limpio = limpiar_netloc(netloc).removeprefix("www.")
    partes = limpio.split(".")
    if len(partes) >= 3 and partes[-2] in {"com", "net", "org", "gob", "edu"}:
        return ".".join(partes[-3:])
    if len(partes) >= 2:
        return ".".join(partes[-2:])
    return limpio


def limpiar_url(url: str) -> str:
    """Elimina fragmentos # y parámetros de tracking innecesarios conservando la ruta real."""
    parsed = urlparse(url.strip())
    if not parsed.scheme.startswith("http") or not parsed.netloc:
        return ""
    netloc = limpiar_netloc(parsed.netloc)
    ruta = parsed.path or "/"
    if parsed.query and not any(
        k in parsed.query.lower() for k in ("utm_", "gclid=", "fbclid=", "srsltid=")
    ):
        return f"{parsed.scheme}://{netloc}{ruta}?{parsed.query}"
    return f"{parsed.scheme}://{netloc}{ruta}"


def es_url_candidata_valida(url: str, excluir_raices: Set[str]) -> bool:
    dom = extraer_dominio(url)
    if not dom or "." not in dom:
        return False
    raiz = dominio_raiz(dom)
    if raiz in excluir_raices or raiz in DOMINIOS_IGNORAR:
        return False
    if not (raiz.endswith(".ar") or raiz.endswith(".com")):
        return False
    path_lower = urlparse(url).path.lower()
    if path_lower in ("", "/") or path_lower.endswith(EXTENSIONES_IGNORAR):
        return False
    return True


def cargar_urls_conocidas() -> Set[str]:
    conocidas = set()
    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
                for u_item in data.get("todas_las_urls_verificadas", []):
                    u = u_item.get("url")
                    if u:
                        conocidas.add(u.strip())
        except Exception as e:
            print(f"[Aviso] Error leyendo {OUTPUT_JSON}: {e}")

    if os.path.exists(OUTPUT_TXT):
        try:
            with open(OUTPUT_TXT, "r", encoding="utf-8") as f:
                for line in f:
                    u = line.strip()
                    if u:
                        conocidas.add(u)
        except Exception as e:
            print(f"[Aviso] Error leyendo {OUTPUT_TXT}: {e}")

    try:
        os.makedirs("/tmp", exist_ok=True)
        with open("/tmp/urls_ya_conocidas.txt", "w", encoding="utf-8") as f:
            for u in sorted(conocidas):
                f.write(u + "\n")
        print(f"[Init] {len(conocidas)} URLs ya conocidas cargadas y guardadas en /tmp/urls_ya_conocidas.txt")
    except Exception as e:
        print(f"[Aviso] No se pudo escribir /tmp/urls_ya_conocidas.txt: {e}")

    return conocidas


# ==============================================================================
# 1. SELECCIÓN DE EANS DESDE SUPABASE (CATALOGO_COMPLETO Y PRODUCTOS_VALIDOS)
# ==============================================================================
def obtener_eans_muestra(cantidad: int = 40) -> Tuple[List[Dict[str, str]], Set[str]]:
    sb = obtener_cliente_supabase()
    if not sb:
        raise RuntimeError("No se encontró SUPABASE_URL o SUPABASE_KEY en el entorno.")

    print("[Supabase] Obteniendo store_urls existentes desde 'productos_validos'...")
    stores_existentes: Set[str] = set()
    try:
        offset = 0
        limit = 1000
        while True:
            resp = sb.table("productos_validos").select("store_url").range(offset, offset + limit - 1).execute()
            rows = resp.data or []
            if not rows:
                break
            for r in rows:
                s_url = r.get("store_url")
                if s_url:
                    dom = extraer_dominio(s_url)
                    raiz = dominio_raiz(dom)
                    if raiz:
                        stores_existentes.add(raiz)
            if len(rows) < limit:
                break
            offset += limit
    except Exception as e:
        print(f"[Supabase Aviso] Error obteniendo productos_validos: {e}")

    print("[Supabase] Obteniendo EANs de 13 dígitos desde 'catalogo_completo' (todos los rubros)...")
    pool: List[Dict[str, str]] = []
    seen_eans: Set[str] = set()
    try:
        offset = 0
        limit = 1000
        fetched_total = 0
        while fetched_total < 50000:
            resp = sb.table("catalogo_completo").select("ean, nombre, marca, cat1, cat2").range(offset, offset + limit - 1).execute()
            rows = resp.data or []
            if not rows:
                break
            for r in rows:
                ean = str(r.get("ean") or "").strip()
                if len(ean) != 13 or ean in seen_eans:
                    continue
                marca = str(r.get("marca") or "").strip()
                if not marca:
                    continue
                marca_up = marca.upper()
                if any(mp in marca_up for mp in MARCAS_PROPIAS_EXCLUIR):
                    continue
                nombre = str(r.get("nombre") or "").strip()
                cat1 = str(r.get("cat1") or "").strip()
                cat2 = str(r.get("cat2") or "").strip()

                seen_eans.add(ean)
                pool.append({
                    "ean": ean,
                    "nombre": nombre,
                    "marca": marca,
                    "cat1": cat1,
                    "rubro": f"{cat1} > {cat2}" if cat1 and cat2 else (cat1 or cat2 or "General"),
                })
            if len(rows) < limit:
                break
            offset += limit
            fetched_total += len(rows)
    except Exception as e:
        print(f"[Supabase Error] Error consultando catalogo_completo: {e}")

    random.shuffle(pool)
    print(f"[Supabase] Se obtuvieron {len(pool)} EANs candidatos válidos.")
    return pool[:cantidad], stores_existentes


# ==============================================================================
# 2. BUSCADOR WEB POR EAN EXACTO (YAHOO AR CON SESIÓN Y FALLBACK)
# ==============================================================================
def crear_sesion_busqueda() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS_HTTP)
    try:
        s.get("https://ar.search.yahoo.com/", timeout=10)
    except Exception:
        pass
    return s


def buscar_urls_por_ean(sesion: requests.Session, ean: str) -> Tuple[List[str], str]:
    urls_raw: List[str] = []
    consultas = [f'"{ean}"', ean]
    diagnostico = "ERR"

    for q_idx, consulta in enumerate(consultas):
        url_search = f"https://ar.search.yahoo.com/search?p={quote_plus(consulta)}"
        try:
            resp = sesion.get(url_search, timeout=12)
            diagnostico = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                for enc in re.findall(r"RU=([^/\"'&]+)", resp.text):
                    dec = unquote(enc)
                    if dec.startswith("http"):
                        urls_raw.append(dec)
                for u in re.findall(r'href="(https?://[^"]+)"', resp.text):
                    if "yahoo.com" not in u and "yimg.com" not in u:
                        urls_raw.append(u)
                if urls_raw:
                    break
            elif resp.status_code in (429, 500, 502, 503) and q_idx == 0:
                time.sleep(3.5)
                continue
        except Exception as e:
            diagnostico = f"ERR({type(e).__name__})"

    return urls_raw, f"{diagnostico} ({len(urls_raw)} raw)"


# ==============================================================================
# 3. INSPECCIÓN REAL DE CADA URL (VERIFICA EAN EN HTML + PLATAFORMA + UBICACIÓN)
# ==============================================================================
def detectar_plataforma(html_lower: str, headers_lower: str) -> str:
    if "vtex" in headers_lower or "vtexassets.com" in html_lower or "vteximg.com.br" in html_lower or "vtex-" in html_lower:
        return "VTEX"
    if "mitiendanube.com" in html_lower or "tiendanube.com" in html_lower or "d26lpennugtm8s.cloudfront.net" in html_lower:
        return "Tienda Nube"
    if "woocommerce" in html_lower or "wp-content/plugins/woocommerce" in html_lower:
        return "WooCommerce"
    if "cdn.shopify.com" in html_lower or "shopify.theme" in html_lower:
        return "Shopify"
    if "magento_" in html_lower or "mage/cookies" in html_lower or "varien" in html_lower:
        return "Magento"
    if "prestashop" in html_lower:
        return "PrestaShop"
    if "__next_data__" in html_lower or "/_next/static" in html_lower:
        return "Next.js / React"
    return "A medida / Otro"


def analizar_ubicacion_ean(html_raw: str, ean: str) -> List[str]:
    ubicaciones: List[str] = []

    bloques_jsonld = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if any(ean in b for b in bloques_jsonld):
        ubicaciones.append("JSON-LD (Schema.org)")

    metas = re.findall(r"<meta[^>]+>", html_raw, flags=re.IGNORECASE)
    if any(ean in m for m in metas):
        ubicaciones.append("Meta tag")

    sin_scripts = re.sub(
        r"<(script|style)[^>]*>.*?</\1>",
        " ",
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    texto_visible = re.sub(r"<[^>]+>", " ", sin_scripts)
    if ean in texto_visible:
        ubicaciones.append("Texto visible HTML")

    scripts_todos = re.findall(
        r"<script[^>]*>(.*?)</script>",
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if any(ean in s for s in scripts_todos) and "JSON-LD (Schema.org)" not in ubicaciones:
        ubicaciones.append("Script / Variable JS")

    if not ubicaciones and ean in html_raw:
        ubicaciones.append("Atributo HTML")

    return ubicaciones


def verificar_url_con_ean(
    url: str,
    item_ean: Dict[str, str],
    excluir_raices: Set[str],
) -> Dict[str, Any]:
    resultado: Dict[str, Any] = {
        "url": url,
        "dominio": extraer_dominio(url),
        "dominio_raiz": dominio_raiz(extraer_dominio(url)),
        "ean_buscado": item_ean["ean"],
        "producto_referencia": item_ean["nombre"],
        "rubro": item_ean["rubro"],
        "ean_presente_en_html": False,
        "ubicacion_ean": [],
        "plataforma": "",
        "tiene_precio_visible": False,
        "http_status": 0,
    }

    try:
        resp = requests.get(url, headers=HEADERS_HTTP, timeout=14)
        resultado["http_status"] = resp.status_code
        url_final = limpiar_url(resp.url) or url
        dom_final = extraer_dominio(url_final)
        raiz_final = dominio_raiz(dom_final)

        if raiz_final in excluir_raices or raiz_final in DOMINIOS_IGNORAR:
            return resultado

        resultado["url"] = url_final
        resultado["dominio"] = dom_final
        resultado["dominio_raiz"] = raiz_final

        if resp.status_code != 200:
            return resultado

        html_raw = resp.text
        ean = item_ean["ean"]

        if ean not in html_raw:
            with PRINT_LOCK:
                print(f"  [sin-ean] {dom_final} -> HTTP 200 pero el código {ean} no está en el HTML")
            return resultado

        html_lower = html_raw.lower()
        headers_lower = " ".join(f"{k}:{v}" for k, v in resp.headers.items()).lower()

        ubicaciones = analizar_ubicacion_ean(html_raw, ean)
        plataforma = detectar_plataforma(html_lower, headers_lower)
        tiene_precio = bool(re.search(r"\$\s*\d[\d\.,]*", html_raw)) or ('"price"' in html_lower)

        resultado["ean_presente_en_html"] = True
        resultado["ubicacion_ean"] = ubicaciones
        resultado["plataforma"] = plataforma
        resultado["tiene_precio_visible"] = tiene_precio

        with PRINT_LOCK:
            print(
                f"  [OK EAN] {url_final}\n"
                f"           Tienda: {raiz_final} | Plataforma: {plataforma} | "
                f"EAN en: {', '.join(ubicaciones)} | Precio: {'SÍ' if tiene_precio else 'NO'}"
            )
    except Exception as e:
        with PRINT_LOCK:
            print(f"  [error ] {resultado['dominio']} -> {type(e).__name__}")

    return resultado


def guardar_atomico_texto(ruta_destino: str, contenido: str) -> None:
    tmp_path = f"{ruta_destino}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(contenido)
        f.flush()
        os.fsync(f.fileno())
    for _ in range(10):
        try:
            os.replace(tmp_path, ruta_destino)
            return
        except PermissionError:
            time.sleep(0.25)
    os.replace(tmp_path, ruta_destino)


def enviar_notificacion_telegram(
    token: str,
    chat_id: str,
    nuevas_count: int,
    total_urls: int,
    total_tiendas: int,
    urls_verificadas: List[Dict[str, Any]],
) -> None:
    if not token or not chat_id or nuevas_count == 0:
        return

    tiendas_corrida = defaultdict(int)
    for item in urls_verificadas:
        raiz = item["dominio_raiz"]
        tiendas_corrida[raiz] += 1

    desglose_lines = []
    for dom, count in sorted(tiendas_corrida.items(), key=lambda x: x[1], reverse=True):
        desglose_lines.append(f"• <b>{dom}</b>: {count} URL(s)")

    muestras = [item["url"] for item in urls_verificadas[:5]]
    muestras_str = "\n".join(f"🔗 {u}" for u in muestras)

    mensaje = (
        f"🚨 <b>Extractor de URLs por EAN - Nuevas URLs encontradas</b>\n\n"
        f"📊 <b>Resumen de la corrida:</b>\n"
        f"• Nuevas URLs verificadas: <b>{nuevas_count}</b>\n"
        f"• Total acumulado URLs: <b>{total_urls}</b>\n"
        f"• Total acumulado Tiendas: <b>{total_tiendas}</b>\n\n"
        f"🛒 <b>Desglose de tiendas (esta corrida):</b>\n"
        + ("\n".join(desglose_lines) if desglose_lines else "Ninguna") + "\n\n"
        f"🌐 <b>Ejemplos de URLs nuevas (hasta 5):</b>\n"
        + (muestras_str if muestras_str else "Ninguna")
    )

    url_api = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": mensaje,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url_api, json=payload, timeout=10)
        if resp.status_code == 200:
            print("[Telegram] Notificación enviada exitosamente.")
        else:
            print(f"[Telegram Aviso] Error al enviar notificación: HTTP {resp.status_code} - {resp.text}")
    except Exception as e:
        print(f"[Telegram Error] Excepción al enviar notificación: {e}")


# ==============================================================================
# 4. ORQUESTACIÓN PRINCIPAL (ACUMULATIVA + ESCRITURA ATÓMICA)
# ==============================================================================
def main() -> None:
    try:
        cant = int(os.getenv("CANTIDAD_EANS", "40").strip())
    except ValueError:
        cant = 40

    try:
        max_workers = int(os.getenv("VERIFICATION_WORKERS", "5").strip())
    except ValueError:
        max_workers = 5

    try:
        pause_min = float(os.getenv("YAHOO_PAUSE_MIN", "3.0").strip())
    except ValueError:
        pause_min = 3.0

    try:
        pause_max = float(os.getenv("YAHOO_PAUSE_MAX", "6.0").strip())
    except ValueError:
        pause_max = 6.0

    print(f"\n[0/3] Cargando URLs ya conocidas de {OUTPUT_JSON} y {OUTPUT_TXT}...")
    urls_conocidas = cargar_urls_conocidas()

    print(f"\n[1/3] Seleccionando {cant} EANs desde Supabase...")
    muestra, ya_conocidos = obtener_eans_muestra(cantidad=cant)
    print(f"      Cadenas ya scrapeadas en productos_validos (omitidas): {len(ya_conocidos)} dominios")

    urls_candidatas: Dict[str, Dict[str, str]] = {}
    sesion = crear_sesion_busqueda()

    print(f"\n[2/3] Buscando {len(muestra)} EANs exactos en la web...")
    for idx, item in enumerate(muestra, 1):
        urls_raw, diag = buscar_urls_por_ean(sesion, item["ean"])
        nuevas_en_paso = 0
        for u_raw in urls_raw:
            u_limpia = limpiar_url(u_raw)
            if not u_limpia or not es_url_candidata_valida(u_limpia, ya_conocidos):
                continue
            if u_limpia in urls_conocidas:
                continue
            if u_limpia not in urls_candidatas:
                urls_candidatas[u_limpia] = item
                nuevas_en_paso += 1

        print(
            f"      ({idx}/{len(muestra)}) [{item['cat1']}] {item['ean']} "
            f"({item['nombre'][:25]}...) | {diag} | +{nuevas_en_paso} URLs nuevas (Total candidatas: {len(urls_candidatas)})"
        )
        if idx < len(muestra):
            time.sleep(random.uniform(pause_min, pause_max))

    print(f"\n[3/3] Entrando a {len(urls_candidatas)} URLs candidatas nuevas en paralelo (workers: {max_workers})...")
    urls_verificadas: List[Dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futuros = {
            pool.submit(verificar_url_con_ean, url, item, ya_conocidos): url
            for url, item in urls_candidatas.items()
        }
        for fut in as_completed(futuros):
            res = fut.result()
            if res["ean_presente_en_html"]:
                urls_verificadas.append(res)

    tiendas_previas_map: Dict[str, Dict[str, Any]] = {}
    urls_previas_map: Dict[str, Dict[str, Any]] = {}
    total_eans_previos = 0
    total_candidatas_previas = 0

    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                data_prev = json.load(f)
            total_eans_previos = int(data_prev.get("total_eans_buscados", 0))
            total_candidatas_previas = int(data_prev.get("total_urls_candidatas_visitadas", 0))
            for u_item in data_prev.get("todas_las_urls_verificadas", []):
                if u_item.get("url"):
                    urls_previas_map[u_item["url"]] = u_item
            for t_item in data_prev.get("tiendas_agrupadas", []):
                if t_item.get("dominio"):
                    tiendas_previas_map[t_item["dominio"]] = t_item
        except Exception as e:
            print(f"[Aviso] No se pudo leer {OUTPUT_JSON} previo ({e}), se creará desde cero.")

    for item in urls_verificadas:
        urls_previas_map[item["url"]] = item

    todas_urls_combinadas = list(urls_previas_map.values())

    por_tienda: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "dominio": "",
            "plataforma": "",
            "cantidad_urls_verificadas": 0,
            "ubicaciones_ean_detectadas": set(),
            "urls_muestra": [],
            "_urls_vistas": set(),
        }
    )

    for dom_prev, t_prev in tiendas_previas_map.items():
        g = por_tienda[dom_prev]
        g["dominio"] = dom_prev
        g["plataforma"] = t_prev.get("plataforma", "")
        for ub in t_prev.get("ubicaciones_ean_detectadas", []):
            g["ubicaciones_ean_detectadas"].add(ub)
        for m in t_prev.get("urls_muestra", []):
            u_m = m.get("url")
            if u_m and u_m not in g["_urls_vistas"]:
                g["_urls_vistas"].add(u_m)
                g["urls_muestra"].append(m)

    for item in urls_verificadas:
        raiz = item["dominio_raiz"]
        grupo = por_tienda[raiz]
        grupo["dominio"] = raiz
        if item.get("plataforma"):
            grupo["plataforma"] = item["plataforma"]
        for ub in item["ubicacion_ean"]:
            grupo["ubicaciones_ean_detectadas"].add(ub)
        if item["url"] not in grupo["_urls_vistas"]:
            grupo["_urls_vistas"].add(item["url"])
            grupo["urls_muestra"].append({
                "url": item["url"],
                "ean": item["ean_buscado"],
                "producto": item["producto_referencia"],
                "rubro": item["rubro"],
                "ubicacion_ean": item["ubicacion_ean"],
                "tiene_precio_visible": item["tiene_precio_visible"],
            })

    tiendas_ordenadas = []
    for raiz, info in por_tienda.items():
        info.pop("_urls_vistas", None)
        info["ubicaciones_ean_detectadas"] = sorted(info["ubicaciones_ean_detectadas"])
        info["cantidad_urls_verificadas"] = len(info["urls_muestra"])
        tiendas_ordenadas.append(info)

    tiendas_ordenadas.sort(key=lambda x: x["cantidad_urls_verificadas"], reverse=True)

    salida = {
        "total_eans_buscados": total_eans_previos + len(muestra),
        "total_urls_candidatas_visitadas": total_candidatas_previas + len(urls_candidatas),
        "total_urls_con_ean_verificado": len(todas_urls_combinadas),
        "total_tiendas_distintas": len(tiendas_ordenadas),
        "tiendas_agrupadas": tiendas_ordenadas,
        "todas_las_urls_verificadas": todas_urls_combinadas,
    }

    guardar_atomico_texto(OUTPUT_JSON, json.dumps(salida, ensure_ascii=False, indent=2))
    guardar_atomico_texto(
        OUTPUT_TXT,
        "\n".join(u["url"] for u in todas_urls_combinadas) + ("\n" if todas_urls_combinadas else ""),
    )

    print("\n" + "=" * 82)
    print(
        f"NUEVAS EN ESTA CORRIDA: {len(urls_verificadas)} | "
        f"TOTAL ACUMULADO EN JSON: {len(todas_urls_combinadas)} URLs en {len(tiendas_ordenadas)} tiendas"
    )
    for t in tiendas_ordenadas[:25]:
        print(
            f" - {t['dominio']} | Plataforma: {t['plataforma']} | "
            f"URLs con EAN: {t['cantidad_urls_verificadas']} | Dónde: {', '.join(t['ubicaciones_ean_detectadas'])}"
        )
    print(f"\nArchivos actualizados de forma atómica y acumulativa:\n - {OUTPUT_JSON}\n - {OUTPUT_TXT}")
    print("=" * 82)

    if len(urls_verificadas) > 0:
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if bot_token and chat_id:
            print("\n[Telegram] Enviando notificación de nuevas URLs...")
            enviar_notificacion_telegram(
                token=bot_token,
                chat_id=chat_id,
                nuevas_count=len(urls_verificadas),
                total_urls=len(todas_urls_combinadas),
                total_tiendas=len(tiendas_ordenadas),
                urls_verificadas=urls_verificadas,
            )
        else:
            print("\n[Telegram Aviso] Se encontraron URLs nuevas pero TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID no están configurados.")


if __name__ == "__main__":
    main()
