import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

import requests

ARQUIVO_DADOS = "dados.json"
HEADERS_PADRAO = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}


def agora_brasilia() -> str:
    fuso_brt = timezone(timedelta(hours=-3))
    return datetime.now(fuso_brt).strftime("%d/%m %H:%M")


def formatar_brl(valor) -> str | None:
    try:
        numero = float(valor)
        if numero <= 0:
            return None
        formatado = f"{numero:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"R$ {formatado}"
    except (ValueError, TypeError):
        return None


def resolver_url_final(url: str) -> str:
    if not url or not url.startswith("http"):
        return url
    try:
        resp = requests.get(url, headers=HEADERS_PADRAO, allow_redirects=True, timeout=15)
        return resp.url or url
    except requests.RequestException as exc:
        print(f"  [Aviso] Nao foi possivel expandir URL ({url}): {exc}")
        return url


# ==============================================================================
# 1. MERCADO LIVRE (API PUBLICA POR ID MLB)
# ==============================================================================
def buscar_preco_mercadolivre(link: str) -> dict | None:
    url_final = resolver_url_final(link)

    # Caso 1: URL de catalogo (/p/MLB12345678)
    match_catalogo = re.search(r"/p/(MLB\d+)", url_final, re.IGNORECASE)
    if match_catalogo:
        cat_id = match_catalogo.group(1).upper()
        try:
            r = requests.get(
                f"https://api.mercadolibre.com/products/{cat_id}",
                headers=HEADERS_PADRAO,
                timeout=12,
            )
            if r.ok:
                dados = r.json()
                winner = dados.get("buy_box_winner") or {}
                preco = formatar_brl(winner.get("price"))
                if preco:
                    return {"preco": preco, "nota": ""}
                item_id = winner.get("item_id")
                if item_id:
                    url_final = f"https://api.mercadolibre.com/items/{item_id}"
        except requests.RequestException as exc:
            print(f"  [ML Catalogo] Erro: {exc}")

    # Caso 2: URL de anuncio direto (MLB-1234567890 ou MLB1234567890)
    match_item = re.search(r"(MLB-?\d+)", url_final, re.IGNORECASE)
    if not match_item:
        print(f"  [ML] ID MLB nao encontrado na URL: {url_final}")
        return None

    item_id = match_item.group(1).replace("-", "").upper()
    try:
        r = requests.get(
            f"https://api.mercadolibre.com/items/{item_id}",
            headers=HEADERS_PADRAO,
            timeout=12,
        )
        if not r.ok:
            print(f"  [ML] HTTP {r.status_code} ao consultar {item_id}")
            return None
        dados = r.json()
        preco = formatar_brl(dados.get("price"))
        if preco:
            return {"preco": preco, "nota": ""}
    except requests.RequestException as exc:
        print(f"  [ML] Erro ao consultar {item_id}: {exc}")

    return None


# ==============================================================================
# 2. SHOPEE (OPEN API GRAPHQL DE AFILIADOS)
# ==============================================================================
def buscar_preco_shopee(link: str) -> dict | None:
    app_id = os.getenv("SHOPEE_APP_ID", "").strip()
    app_secret = os.getenv("SHOPEE_APP_SECRET", "").strip()
    if not app_id or not app_secret:
        print("  [Shopee] Secrets SHOPEE_APP_ID / SHOPEE_APP_SECRET nao configurados. Pulando.")
        return None

    url_final = resolver_url_final(link)
    caminho = urlparse(url_final).path

    # Extrai item_id de formatos como ...-i.123456.789012345 ou /product/123456/789012345
    match_item = re.search(r"(?:i\.\d+\.|/product/\d+/)(\d+)", caminho)
    if not match_item:
        print(f"  [Shopee] ID do produto nao encontrado na URL: {url_final}")
        return None

    item_id = int(match_item.group(1))
    query = f"{{ productOfferV2(itemId: {item_id}) {{ nodes {{ priceMin priceMax }} }} }}"
    payload = json.dumps({"query": query}, separators=(",", ":"))

    timestamp = int(time.time())
    fator_assinatura = f"{app_id}{timestamp}{payload}{app_secret}"
    assinatura = hashlib.sha256(fator_assinatura.encode("utf-8")).hexdigest()

    headers = {
        "Content-Type": "application/json",
        "Authorization": (
            f"SHA256 Credential={app_id}, Timestamp={timestamp}, Signature={assinatura}"
        ),
    }

    try:
        r = requests.post(
            "https://open-api.affiliate.shopee.com.br/graphql",
            headers=headers,
            data=payload,
            timeout=15,
        )
        if not r.ok:
            print(f"  [Shopee] HTTP {r.status_code}: {r.text[:200]}")
            return None
        resposta = r.json()
        nodes = (
            resposta.get("data", {})
            .get("productOfferV2", {})
            .get("nodes", [])
        )
        if not nodes:
            print(f"  [Shopee] Produto {item_id} sem oferta retornada na API.")
            return None

        preco = formatar_brl(nodes[0].get("priceMin"))
        if preco:
            return {"preco": preco, "nota": ""}
    except requests.RequestException as exc:
        print(f"  [Shopee] Erro de conexao: {exc}")

    return None


# ==============================================================================
# 3. ALIEXPRESS (OPEN PLATFORM / PORTALS API)
# ==============================================================================
def buscar_preco_aliexpress(link: str) -> dict | None:
    app_key = os.getenv("ALIEXPRESS_APP_KEY", "").strip()
    app_secret = os.getenv("ALIEXPRESS_APP_SECRET", "").strip()
    if not app_key or not app_secret:
        print("  [AliExpress] Secrets ALIEXPRESS_APP_KEY / ALIEXPRESS_APP_SECRET nao configurados. Pulando.")
        return None

    url_final = resolver_url_final(link)
    match_item = re.search(r"/item/(\d+)\.html", url_final)
    if not match_item:
        match_item = re.search(r"productIds=(\d+)", url_final)
    if not match_item:
        print(f"  [AliExpress] ID do produto nao encontrado na URL: {url_final}")
        return None

    product_id = match_item.group(1)
    params = {
        "app_key": app_key,
        "method": "aliexpress.affiliate.productdetail.get",
        "sign_method": "sha256",
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "format": "json",
        "v": "2.0",
        "product_ids": product_id,
        "target_currency": "BRL",
        "target_language": "PT",
        "ship_to_country": "BR",
        "fields": "product_id,target_sale_price,target_app_sale_price",
    }

    # Assinatura HMAC-SHA256 exigida pela AliExpress Open Platform
    base_assinatura = "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    params["sign"] = (
        hmac.new(
            app_secret.encode("utf-8"),
            base_assinatura.encode("utf-8"),
            hashlib.sha256,
        )
        .hexdigest()
        .upper()
    )

    try:
        r = requests.get("https://api-sg.aliexpress.com/sync", params=params, timeout=15)
        if not r.ok:
            print(f"  [AliExpress] HTTP {r.status_code}: {r.text[:200]}")
            return None
        dados = r.json()
        produtos_resp = (
            dados.get("aliexpress_affiliate_productdetail_get_response", {})
            .get("resp_result", {})
            .get("result", {})
            .get("products", {})
            .get("product", [])
        )
        if not produtos_resp:
            print(f"  [AliExpress] Produto {product_id} nao retornado pela API.")
            return None

        item = produtos_resp[0]
        valor_bruto = item.get("target_sale_price") or item.get("target_app_sale_price")
        preco = formatar_brl(valor_bruto)
        if preco:
            return {"preco": preco, "nota": "+ impostos no checkout"}
    except requests.RequestException as exc:
        print(f"  [AliExpress] Erro de conexao: {exc}")

    return None


def main():
    if not os.path.exists(ARQUIVO_DADOS):
        print(f"Arquivo {ARQUIVO_DADOS} nao encontrado.")
        return

    with open(ARQUIVO_DADOS, "r", encoding="utf-8") as f:
        dados = json.load(f)

    produtos = dados.get("produtos", [])
    if not produtos:
        print("Nenhum produto cadastrado em dados.json.")
        return

    carimbo_tempo = agora_brasilia()
    atualizados = 0

    for prod in produtos:
        loja = (prod.get("loja") or "").lower()
        link = (prod.get("link") or "").strip()
        titulo = prod.get("titulo", "Sem titulo")

        if not link or link == "Atualizar o codigo aqui":
            continue

        print(f"Verificando [{loja}] {titulo}...")
        resultado = None

        if loja == "mercadolivre":
            resultado = buscar_preco_mercadolivre(link)
        elif loja == "shopee":
            resultado = buscar_preco_shopee(link)
        elif loja == "aliexpress":
            resultado = buscar_preco_aliexpress(link)
        else:
            # Amazon e outras lojas nao consultadas automaticamente
            continue

        if resultado and resultado.get("preco"):
            prod["preco"] = resultado["preco"]
            prod["preco_nota"] = resultado.get("nota", "")
            prod["preco_atualizado"] = carimbo_tempo
            atualizados += 1
            print(f"  -> Atualizado: {resultado['preco']}")

    if atualizados > 0:
        dados["ultima_verificacao_precos"] = carimbo_tempo
        with open(ARQUIVO_DADOS, "w", encoding="utf-8") as f:
            json.dump(dados, f, ensure_ascii=False, indent=2)
        print(f"Concluido! {atualizados} produto(s) atualizado(s).")
    else:
        print("Nenhum preco novo para gravar.")


if __name__ == "__main__":
    main()
