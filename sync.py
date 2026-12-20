"""
Robô Imóveis Caixa -> ImobTotal (Imobiliária Miellis)

Lê o XML (VRSync) da Colibex com os imóveis retomados da Caixa e mantém o
ImobTotal igual a ele, pela API pública:
  - cadastra imóvel novo           (POST  /api/v1/imoveis)
  - envia as fotos por link        (POST  /api/v1/imoveis/{id}/fotos)
  - atualiza preço/título/descrição (PATCH /api/v1/imoveis/{id})
  - tira do site o que saiu do XML (PATCH /api/v1/imoveis/{id}/status)

Cada imóvel é reconhecido pela referência = código da Caixa na Colibex (IMCX...).

Variáveis de ambiente:
  IMOBTOTAL_TOKEN  (obrigatória) token da API com Imóveis: leitura + escrita
  COLIBEX_XML_URL  (obrigatória) link do XML da Colibex (segredo do GitHub)
  SIMULACAO        "1" = só mostra o que faria, sem gravar nada
"""
import json
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from email.utils import parsedate_to_datetime

API = "https://app.imobtotal.com.br/api/v1"
XML_URL = os.environ.get("COLIBEX_XML_URL", "").strip()  # segredo do GitHub (não fica no código público)
TOKEN = os.environ.get("IMOBTOTAL_TOKEN", "").strip()
SIMULACAO = os.environ.get("SIMULACAO", "0") == "1"
PREFIXO = "IMCX"  # referências da Caixa na Colibex

# Limites da API (deixamos folga)
MAX_CADASTROS_POR_RODADA = 110      # API: 120/hora
MAX_ENVIOS_FOTO_POR_RODADA = 90     # API: 100 req/hora, 10/min
PAUSA_FOTO = 6.5                    # segundos entre envios de foto (≈9/min)
PAUSA_ESCRITA = 3.2                 # segundos entre escritas (≈19/min; API: 60/min)
MAX_FOTOS = 30
SEGURANCA_MIN_XML = 0.5             # se o XML vier com menos da metade, não tira nada do site
# Só em rodada manual: libera a retirada mesmo com o XML bem menor que o CRM (a oferta da Caixa caiu de
# verdade, conferido com a lista oficial). Mesmo assim exige um XML de pelo menos 150 imóveis.
FORCAR_RETIRADA = os.environ.get("FORCAR_RETIRADA", "0") == "1"
FORCAR_RETIRADA_MIN_XML = 150

TIPOS = {
    "RESIDENTIAL / APARTMENT": 1,        # Apartamento
    "RESIDENTIAL / HOME": 2,             # Casa
    "RESIDENTIAL / LAND LOT": 12,        # Terreno
    "COMMERCIAL / BUILDING": 2757,       # Prédio
    "COMMERCIAL / EDIFICIO COMERCIAL": 2757,
    "COMMERCIAL / BUSINESS": 2756,       # Loja
    "COMMERCIAL / OFFICE": 2758,         # Sala Comercial
    "COMMERCIAL / INDUSTRIAL": 2800,     # Galpão Depósito Pavilhão
}
TIPO_PADRAO = 2  # Casa
NOME_TIPO = {1: "Apartamento", 2: "Casa", 12: "Terreno", 2757: "Prédio", 2756: "Loja",
             2758: "Sala comercial", 2800: "Galpão"}
MINUSCULAS = {"de", "da", "do", "das", "dos", "e"}
CATEGORIA_CAIXA = 808  # categoria "Retomados CAIXA" no ImobTotal
USAR_ESPECIAL = True   # campo "preço especial" (o "Por: R$") — desliga sozinho se a API não aceitar

MAPA = json.loads((Path(__file__).parent / "mapa_bairros.json").read_text(encoding="utf-8"))

resumo = {"novos": [], "atualizados": [], "fotos": [], "retirados": [], "republicados": [],
          "avisos": [], "erros": []}


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return " ".join(s.upper().split())


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- XML

def bonito(s):
    """'VILA VISTA ALEGRE' -> 'Vila Vista Alegre' (mantém 'de', 'do'... minúsculos)."""
    pal = (s or "").strip().lower().split()
    return " ".join(p if (i and p in MINUSCULAS) else p[:1].upper() + p[1:] for i, p in enumerate(pal))


def valor_br(s):
    """'750.000,00' ou '230000.00' -> float"""
    s = s.strip().rstrip(".,")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") > 1 or re.search(r"\.\d{3}$", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def avaliacao(descricao):
    m = re.search(r"valor\s+(?:de\s+)?ava\w*\s*:?\s*R\$\s*([\d.,]+)", descricao, re.I)
    return valor_br(m.group(1)) if m else None


def titulo_bonito(x):
    tipo = NOME_TIPO.get(TIPOS.get(x["tipo"], TIPO_PADRAO), "Imóvel")
    t = tipo
    if x["dorm"]:
        t += f" com {x['dorm']} quarto{'s' if x['dorm'] > 1 else ''}"
    local_ = ", ".join(p for p in (bonito(x["bairro"]), bonito(x["cidade"])) if p)
    t += f" à venda em {local_}" if local_ else " à venda"
    if x["aval"] and x["preco"] and x["aval"] > x["preco"]:
        pct = int((1 - x["preco"] / x["aval"]) * 100)
        if pct >= 1:
            t += f" – {pct}% abaixo da avaliação"
    return (t + " | Imóvel Caixa")[:200]

def txt(el, path):
    x = el.find(path)
    return (x.text or "").strip() if x is not None and x.text else ""


def num(s, tipo=float):
    s = (s or "").strip().replace(",", ".")
    try:
        v = tipo(float(s))
        return v if v > 0 else None
    except ValueError:
        return None


XML_PUBLICADO = None   # última atualização do XML (horário de Brasília): a mais recente entre o Last-Modified do arquivo e o PublishDate
LIMITE_FORA_CATEGORIA = 10   # acima disso o robô avisa (e-mail do GitHub)
XML_PARADO_HORAS = 36  # a Colibex gera o XML 1x por dia; passou disso = parado
ALERTA_HORAS_UTC = {9, 10, 21, 22}   # em rodada agendada, o alerta (e-mail do GitHub) sai ~2x por dia, não a cada rodada


def ler_xml():
    global XML_PUBLICADO
    if not XML_URL:
        sys.exit("Falta o segredo COLIBEX_XML_URL (link do XML da Colibex) no GitHub.")
    log("Baixando XML da Colibex")
    r = requests.get(XML_URL, timeout=120)
    r.raise_for_status()
    raiz = ET.fromstring(r.content)
    # remove namespace para simplificar
    for el in raiz.iter():
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    pub = raiz.find(".//PublishDate")
    datas = []
    try:
        if pub is not None and pub.text:
            datas.append(datetime.fromisoformat(pub.text.strip()))   # "data de alteração" da Colibex
    except ValueError:
        pass
    try:
        lm = r.headers.get("Last-Modified")   # "data de atualização": quando o arquivo foi gerado (UTC)
        if lm:
            datas.append(parsedate_to_datetime(lm).astimezone(timezone.utc).replace(tzinfo=None) - timedelta(hours=3))
    except (TypeError, ValueError):
        pass
    XML_PUBLICADO = max(datas) if datas else None
    imoveis = {}
    for L in raiz.iter("Listing"):
        ref = txt(L, "ListingID")
        if not ref.startswith(PREFIXO):
            continue
        d = L.find("Details")
        loc = L.find("Location")
        fotos = [i.text.strip() for i in L.iter("Item")
                 if i.get("medium") == "image" and i.text and i.text.strip().startswith("https://")]
        primaria = [i.text.strip() for i in L.iter("Item")
                    if i.get("medium") == "image" and i.get("primary") == "true" and i.text]
        if primaria and primaria[0] in fotos:
            fotos.remove(primaria[0])
            fotos.insert(0, primaria[0])
        descricao = txt(d, "Description") if d is not None else ""
        imoveis[ref] = {
            "ref": ref,
            "titulo": txt(L, "Title")[:200],
            "descricao": descricao[:20000],
            "tipo": norm(txt(d, "PropertyType")) if d is not None else "",
            "preco": num(txt(d, "ListPrice")) if d is not None else None,
            "dorm": num(txt(d, "Bedrooms"), int) if d is not None else None,
            "suites": num(txt(d, "Suites"), int) if d is not None else None,
            "banh": num(txt(d, "Bathrooms"), int) if d is not None else None,
            "vagas": num(txt(d, "Garage"), int) if d is not None else None,
            "area_util": num(txt(d, "LivingArea")) if d is not None else None,
            "terreno": num(txt(d, "LotArea")) if d is not None else None,
            "cidade": txt(loc, "City") if loc is not None else "",
            "bairro": txt(loc, "Neighborhood") if loc is not None else "",
            "endereco": txt(loc, "Address")[:255] if loc is not None else "",
            "numero": txt(loc, "StreetNumber")[:20] if loc is not None else "",
            "complemento": txt(loc, "Complement")[:100] if loc is not None else "",
            "cep": txt(loc, "PostalCode")[:10] if loc is not None else "",
            "fgts": "FGTS" in descricao.upper() and "NÃO PERMITE UTILIZAÇÃO DE FGTS" not in descricao.upper(),
            "fotos": fotos[:MAX_FOTOS],
        }
        x = imoveis[ref]
        x["aval"] = avaliacao(descricao)
        x["titulo"] = titulo_bonito(x)
        # preço "De/Por": venda = avaliação (riscado), especial = preço da Caixa
        if x["aval"] and x["preco"] and x["aval"] > x["preco"] * 1.005:
            x["preco_de"], x["preco_por"] = x["aval"], x["preco"]
        else:
            x["preco_de"], x["preco_por"] = x["preco"], None
    log(f"XML: {len(imoveis)} imóveis da Caixa")
    return imoveis


# ---------------------------------------------------------------- API

S = requests.Session()
S.headers.update({"x-api-key": TOKEN, "Accept": "application/json"})


def api(metodo, caminho, **kw):
    r = None
    for tentativa in range(5):
        try:
            r = S.request(metodo, API + caminho, timeout=120, **kw)
        except (requests.ConnectionError, requests.Timeout) as e:
            # queda de conexão do servidor: espera e tenta de novo
            # (os POSTs usam Idempotency-Key, então repetir é seguro)
            log(f"  conexão caiu ({type(e).__name__}), tentando de novo…")
            time.sleep(15 * (tentativa + 1))
            continue
        if r.status_code == 429:
            espera = 65
            try:
                espera = int(r.headers.get("Retry-After", espera))
            except ValueError:
                pass
            corpo = r.text[:300]
            if "limite_criacao" in corpo or "limite_fotos_dia" in corpo:
                raise LimiteAtingido(corpo)
            log(f"  limite da API, aguardando {espera}s…")
            time.sleep(min(espera, 120))
            continue
        if r.status_code >= 500 and tentativa < 4:
            time.sleep(10 * (tentativa + 1))
            continue
        return r
    if r is None:
        raise FalhaConexao(f"{metodo} {caminho}: servidor não respondeu após 5 tentativas")
    return r


class FalhaConexao(Exception):
    pass


class LimiteAtingido(Exception):
    pass


def imoveis_caixa_no_crm():
    """Todos os imóveis com referência IMCX… (publicados ou não)."""
    achados, pagina = {}, 1
    while True:
        r = api("GET", "/imoveis", params={"publicado": "todos", "por_pagina": 100,
                                           "pagina": pagina, "nocache": 1})
        if r.status_code != 200:
            raise SystemExit(f"Erro ao listar imóveis do CRM: {r.status_code} {r.text[:300]}")
        j = r.json()
        for im in j.get("imoveis", []):
            _aprender_cidade(im)
            ref = (im.get("referencia") or "").strip()
            if ref.startswith(PREFIXO):
                achados[ref] = im
        if not j.get("tem_proxima"):
            break
        pagina += 1
        time.sleep(0.4)
    log(f"CRM: {len(achados)} imóveis da Caixa já cadastrados ({len(_cidades_crm)} cidades com imóvel no CRM)")
    return achados


def refs_na_categoria():
    """Referências que já estão na categoria Retomados CAIXA."""
    refs, pagina = set(), 1
    while True:
        r = api("GET", "/imoveis", params={"publicado": "todos", "id_categoria": CATEGORIA_CAIXA,
                                           "por_pagina": 100, "pagina": pagina, "nocache": 1})
        if r.status_code != 200:
            log(f"Aviso: não consegui ler a categoria ({r.status_code}) — sigo sem marcar")
            return None
        j = r.json()
        refs |= {(im.get("referencia") or "").strip() for im in j.get("imoveis", [])}
        if not j.get("tem_proxima"):
            return refs
        pagina += 1
        time.sleep(0.4)


_cidades_api = None   # cache das cidades do ImobTotal (só baixa se faltar alguma)
_cidades_crm = {}     # cidade -> id, aprendidas dos imóveis do CRM (inclui os não publicados)


def _aprender_cidade(im):
    """A API só lista nos filtros as cidades com imóvel publicado; os imóveis do CRM ensinam as outras."""
    c, cid = im.get("cidade"), im.get("cidade_id") or im.get("id_cidade")
    if isinstance(c, dict):
        cid, c = cid or c.get("id"), c.get("nome")
    if isinstance(c, str) and c.strip() and cid:
        _cidades_crm.setdefault(norm(c), cid)
_bairros_api = None   # cache de todos os bairros do ImobTotal


def _lista(j, *chaves):
    """A API às vezes devolve lista pura, às vezes {data: [...]}."""
    if isinstance(j, list):
        return j
    if isinstance(j, dict):
        for k in chaves + ("data", "itens", "items", "results"):
            if isinstance(j.get(k), list):
                return j[k]
    return []


def _bairros_da_cidade(cidade_id):
    r = api("GET", "/bairros", params={"id_cidade": cidade_id, "nocache": 1})
    if r.status_code != 200:
        return {}
    return {norm(b.get("nome")): b.get("id") for b in _lista(r.json(), "bairros") if b.get("id")}


def buscar_cidade_no_imobtotal(x):
    """Cidade que não está no mapa_bairros.json: procura direto no ImobTotal.
    Assim, basta cadastrar a cidade (e o bairro) no ImobTotal que o robô acha sozinho."""
    global _cidades_api, _bairros_api
    nome = norm(x["cidade"])
    cid = None
    try:
        if _cidades_api is None:
            r = api("GET", "/imoveis/filtros", params={"nocache": 1})
            _cidades_api = {norm(c.get("nome")): c.get("id")
                            for c in _lista(r.json(), "cidades")} if r.status_code == 200 else {}
        cid = _cidades_api.get(nome) or _cidades_crm.get(nome)
        if not cid:
            # cidade nova, ainda sem imóveis, não aparece nos filtros: acha pelo bairro dela
            if _bairros_api is None:
                r = api("GET", "/bairros", params={"nocache": 1})
                _bairros_api = _lista(r.json(), "bairros") if r.status_code == 200 else []
            conhecidas = {c["id"] for c in MAPA.values()}
            achados = {b.get("id_cidade") for b in _bairros_api
                       if norm(b.get("nome")) == norm(x["bairro"]) and b.get("id_cidade") not in conhecidas}
            if len(achados) == 1:
                cid = achados.pop()
    except Exception as e:  # nunca derruba a rodada por causa disso
        log(f"Aviso: não consegui procurar a cidade {x['cidade']} no ImobTotal ({e})")
        return None
    if not cid:
        return None
    MAPA[nome] = {"id": cid, "b": _bairros_da_cidade(cid)}
    log(f"Cidade {x['cidade']} encontrada no ImobTotal (id {cid}, {len(MAPA[nome]['b'])} bairros)")
    return MAPA[nome]


def local(x):
    c = MAPA.get(norm(x["cidade"])) or buscar_cidade_no_imobtotal(x)
    if not c:
        return None, None, f"cidade '{x['cidade']}' não cadastrada no ImobTotal"
    b = c["b"].get(norm(x["bairro"]))
    aviso = None
    if not b:
        b = c["b"].get("CENTRO") or next(iter(c["b"].values()), None)
        aviso = f"bairro '{x['bairro']}' não cadastrado em {x['cidade']} — usado o Centro"
    return c["id"], b, aviso


def corpo_cadastro(x, cidade_id, bairro_id):
    c = {
        "venda": True,
        "referencia": x["ref"],
        "tipo_id": TIPOS.get(x["tipo"], TIPO_PADRAO),
        "categoria_id": CATEGORIA_CAIXA,
        "estado_id": 23,  # RS
        "cidade_id": cidade_id,
        "bairro_id": bairro_id,
        "titulo": x["titulo"],
        "descricao": x["descricao"],
        "exibir_preco_venda": True,
        "aceita_fgts": bool(x["fgts"]),
        "disponivel": True,
    }
    opcionais = {
        "preco_venda": x["preco_de"], "preco_especial_venda": x["preco_por"] if USAR_ESPECIAL else None,
        "dormitorios": x["dorm"], "suites": x["suites"],
        "banheiros": x["banh"], "vagas": x["vagas"], "area_util": x["area_util"],
        "area_privativa": x["area_util"], "terreno": x["terreno"],
        "endereco": x["endereco"], "numero": x["numero"], "complemento": x["complemento"],
        "cep": x["cep"],
    }
    c.update({k: v for k, v in opcionais.items() if v not in (None, "")})
    return c


def conferir_especial(iid, ref, valor):
    """Na 1ª vez, confere se a API gravou mesmo o preço especial; se não, desliga."""
    global USAR_ESPECIAL, ESPECIAL_CONFERIDO
    if ESPECIAL_CONFERIDO:
        return
    ESPECIAL_CONFERIDO = True
    r = api("GET", f"/imoveis/{iid}", params={"nocache": 1})
    gravado = float((r.json() if r.status_code == 200 else {}).get("preco_especial_venda") or 0)
    if abs(gravado - valor) >= 1:
        USAR_ESPECIAL = False
        resumo["erros"].append(f"{ref}: a API não gravou o preço especial (Por: R$) — recurso desligado nesta rodada")
    else:
        log(f"Conferido: preço especial gravado em {ref}")


ESPECIAL_CONFERIDO = False


def enviar_fotos(imovel_id, x):
    if not x["fotos"]:
        return
    if SIMULACAO:
        resumo["fotos"].append(x["ref"])
        return
    r = api("POST", f"/imoveis/{imovel_id}/fotos", json={"urls": x["fotos"]},
            headers={"Idempotency-Key": f"fotos-{x['ref']}"})
    if r.status_code in (200, 202):
        j = r.json()
        resumo["fotos"].append(f"{x['ref']} ({j.get('enviadas', '?')} ok, {j.get('falharam', 0)} falharam)")
    else:
        resumo["erros"].append(f"fotos {x['ref']}: {r.status_code} {r.text[:200]}")
    time.sleep(PAUSA_FOTO)


# ---------------------------------------------------------------- principal

def main():
    if not TOKEN:
        raise SystemExit("Falta o segredo IMOBTOTAL_TOKEN no GitHub.")
    log("MODO SIMULAÇÃO — nada será gravado" if SIMULACAO else "MODO REAL")

    xml = ler_xml()
    crm = imoveis_caixa_no_crm()
    na_categoria = refs_na_categoria() if crm else set()
    # trava: retomados publicados que estão fora da categoria Retomados CAIXA somem da galeria e do filtro do site
    fora_da_categoria = 0
    if na_categoria is not None:
        fora_da_categoria = sum(1 for r, im in crm.items() if r in xml and im.get("publicado") and r not in na_categoria)
        if fora_da_categoria:
            log(f"Categoria: {fora_da_categoria} retomados publicados fora da categoria Retomados CAIXA (o robô devolve)")

    cadastros = envios_foto = 0
    limite_cadastro = limite_foto = False

    for ref, x in xml.items():
        cidade_id, bairro_id, aviso = local(x)
        if not cidade_id:
            resumo["avisos"].append(f"{ref}: {aviso} — imóvel pulado")
            continue

        atual = crm.get(ref)
        try:
            if atual is None:
                # ---------- novo
                if limite_cadastro or cadastros >= MAX_CADASTROS_POR_RODADA:
                    limite_cadastro = True
                    continue
                # só cadastra se ainda der para mandar as fotos nesta rodada
                # (evita imóvel "sem foto" no site e nos portais)
                if x["fotos"] and (limite_foto or envios_foto >= MAX_ENVIOS_FOTO_POR_RODADA):
                    continue
                if aviso:
                    resumo["avisos"].append(f"{ref}: {aviso}")
                corpo = corpo_cadastro(x, cidade_id, bairro_id)
                if SIMULACAO:
                    resumo["novos"].append(f"{ref} — {x['cidade']}/{x['bairro']} — R$ {x['preco']}")
                    cadastros += 1
                    continue
                r = api("POST", "/imoveis", json=corpo, headers={"Idempotency-Key": f"novo-{ref}"})
                cadastros += 1
                if r.status_code == 201:
                    novo = r.json()
                    resumo["novos"].append(f"{ref} (id {novo.get('id')}) — {x['cidade']}/{x['bairro']}")
                    time.sleep(PAUSA_ESCRITA)
                    if not limite_foto and envios_foto < MAX_ENVIOS_FOTO_POR_RODADA:
                        enviar_fotos(novo["id"], x)
                        envios_foto += 1
                elif r.status_code == 409 and "referencia_duplicada" in r.text:
                    resumo["avisos"].append(f"{ref}: já existe (provavelmente na lixeira) — conferir no CRM")
                else:
                    resumo["erros"].append(f"cadastro {ref}: {r.status_code} {r.text[:300]}")
                    time.sleep(PAUSA_ESCRITA)
                continue

            # ---------- já existe
            iid = atual["id"]
            mudancas = {}
            if x["preco_de"] and abs(float(atual.get("preco_venda") or 0) - x["preco_de"]) >= 1:
                mudancas["preco_venda"] = x["preco_de"]
            if USAR_ESPECIAL:
                esp = float(atual.get("preco_especial_venda") or 0)
                alvo = x["preco_por"] or 0
                if abs(esp - alvo) >= 1:
                    mudancas["preco_especial_venda"] = alvo
            if x["titulo"] and (atual.get("titulo") or "") != x["titulo"]:
                mudancas["titulo"] = x["titulo"]
            if na_categoria is not None and ref not in na_categoria:
                mudancas["categoria_id"] = CATEGORIA_CAIXA
            if mudancas:
                if SIMULACAO:
                    resumo["atualizados"].append(f"{ref}: {list(mudancas)}")
                else:
                    r = api("PATCH", f"/imoveis/{iid}", json=mudancas)
                    if r.status_code == 200:
                        resumo["atualizados"].append(f"{ref}: {list(mudancas)}")
                        if mudancas.get("preco_especial_venda"):
                            conferir_especial(iid, ref, mudancas["preco_especial_venda"])
                    else:
                        resumo["erros"].append(f"atualizar {ref}: {r.status_code} {r.text[:200]}")
                    time.sleep(PAUSA_ESCRITA)

            if not atual.get("publicado"):
                if SIMULACAO:
                    resumo["republicados"].append(ref)
                else:
                    r = api("PATCH", f"/imoveis/{iid}/status",
                            json={"disponivel": True, "motivo": "Voltou à lista da Caixa (robô)"})
                    if r.status_code == 200:
                        resumo["republicados"].append(ref)
                    else:
                        resumo["erros"].append(f"republicar {ref}: {r.status_code} {r.text[:200]}")
                    time.sleep(PAUSA_ESCRITA)

            if not atual.get("fotos") and not limite_foto and envios_foto < MAX_ENVIOS_FOTO_POR_RODADA:
                enviar_fotos(iid, x)
                envios_foto += 1

        except FalhaConexao as e:
            resumo["erros"].append(f"{ref}: {e}")
        except LimiteAtingido as e:
            if "limite_criacao" in str(e):
                limite_cadastro = True
                resumo["avisos"].append("Limite de 120 cadastros/hora atingido — continua na próxima rodada")
            else:
                limite_foto = True
                resumo["avisos"].append("Limite de fotos do dia atingido — continua amanhã")

    # ---------- saiu do XML = vendido/retirado pela Caixa
    if FORCAR_RETIRADA and len(xml) >= FORCAR_RETIRADA_MIN_XML:
        resumo["avisos"].append(
            f"Retirada liberada manualmente: XML com {len(xml)} imóveis contra {len(crm)} no CRM.")
        bloqueia_retirada = False
    else:
        bloqueia_retirada = len(xml) < SEGURANCA_MIN_XML * max(len(crm), 1)
    if fora_da_categoria > LIMITE_FORA_CATEGORIA:
        alertas.append(f"{fora_da_categoria} retomados estavam fora da categoria Retomados CAIXA (somem da galeria e do filtro do "
                       "site). O robô já devolveu para a categoria; se voltar a acontecer, avisar o suporte do ImobTotal.")
    if bloqueia_retirada:
        resumo["avisos"].append(
            f"XML veio com só {len(xml)} imóveis contra {len(crm)} no CRM — por segurança NÃO tirei nada do site.")
    else:
        for ref, atual in crm.items():
            if ref in xml or not atual.get("publicado"):
                continue
            if SIMULACAO:
                resumo["retirados"].append(ref)
                continue
            try:
                r = api("PATCH", f"/imoveis/{atual['id']}/status",
                        json={"disponivel": False, "motivo": "Saiu da lista da Caixa (vendido/retirado) — robô"})
            except FalhaConexao as e:
                resumo["erros"].append(f"retirar {ref}: {e}")
                continue
            if r.status_code == 200:
                resumo["retirados"].append(ref)
            else:
                resumo["erros"].append(f"retirar {ref}: {r.status_code} {r.text[:200]}")
            time.sleep(PAUSA_ESCRITA)

    pendentes = sum(1 for r, x in xml.items() if r not in crm and local(x)[0]) - len(resumo["novos"])
    # alertas: se o XML parou ou encolheu demais, a rodada "falha" de propósito e o GitHub manda e-mail
    alertas = []
    if XML_PUBLICADO is not None:
        agora_br = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=3)
        horas = (agora_br - XML_PUBLICADO).total_seconds() / 3600
        if horas > XML_PARADO_HORAS:
            alertas.append(f"O XML da Colibex não é atualizado há {int(horas)} horas (última atualização em "
                           f"{XML_PUBLICADO:%d/%m %H:%M}). Imóveis novos não chegam e vendidos não saem — cobrar a Colibex.")
    if bloqueia_retirada:
        alertas.append(f"O XML veio com só {len(xml)} imóveis contra {len(crm)} no CRM — nada foi retirado do site. "
                       "Conferir com a lista da Caixa se a oferta caiu de verdade.")
    for a in alertas:
        resumo["avisos"].append("ALERTA: " + a)
    escrever_resumo(len(xml), len(crm), max(pendentes, 0))
    em_horario = os.environ.get("GITHUB_EVENT_NAME") != "schedule" or datetime.now(timezone.utc).hour in ALERTA_HORAS_UTC
    if alertas and em_horario:
        print("\n".join("ALERTA: " + a for a in alertas))
        sys.exit(1)
    # só marca a rodada como "falhou" (e manda e-mail) se tiver muitos erros;
    # um erro isolado aparece no resumo e o robô tenta de novo na próxima rodada
    if len(resumo["erros"]) > 5:
        sys.exit(1)


def escrever_resumo(n_xml, n_crm, pendentes):
    linhas = [
        f"# Robô Caixa → ImobTotal {'(SIMULAÇÃO)' if SIMULACAO else ''}",
        f"- Imóveis no XML da Colibex: **{n_xml}**",
        f"- Já estavam no ImobTotal: **{n_crm}**",
        f"- Novos cadastrados: **{len(resumo['novos'])}**",
        f"- Fotos enviadas: **{len(resumo['fotos'])}**",
        f"- Atualizados (preço De/Por, título, categoria): **{len(resumo['atualizados'])}**",
        f"- Voltaram para o site: **{len(resumo['republicados'])}**",
        f"- Tirados do site (saíram da Caixa): **{len(resumo['retirados'])}**",
        f"- Ainda faltam cadastrar (próximas rodadas): **{pendentes}**",
        f"- Erros: **{len(resumo['erros'])}**",
    ]
    for nome in ("avisos", "erros", "novos", "atualizados", "retirados", "republicados", "fotos"):
        if resumo[nome]:
            linhas.append(f"\n## {nome.capitalize()}")
            linhas += [f"- {i}" for i in resumo[nome][:300]]
    texto = "\n".join(linhas)
    print(texto)
    destino = os.environ.get("GITHUB_STEP_SUMMARY")
    if destino:
        with open(destino, "a", encoding="utf-8") as f:
            f.write(texto + "\n")


if __name__ == "__main__":
    main()
