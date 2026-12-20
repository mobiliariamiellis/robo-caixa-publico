"""
Texto de venda dos Retomados CAIXA (descrição do anúncio), montado com os dados do ImobTotal
e da lista oficial da Caixa. Usado pelo extras_caixa.py.
"""
import re

WHATSAPP = "(51) 99855-8500"
WHATSAPP_LINK = "https://wa.me/5551998558500"
CRECI = "26.788"
MINUSCULAS = {"de", "da", "do", "das", "dos", "e"}
# frase do "Bom saber" (também serve de marca para as próximas rodadas)
BOM_SABER = ("<b>Bom saber:</b> se houver condomínio ou IPTU em atraso, pelas regras da CAIXA o comprador "
             "paga no máximo até 10% do valor de avaliação; o que passar disso a CAIXA paga.")


def reais(v):
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def bonito(s):
    """'RUA VALTER DE AZEREDO, N. 200 APTO. 505' -> 'Rua Valter de Azeredo, nº 200 Apto. 505'"""
    s = re.sub(r"\s+", " ", (s or "").strip(" ,"))
    pal = s.lower().split(" ")
    out = " ".join(p if (i and p in MINUSCULAS) else p[:1].upper() + p[1:] for i, p in enumerate(pal))
    return re.sub(r"\bN\.\s*", "nº ", out)


def _num(v):
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return 0
    return v if v > 0 else 0


def _area(v):
    """51.0 -> '51' · 228.63 -> '228,63' · 1500 -> '1.500'"""
    if not v:
        return ""
    t = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return t[:-3] if t.endswith(",00") else t


def descricao_nova(ficha, caixa, link_matricula, tinha_regra_10, link_proposta=None):
    """
    ficha: GET /imoveis/{id} do ImobTotal
    caixa: linha da lista da Caixa {fin, endereco, modalidade}
    link_matricula: URL do PDF ou None
    tinha_regra_10: a descrição original trazia a regra dos 10% (condomínio/IPTU)
    link_proposta: página do imóvel no site da Caixa (onde se faz a proposta) ou None
    caixa["paga"]: o XML diz que a CAIXA paga tributos e condomínio integralmente
    """
    tipo = (ficha.get("tipo") or "Imóvel").strip()
    dorm = int(_num(ficha.get("dormitorios")))
    banh = int(_num(ficha.get("banheiros")))
    vagas = int(_num(ficha.get("vagas")))
    priv = _num(ficha.get("area_privativa")) or _num(ficha.get("area_util"))
    terreno = _num(ficha.get("terreno"))
    bairro = bonito(ficha.get("bairro") or "")
    cidade = bonito(ficha.get("cidade") or "")
    aval = _num(ficha.get("preco_venda"))
    preco = _num(ficha.get("preco_especial_venda")) or aval
    pct = int((1 - preco / aval) * 100) if aval and preco and aval > preco * 1.005 else 0
    eh_terreno = "terreno" in tipo.lower()

    # título do texto
    t = tipo
    if dorm and not eh_terreno:
        t += f" de {dorm} quarto{'s' if dorm > 1 else ''}"
    elif eh_terreno and terreno:
        t += f" de {_area(terreno)} m²"
    if pct >= 1:
        t += f" com {pct}% de desconto"
    local = " – ".join(x for x in (", ".join(p for p in (bairro, cidade) if p),) if x)
    if local:
        t += f" – {local}"
    L = [f"<b>{t}</b>", ""]

    # preço
    if pct >= 1:
        L.append(f"De <s>{reais(aval)}</s> por <b>{reais(preco)}</b>: você economiza <b>{reais(aval - preco)}</b>.")
    elif preco:
        L.append(f"Por <b>{reais(preco)}</b>.")
    L.append("")

    # condições
    if caixa.get("fin"):
        L.append("✅ Aceita <b>financiamento CAIXA</b>")
    fgts = caixa.get("fgts") if caixa.get("fgts") is not None else ficha.get("aceita_fgts")
    if fgts:
        L.append("✅ Aceita <b>FGTS</b>")
    if not caixa.get("fin") and not fgts:
        L.append("✅ Pagamento à vista com desconto")
    if caixa.get("paga"):
        L.append("✅ <b>IPTU e condomínio pagos pela CAIXA</b> (confira as regras no anúncio da CAIXA)")
    L.append("✅ Imóvel retomado pela CAIXA, com documentação conferida pela nossa equipe")
    if caixa.get("modalidade"):
        L.append(f"📌 Modalidade de venda: {caixa['modalidade'].strip()}")
    L.append("")

    # endereço e medidas
    end = bonito(caixa.get("endereco") or "")
    lugar = ", ".join(p for p in (end, bairro, (cidade + "/RS") if cidade else "") if p)
    if lugar:
        L.append(f"📍 {lugar}")
    medidas = []
    if priv and not eh_terreno:
        medidas.append(f"{_area(priv)} m² privativos")
    if terreno and (eh_terreno or not priv):
        medidas.append(f"{_area(terreno)} m² de terreno")
    if dorm and not eh_terreno:
        medidas.append(f"{dorm} quarto{'s' if dorm > 1 else ''}")
    if banh:
        medidas.append(f"{banh} banheiro{'s' if banh > 1 else ''}")
    if vagas:
        medidas.append(f"{vagas} vaga{'s' if vagas > 1 else ''}")
    if medidas:
        L.append("📐 " + " · ".join(medidas))
    L.append("")

    # como comprar
    L += [
        "<b>Como comprar com a Imobiliária Miellis (intermediação gratuita para você, quem paga a "
        "imobiliária é a CAIXA):</b>",
        f"1. Chame no WhatsApp <a href=\"{WHATSAPP_LINK}\" target=\"_blank\">{WHATSAPP}</a>",
        "2. Simulamos o financiamento e conferimos a documentação" if caixa.get("fin")
        else "2. Tiramos suas dúvidas e conferimos a documentação",
        f"3. Fazemos a proposta no site da CAIXA com o CRECI da Miellis ({CRECI})",
        "4. Acompanhamos você até a escritura e o registro",
        "",
    ]
    if link_proposta:
        L += [f"🔗 <a href=\"{link_proposta}\" target=\"_blank\">Ver este imóvel no site da CAIXA e fazer a proposta</a>", ""]
    if tinha_regra_10 and not caixa.get("paga"):
        L += [BOM_SABER, ""]
    if link_matricula:
        L += [f"📄 <a href=\"{link_matricula}\" target=\"_blank\">Clique aqui para ver a matrícula do imóvel (PDF)</a>", ""]
    L.append("Imobiliária Miellis: 10 anos de experiência em imóveis retomados CAIXA.")
    return " <br> ".join(L).replace(" <br>  <br> ", " <br><br> ")


def tem_regra_10(desc):
    d = desc or ""
    return ("limite de 10%" in d and "Tributos" in d) or "Bom saber:" in d
