"""
Extras dos Retomados CAIXA no ImobTotal (roda depois do sync.py, sem mexer na Colibex):

  1) TEXTO      — reescreve a descrição com o texto de venda (texto_caixa.py): desconto,
                  financiamento/FGTS, endereço, como comprar e o link CLICÁVEL da matrícula
                  (quando o PDF existe no site da Caixa). Imóvel fora da lista da Caixa de hoje:
                  só garante a linha da matrícula no fim do texto.
  2) FINANCIAMENTO — lê "FORMAS DE PAGAMENTO ACEITAS" (texto da Caixa no XML da Colibex:
                  "Permite financiamento - SBPE") e marca/desmarca a característica
                  "Aceita Financiamento" no ImobTotal. (A lista CSV da Caixa ganhou CAPTCHA em 22/11/2026;
                  quando ela baixa, só atualiza o cache de endereço/modalidade.)
  3) SELO       — nos que aceitam financiamento, a capa ganha o selo
                  "Imóvel Caixa – Financia 5% de entrada" (assets/selo_financia.png).
                  Galeria (no máximo 6 fotos): [1ª foto do imóvel COM SELO] + outras fotos do
                  imóvel + as artes de propaganda da Miellis (as 4 de ARTES, reconhecidas pela
                  imagem). Imóvel sem foto da Caixa (só as artes): selo na 1ª arte.
                  Como a API sempre põe foto nova no FIM da galeria, o robô envia a galeria nova
                  inteira e só depois apaga as fotos antigas (se algo falhar, desfaz).
                  Quando deixa de aceitar financiamento, volta as fotos originais do XML da Colibex.
                  As fotos com selo ficam anotadas em selo_estado.json.

Variáveis de ambiente:
  IMOBTOTAL_TOKEN  (obrigatória)
  SIMULACAO        "1" = só mostra o que faria
  SO_REFS          lista de referências separadas por vírgula (teste); vazio = todas
  SEM_SELO         "1" = não mexe nas fotos
"""
import csv
import io
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from PIL import Image

from texto_caixa import descricao_nova, tem_regra_10

API = "https://app.imobtotal.com.br/api/v1"
CSV_CAIXA = "https://venda-imoveis.caixa.gov.br/listaweb/Lista_imoveis_RS.csv"
MATRICULA = "https://venda-imoveis.caixa.gov.br/editais/matricula/RS/{n}.pdf"
CATEGORIA_CAIXA = 808
NOME_CARACTERISTICA = "Aceita Financiamento"
PREFIXO = "IMCX"
ROTULO_MATRICULA = "Matrícula do imóvel:"
DETALHE = "https://venda-imoveis.caixa.gov.br/sistema/detalhe-imovel.asp?hdnimovel={n}"   # página do imóvel na Caixa

TOKEN = os.environ.get("IMOBTOTAL_TOKEN", "").strip()
SIMULACAO = os.environ.get("SIMULACAO", "0") == "1"
SO_REFS = {r.strip() for r in os.environ.get("SO_REFS", "").split(",") if r.strip()}
SEM_SELO = os.environ.get("SEM_SELO", "0") == "1"

AQUI = Path(__file__).parent
SELO = AQUI / "assets" / "selo_financia.png"
SELO_IPTU = AQUI / "assets" / "selo_iptu_condominio.png"   # "Caixa paga IPTU e condomínio"
ESTADO = AQUI / "selo_estado.json"

# as 4 artes de propaganda da Miellis que vêm nas fotos de quase todos os imóveis (dHash 8x8):
# "Conte com quem entende do assunto", "Imóveis retomados Caixa – a oportunidade certa",
# "As melhores oportunidades…" e "Compre imóvel Caixa com a nossa intermediação gratuita"
ARTES = [0x96c5e4b2724ccaca, 0xc8c2e3c9c4c6c606, 0x92367dbcb9b1b973, 0x482c8cccc480464e]
TOLERANCIA_ARTE = 10   # bits diferentes aceitos

# posição aprovada: lado esquerdo, 1/4 da largura da foto, acima da faixa "Imóvel com Desconto"
SELO_LARGURA, SELO_MARGEM_X, SELO_MARGEM_BAIXO = 0.25, 0.07, 0.30

MAX_FOTOS_SELO = 6   # galeria dos que têm selo: selo + fotos do imóvel + artes, até 6
LAYOUT = 2           # versão da galeria (muda = o robô refaz as galerias antigas)

PAUSA_ESCRITA = 3.2      # API: 60 escritas/min
PAUSA_FOTO = 6.5         # API de fotos: 10 req/min, 100 req/hora
MAX_REQ_FOTO = int(os.environ.get("MAX_REQ_FOTO", "80"))  # por rodada (roda 1x por hora; API: 100/hora)

S = requests.Session()
S.headers.update({"x-api-key": TOKEN, "Accept": "application/json"})
resumo = {"matricula": [], "financiamento": [], "selo": [], "avisos": [], "erros": []}
req_foto = 0


def log(m):
    print(m, flush=True)


class SemCotaFoto(Exception):
    pass


class CaixaForaDoAr(Exception):
    pass


def api(metodo, caminho, foto=False, **kw):
    global req_foto
    if foto:
        if req_foto >= MAX_REQ_FOTO:
            raise SemCotaFoto()
        req_foto += 1
    for tentativa in range(5):
        try:
            r = S.request(metodo, API + caminho, timeout=120, **kw)
        except (requests.ConnectionError, requests.Timeout):
            time.sleep(15 * (tentativa + 1))
            continue
        if r.status_code == 429:
            if "limite_fotos_dia" in r.text:
                raise SemCotaFoto()
            time.sleep(min(int(r.headers.get("Retry-After", 65) or 65), 120))
            continue
        if r.status_code >= 500 and tentativa < 4:
            time.sleep(10 * (tentativa + 1))
            continue
        if foto:
            time.sleep(PAUSA_FOTO)
        return r
    raise RuntimeError(f"{metodo} {caminho}: sem resposta")


def numero_caixa(ref):
    """IMCX8444429269391RS -> 8444429269391"""
    m = re.fullmatch(r"IMCX(\d+)RS", ref or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------- fontes de dados

CACHE_CAIXA = AQUI / "dados" / "caixa_lista_cache.json"


def baixar_lista_caixa():
    """Lista oficial da Caixa (CSV). Desde 22/11/2026 o site tem bloqueio anti-robô (CAPTCHA), então
    quase sempre falha: devolve None. Quando consegue, atualiza o cache (endereço e modalidade)."""
    for tentativa in range(2):
        try:
            r = requests.get(CSV_CAIXA, timeout=60)
            if r.ok and len(r.content) > 50_000 and "html" not in r.headers.get("content-type", ""):
                break
            log(f"Lista da Caixa indisponível ({r.status_code}, {len(r.content)} bytes, provável CAPTCHA)")
        except requests.RequestException as e:
            log(f"Site da Caixa não respondeu ({type(e).__name__})")
        r = None
        time.sleep(20)
    if r is None:
        return None
    lista = {}
    for row in csv.reader(r.content.decode("latin1").splitlines(), delimiter=";"):
        if len(row) > 10 and row[0].strip().isdigit():
            lista[row[0].strip()] = {"fin": row[8].strip().lower().startswith("sim"),
                                     "endereco": row[4].strip(), "modalidade": row[10].strip()}
    if len(lista) < 200:
        return None
    if not SIMULACAO:
        CACHE_CAIXA.write_text(json.dumps({"data": time.strftime("%Y-%m-%d"), "imoveis": lista},
                                          ensure_ascii=False, indent=0), encoding="utf-8")
    return lista


def caixa_paga_pelo_xml(descricao):
    """O texto da Caixa no XML diz 'Tributos e condomínio: A CAIXA pagará integralmente'?
    (Blue Friday: só vale para os imóveis que trazem essa frase; segue exatamente o que está no XML.)"""
    return bool(re.search(r"Tributos e condom[íi]nio:\s*A CAIXA pagar", descricao or "", re.I))


def fgts_pelo_xml(descricao):
    """'FORMAS DE PAGAMENTO ACEITAS: ... Permite utilização de FGTS' no texto da Caixa. None = o texto não traz a seção."""
    m = re.search(r"FORMAS DE PAGAMENTO ACEITAS:(.{0,400}?)(REGRAS|$)", descricao or "", re.I | re.S)
    if not m:
        return None
    return bool(re.search(r"(?<!n[ãa]o )permite utiliza[çc][ãa]o de FGTS", m.group(1), re.I))


def financia_pelo_xml(descricao):
    """'FORMAS DE PAGAMENTO ACEITAS: ... Permite financiamento - SBPE ...' (texto da Caixa no XML da Colibex)."""
    m = re.search(r"FORMAS DE PAGAMENTO ACEITAS:(.{0,400}?)(REGRAS|$)", descricao or "", re.I | re.S)
    if not m:
        return None
    return bool(re.search(r"permite financiamento", m.group(1), re.I))


def lista_caixa():
    """Junta as fontes: financiamento pelo XML da Colibex (atualizado todo dia a partir da Caixa);
    endereço e modalidade pela lista oficial da Caixa (ou o último cache dela)."""
    import sync  # só para ler o XML da Colibex, não grava nada
    xml = sync.ler_xml()
    if len(xml) < 200:
        raise CaixaForaDoAr()
    oficial = baixar_lista_caixa()
    if oficial is None:
        try:
            cache = json.loads(CACHE_CAIXA.read_text(encoding="utf-8"))
            oficial = cache["imoveis"]
            log(f"Usando o cache da lista da Caixa de {cache.get('data')} (endereço e modalidade)")
        except (FileNotFoundError, ValueError, KeyError):
            oficial = {}
    fin = {}
    for ref, x in xml.items():
        n = numero_caixa(ref)
        if not n:
            continue
        base = dict(oficial.get(n) or {})
        f = financia_pelo_xml(x.get("descricao"))
        if f is None:
            f = base.get("fin")
        if f is None:
            continue
        if not base.get("endereco"):
            base["endereco"] = ", ".join(p for p in (x.get("endereco"), x.get("numero") and "N. " + x["numero"],
                                                      x.get("complemento")) if p)
        base["fin"] = f
        base["paga"] = caixa_paga_pelo_xml(x.get("descricao"))
        base["fgts"] = fgts_pelo_xml(x.get("descricao"))
        base.setdefault("modalidade", "")
        fin[n] = base
    log(f"Financiamento (XML da Colibex): {len(fin)} imóveis, {sum(v['fin'] for v in fin.values())} aceitam")
    return fin


def imoveis_caixa():
    todos, pag = [], 1
    while True:
        r = api("GET", "/imoveis", params={"publicado": "todos", "id_categoria": CATEGORIA_CAIXA,
                                           "por_pagina": 100, "pagina": pag, "nocache": 1})
        r.raise_for_status()
        j = r.json()
        todos += [i for i in j.get("imoveis", []) if (i.get("referencia") or "").startswith(PREFIXO)]
        if not j.get("tem_proxima"):
            break
        pag += 1
        time.sleep(0.4)
    if SO_REFS:
        todos = [i for i in todos if i["referencia"] in SO_REFS]
    log(f"ImobTotal: {len(todos)} imóveis Caixa {'(teste: ' + ','.join(sorted(SO_REFS)) + ')' if SO_REFS else ''}")
    return todos


def id_caracteristica():
    r = api("GET", "/imoveis/filtros", params={"caracteristicas": "todas", "nocache": 1})
    for c in (r.json().get("caracteristicas") or []) if r.ok else []:
        if (c.get("nome") or "").strip().lower() == NOME_CARACTERISTICA.lower():
            return c["id"]
    return None


_matricula_cache = {}


_caixa_bloqueada = False


def tem_matricula(n):
    """True = PDF existe · False = 404 · None = não deu para saber (não mexe no link).
    Se a Caixa bloquear/demorar uma vez, não consulta mais nesta rodada (evita minutos de espera)."""
    global _caixa_bloqueada
    if _caixa_bloqueada:
        return None
    if n not in _matricula_cache:
        try:
            r = requests.get(MATRICULA.format(n=n), timeout=25, stream=True)
            tipo = r.headers.get("content-type", "")
            if r.status_code == 200 and "pdf" in tipo:
                _matricula_cache[n] = True
            elif r.status_code == 404:
                _matricula_cache[n] = False
            else:
                _matricula_cache[n] = None  # bloqueio/CAPTCHA/erro da Caixa: não dá para saber, não mexe
            r.close()
        except requests.RequestException:
            _matricula_cache[n] = None  # não deu para saber: não mexe
        if _matricula_cache[n] is None:
            _caixa_bloqueada = True
            log("Site da Caixa bloqueando/lento: matrículas não serão conferidas nesta rodada")
    return _matricula_cache[n]


# ---------------------------------------------------------------- 1) matrícula

def descricao_com_matricula(desc, link):
    """Tira a linha antiga (se houver) e põe a nova no fim. link=None só tira.
    O link vai na linha de baixo (no site, o texto justificado esticava a frase)."""
    base = re.sub(r"\s*(<br>\s*)*" + re.escape(ROTULO_MATRICULA) + r"\s*(<br>\s*)*\S+\s*$", "", desc or "")
    return base if not link else f"{base} <br> <br> {ROTULO_MATRICULA} <br> {link}"


# ---------------------------------------------------------------- 3) selo

def baixar(url):
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return r.content


def dhash(conteudo):
    im = Image.open(io.BytesIO(conteudo)).convert("L").resize((9, 8))
    px = list(im.getdata())
    return sum(1 << i for i in range(64) if px[(i // 8) * 9 + i % 8] > px[(i // 8) * 9 + i % 8 + 1])


_eh_arte, _hash = {}, {}


def eh_arte(foto):
    """A foto é a arte de propaganda da Miellis?"""
    if foto["id"] not in _eh_arte:
        try:
            h = dhash(baixar(foto["url"]))
            _hash[foto["id"]] = h
            _eh_arte[foto["id"]] = any(bin(h ^ a).count("1") <= TOLERANCIA_ARTE for a in ARTES)
        except Exception:
            _eh_arte[foto["id"]] = False
    return _eh_arte[foto["id"]]


def foto_para_selo(fotos):
    """1ª foto que não é a arte de propaganda (None se só tiver arte)."""
    for f in fotos:
        if not eh_arte(f):
            return f
    return None


def capa_com_selo(url_capa, selos=("financia",)):
    """selos: 'financia' (5% de entrada) e/ou 'iptu' (Caixa paga IPTU e condomínio).
    Um selo só: lado esquerdo (posição aprovada). Os dois: financia na esquerda, iptu na direita."""
    foto = Image.open(io.BytesIO(baixar(url_capa))).convert("RGB")
    W, H = foto.size
    w = int(W * SELO_LARGURA)
    arquivos = {"financia": SELO, "iptu": SELO_IPTU}
    for i, nome in enumerate(selos):
        selo = Image.open(arquivos[nome]).convert("RGBA")
        h = int(selo.height * w / selo.width)
        selo = selo.resize((w, h), Image.LANCZOS)
        x = int(W * SELO_MARGEM_X) if i == 0 else W - w - int(W * SELO_MARGEM_X)
        foto.paste(selo, (x, H - h - int(H * SELO_MARGEM_BAIXO)), selo)
    out = io.BytesIO()
    foto.save(out, "JPEG", quality=92)
    return out.getvalue()


def _hash_foto(foto):
    eh_arte(foto)
    return _hash.get(foto["id"])


def reconstruir(iid, ref, antigas, arquivo, urls):
    """Monta a galeria nova: [arquivo (opcional)] + urls, nessa ordem; só depois apaga as antigas.
    Se algo falhar, apaga o que entrou e o imóvel fica como estava. Devolve as fotos novas ou None."""
    ids_antigos = {f["id"] for f in antigas}
    esperadas = (1 if arquivo else 0) + len(urls)
    ok = True
    if arquivo:
        r = api("POST", f"/imoveis/{iid}/fotos", foto=True,
                files=[("fotos", (f"{ref}-selo.jpg", arquivo, "image/jpeg"))])
        ok = r.status_code in (200, 202)
    if ok and urls:
        r = api("POST", f"/imoveis/{iid}/fotos", foto=True, json={"urls": urls})
        ok = r.status_code in (200, 202) and not any(x.get("status") == "erro" for x in _resultados(r))
    novas = sorted([f for f in fotos_do_imovel(iid) if f["id"] not in ids_antigos],
                   key=lambda f: f.get("posicao") or 0)
    if not ok or len(novas) != esperadas:
        for f in novas:
            api("DELETE", f"/imoveis/{iid}/fotos/{f['id']}", foto=True)
        resumo["erros"].append(f"fotos {ref}: envio falhou ({r.status_code}) — desfeito, imóvel ficou como estava")
        return None
    # apaga as antigas, a capa por último (aí a 1ª nova vira capa)
    for f in antigas[1:] + antigas[:1]:
        api("DELETE", f"/imoveis/{iid}/fotos/{f['id']}", foto=True)
    return novas


RECONSTRUCAO_RAPIDA = os.environ.get("RECONSTRUCAO_RAPIDA", "1") == "1"


def reconstruir_rapido(iid, ref, antigas, arquivo, manter):
    """Troca só a capa: envia a capa com selo, marca como destaque, põe na 1ª posição e apaga o que sobrou.
    As outras fotos (lista 'manter') ficam como estão, sem reenviar: gasta ~5 requisições de foto em vez de ~9.
    Se algo falhar, apaga a capa nova e o imóvel fica como estava. Devolve [foto nova] ou None."""
    ids_antigos = {f["id"] for f in antigas}
    r = api("POST", f"/imoveis/{iid}/fotos", foto=True,
            files=[("fotos", (f"{ref}-selo.jpg", arquivo, "image/jpeg"))])
    ok, nova = r.status_code in (200, 202), None
    if ok:
        novas = [f for f in fotos_do_imovel(iid) if f["id"] not in ids_antigos]
        ok = len(novas) == 1
        nova = novas[0] if ok else None
    if ok:
        r = api("PATCH", f"/imoveis/{iid}/fotos/{nova['id']}", foto=True, json={"destaque": True})
        ok = r.status_code == 200
    if ok:
        r = api("PUT", f"/imoveis/{iid}/fotos/ordem", foto=True, json={"ids": [nova["id"]] + [f["id"] for f in manter]})
        ok = r.status_code == 200
    if not ok:
        for f in [f for f in fotos_do_imovel(iid) if f["id"] not in ids_antigos]:
            api("DELETE", f"/imoveis/{iid}/fotos/{f['id']}", foto=True)
        resumo["erros"].append(f"fotos {ref}: troca de capa falhou ({r.status_code} {r.text[:120]}) — desfeito, imóvel ficou como estava")
        return None
    manter_ids = {f["id"] for f in manter}
    for f in antigas:
        if f["id"] not in manter_ids:
            api("DELETE", f"/imoveis/{iid}/fotos/{f['id']}", foto=True)
    return [nova]


# anúncios que já levaram selo na arte da Miellis por falta da foto da Caixa no ImobTotal (a foto existia no XML)
REFAZER_UMA_VEZ = {"IMCX10171960RS"}


def foto_real_no_xml(ref):
    """1ª foto do XML da Colibex que não é arte de propaganda da Miellis (a foto da Caixa), ou None."""
    for u in fotos_colibex(ref) or []:
        try:
            c = baixar(u)  # confere que o arquivo existe (a Colibex já deixou fotos da Caixa em 404)
            if not any(bin(dhash(c) ^ a).count("1") <= TOLERANCIA_ARTE for a in ARTES):
                return u
        except Exception:
            continue
    return None


def repor_capa_real(iid, ref, fotos, estado):
    """Imóvel sem selo cuja galeria no ImobTotal só tem artes da Miellis (a foto da Caixa falhou ao ser enviada,
    ex.: arquivo da Colibex fora do ar naquele dia). Se a foto da Caixa já voltou no XML, ela vira a capa (sem selo)."""
    antigas = sorted(fotos, key=lambda f: f.get("posicao") or 0)
    if not antigas or not eh_arte(antigas[0]):
        return  # já tem foto do imóvel na capa
    if not all(eh_arte(f) for f in antigas):
        return  # tem foto real em outra posição: não mexe
    conteudo = None
    for u in fotos_colibex(ref) or []:
        try:
            c = baixar(u)
            if any(bin(dhash(c) ^ a).count("1") <= TOLERANCIA_ARTE for a in ARTES):
                continue  # arte da Miellis
            conteudo = c
            break
        except Exception:
            continue  # arquivo ainda fora do ar
    if conteudo is None:
        resumo["avisos"].append(f"{ref}: só tem artes e a foto da Caixa ainda não está disponível na Colibex")
        return
    if SIMULACAO:
        resumo["selo"].append(f"{ref}: poria a foto da Caixa (vinda do XML) como capa, sem selo")
        return
    img = Image.open(io.BytesIO(conteudo)).convert("RGB")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=92)
    if reconstruir_rapido(iid, ref, antigas, out.getvalue(), antigas[:MAX_FOTOS_SELO - 1]) is None:
        return
    resumo["selo"].append(f"{ref}: foto da Caixa recolocada como capa (o ImobTotal só tinha artes)")


def por_selo(iid, ref, fotos, estado, selos=("financia",)):
    """Galeria dos que têm selo (financiamento e/ou Caixa paga IPTU e condomínio; no máximo 6 fotos):
    [1ª foto do imóvel COM SELO] + outras fotos do imóvel + artes da Miellis."""
    antigas = sorted(fotos, key=lambda f: f.get("posicao") or 0)
    id_selo_antigo = estado.get(ref, {}).get("id_foto_selo")
    originais = [f for f in antigas if f["id"] != id_selo_antigo]
    reais, artes, vistos = [], [], set()
    for f in originais:
        h = _hash_foto(f)
        if h is not None and any(bin(h ^ v).count("1") <= 4 for v in vistos):
            continue  # foto repetida (ex.: a cópia sem selo da versão anterior)
        if h is not None:
            vistos.add(h)
        (artes if eh_arte(f) else reais).append(f)
    so_artes = not reais
    capa_xml = None
    if so_artes:
        # o ImobTotal só tem artes, mas o XML da Colibex traz a foto da Caixa: ela vira a capa
        capa_xml = foto_real_no_xml(ref)
        if capa_xml:
            reais, so_artes = [{"id": "xml", "url": capa_xml}], False
    if so_artes:
        # sem foto da Caixa: o selo vai na 1ª foto da galeria (a 1ª arte da Miellis)
        if not artes:
            resumo["avisos"].append(f"{ref}: sem fotos — selo não aplicado")
            return
        reais, artes = artes[:1], artes[1:]
    resto = (reais[1:] + artes)[:MAX_FOTOS_SELO - 1]
    obs = " (capa era arte de propaganda)" if antigas and eh_arte(antigas[0]) and not id_selo_antigo else ""
    if so_artes:
        obs = " (imóvel sem foto da Caixa: selo na 1ª arte da Miellis)"
    elif capa_xml:
        obs = " (foto da Caixa vinda do XML: o ImobTotal só tinha artes)"
    descricao = (f"selo ({' + '.join(selos)}) na 1ª foto do imóvel + {len(reais[1:][:MAX_FOTOS_SELO - 1])} foto(s) do imóvel"
                 f" + {len(resto) - len(reais[1:][:MAX_FOTOS_SELO - 1])} arte(s) = {1 + len(resto)} fotos{obs}")
    if SIMULACAO:
        resumo["selo"].append(f"{ref}: faria {descricao}")
        return
    capa = capa_com_selo(reais[0]["url"], selos)
    if RECONSTRUCAO_RAPIDA:
        novas = reconstruir_rapido(iid, ref, antigas, capa, resto)
    else:
        novas = reconstruir(iid, ref, antigas, capa, [f["url"] for f in resto])
    if novas is None:
        return
    estado[ref] = {"id_foto_selo": novas[0]["id"], "layout": LAYOUT, "selos": list(selos),
                  "capa": "arte" if so_artes else "real"}
    salvar_estado(estado)
    resumo["selo"].append(f"{ref}: {descricao}")


_xml = None


def fotos_colibex(ref):
    """Fotos originais do imóvel no XML da Colibex (o mesmo que o sync.py enviou)."""
    global _xml
    if _xml is None:
        import sync  # noqa: só para ler o XML, não grava nada
        _xml = sync.ler_xml()
    x = _xml.get(ref)
    return x["fotos"] if x else None


def tirar_selo(iid, ref, fotos, estado, motivo="não aceita mais financiamento"):
    """Volta a galeria original da Colibex (sem selo)."""
    if SIMULACAO:
        resumo["selo"].append(f"{ref}: tiraria o selo ({motivo})")
        return
    originais = fotos_colibex(ref)
    if not originais:
        resumo["avisos"].append(f"{ref}: deixou de aceitar financiamento, mas não está no XML da Colibex — selo mantido")
        return
    antigas = sorted(fotos, key=lambda f: f.get("posicao") or 0)
    if reconstruir(iid, ref, antigas, None, originais) is None:
        return
    estado.pop(ref, None)
    salvar_estado(estado)
    resumo["selo"].append(f"{ref}: selo retirado ({motivo}); fotos originais da Colibex de volta")


def _resultados(r):
    try:
        j = r.json()
    except ValueError:
        return []
    for k in ("resultados", "fotos", "itens", "data"):
        if isinstance(j.get(k), list):
            return j[k]
    return []


def fotos_do_imovel(iid):
    r = api("GET", f"/imoveis/{iid}", params={"nocache": 1})
    return (r.json().get("fotos") or []) if r.ok else []


def ler_estado():
    try:
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def salvar_estado(estado):
    if not SIMULACAO:
        ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- principal

def main():
    if not TOKEN:
        raise SystemExit("Falta IMOBTOTAL_TOKEN")
    log("MODO SIMULAÇÃO — nada será gravado" if SIMULACAO else "MODO REAL")
    try:
        fin = lista_caixa()
    except CaixaForaDoAr:
        # sem a lista oficial não dá para saber quem financia: não mexe em nada e tenta na próxima hora
        resumo["avisos"].append("XML da Colibex indisponível ou pequeno demais — nada foi alterado; tento de novo na próxima rodada")
        escrever_resumo(0)
        return
    imoveis = imoveis_caixa()
    carac = id_caracteristica()
    if not carac:
        resumo["avisos"].append(f"Característica '{NOME_CARACTERISTICA}' não existe no CRM "
                                "(Gestão › Características) — filtro de financiamento pulado nesta rodada")
    estado = ler_estado()
    sem_cota = SEM_SELO
    # a cota de fotos é pequena: quem tem "Caixa paga IPTU e condomínio" (campanha) entra primeiro na fila do selo
    imoveis.sort(key=lambda i: 0 if (fin.get(numero_caixa(i["referencia"])) or {}).get("paga") else 1)

    for im in imoveis:
        ref, iid = im["referencia"], im["id"]
        n = numero_caixa(ref)
        if not n:
            continue
        try:
            ficha = api("GET", f"/imoveis/{iid}", params={"nocache": 1}).json()
            mudancas = {}

            # 1) texto de venda + matrícula (só consulta a Caixa se o link ainda não está no texto)
            link = MATRICULA.format(n=n)
            desc = ficha.get("descricao") or ""
            info = fin.get(n)
            if info:
                tem = True if f'href="{link}"' in desc else tem_matricula(n)
                if tem is None:
                    tem = False  # Caixa bloqueada: segue sem o link (que já não estava no texto); entra quando liberar
                if True:
                    nova = descricao_nova(ficha, info, link if tem else None, tem_regra_10(desc),
                                          DETALHE.format(n=n))
                    if nova != desc:
                        mudancas["descricao"] = nova
                        resumo["matricula"].append(f"{ref}: texto de venda atualizado"
                                                   f"{'' if tem else ' (sem matrícula: PDF não existe na Caixa)'}")
            elif (tem := (True if "<br> " + link in desc else tem_matricula(n))) is not None:
                nova = descricao_com_matricula(ficha.get("descricao"), MATRICULA.format(n=n) if tem else None)
                if nova != (ficha.get("descricao") or ""):
                    mudancas["descricao"] = nova
                    resumo["matricula"].append(f"{ref}: {'link da matrícula colocado' if tem else 'link retirado (PDF sumiu)'}")

            # 1b) FGTS: segue o texto da Caixa de hoje (antes só valia o que estava no cadastro de quando o imóvel foi criado)
            if info and info.get("fgts") is not None and bool(ficha.get("aceita_fgts")) != info["fgts"]:
                mudancas["aceita_fgts"] = info["fgts"]
                resumo["financiamento"].append(f"{ref}: FGTS {'passou a aceitar' if info['fgts'] else 'não aceita (corrigido)'}")

            # 2) financiamento (só se o imóvel está na lista da Caixa de hoje)
            aceita = info["fin"] if info else None
            if carac and aceita is not None:
                atuais = [c["id"] for c in (ficha.get("caracteristicas_detalhe") or []) if c.get("id")]
                if aceita and carac not in atuais:
                    mudancas["caracteristicas"] = atuais + [carac]
                    resumo["financiamento"].append(f"{ref}: marcado 'Aceita Financiamento'")
                elif not aceita and carac in atuais:
                    mudancas["caracteristicas"] = [c for c in atuais if c != carac]
                    resumo["financiamento"].append(f"{ref}: desmarcado (deixou de aceitar)")

            if mudancas and not SIMULACAO:
                r = api("PATCH", f"/imoveis/{iid}", json=mudancas)
                if r.status_code != 200:
                    resumo["erros"].append(f"atualizar {ref}: {r.status_code} {r.text[:200]}")
                time.sleep(PAUSA_ESCRITA)

            # 3) selo na capa
            if not sem_cota and aceita is not None and im.get("publicado"):
                fotos = ficha.get("fotos") or []
                capa = min(fotos, key=lambda f: f.get("posicao") or 0) if fotos else None
                id_selo = estado.get(ref, {}).get("id_foto_selo")
                com_selo = bool(capa and id_selo and capa["id"] == id_selo)
                desejados = tuple(n for n, ligado in (("financia", aceita), ("iptu", info.get("paga"))) if ligado)
                atuais = tuple(estado.get(ref, {}).get("selos", ["financia"])) if com_selo else ()
                refazer = (ref in REFAZER_UMA_VEZ or estado.get(ref, {}).get("capa") == "arte") \
                    and estado.get(ref, {}).get("capa") != "real" and bool(com_selo) \
                    and bool(foto_real_no_xml(ref))  # selo na arte e a foto da Caixa já voltou no XML
                if desejados and (refazer or not (com_selo and estado[ref].get("layout") == LAYOUT and atuais == desejados)):
                    por_selo(iid, ref, fotos, estado, desejados)
                elif not desejados and id_selo:
                    tirar_selo(iid, ref, fotos, estado, "sem financiamento e sem IPTU/condomínio pagos pela Caixa")
                elif not desejados and ref in estado:
                    estado.pop(ref)
                    salvar_estado(estado)
                if not desejados and not id_selo:
                    repor_capa_real(iid, ref, fotos, estado)
        except SemCotaFoto:
            sem_cota = True
            resumo["avisos"].append("Cota de fotos da rodada acabou — o selo continua na próxima rodada")
        except Exception as e:  # um imóvel com problema não derruba a rodada
            resumo["erros"].append(f"{ref}: {type(e).__name__}: {e}")

    escrever_resumo(len(imoveis))
    if len(resumo["erros"]) > 5:
        sys.exit(1)


def escrever_resumo(n):
    linhas = [f"# Extras Caixa (matrícula, financiamento, selo) {'(SIMULAÇÃO)' if SIMULACAO else ''}",
              f"- Imóveis Caixa verificados: **{n}**",
              f"- Texto/matrícula: **{len(resumo['matricula'])}** alterados",
              f"- Financiamento: **{len(resumo['financiamento'])}** alterados",
              f"- Selo: **{len(resumo['selo'])}** alterados",
              f"- Erros: **{len(resumo['erros'])}**"]
    for k in ("avisos", "erros", "matricula", "financiamento", "selo"):
        if resumo[k]:
            linhas.append(f"\n## {k.capitalize()}")
            linhas += [f"- {i}" for i in resumo[k][:400]]
    texto = "\n".join(linhas)
    print(texto)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(texto + "\n")


if __name__ == "__main__":
    main()
