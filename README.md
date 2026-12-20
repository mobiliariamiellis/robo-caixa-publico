# robo-caixa
Robô que sincroniza os imóveis Caixa da Colibex com o ImobTotal.

- `sync.py` (de 2 em 2 horas): cadastra, atualiza preço/título e tira do site o que saiu do XML da Colibex.
- `extras_caixa.py` (de hora em hora), só nos imóveis da categoria **Retomados CAIXA**:
  1. põe no fim da descrição **"Matrícula do imóvel:"** com o link do PDF da Caixa
     (`https://venda-imoveis.caixa.gov.br/editais/matricula/RS/NUMERO.pdf`), quando o PDF existe;
  2. marca/desmarca a característica **Aceita Financiamento** conforme a coluna "Financiamento"
     da lista oficial da Caixa (`Lista_imoveis_RS.csv`);
  3. nos que aceitam financiamento, põe o selo **"Imóvel Caixa – Financia 5% de entrada"**
     (`assets/selo_financia.png`) na 1ª foto do imóvel (pulando as artes de propaganda da Miellis; se o imóvel não tem foto da Caixa, vai na 1ª arte),
     e tira o selo quando o imóvel deixa de aceitar financiamento. Controle em `selo_estado.json`.
