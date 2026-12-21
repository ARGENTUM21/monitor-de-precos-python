# Monitor de Preços em Python

![Monitor de Preços](docs/capa.svg)

![Python](https://img.shields.io/badge/python-3.10%2B-blue) ![dependências](https://img.shields.io/badge/depend%C3%AAncias-nenhuma%20(s%C3%B3%20stdlib)-green) [![testes](https://github.com/ARGENTUM21/monitor-de-precos-python/actions/workflows/testes.yml/badge.svg)](https://github.com/ARGENTUM21/monitor-de-precos-python/actions/workflows/testes.yml) ![licença MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-green) ![testes](https://img.shields.io/badge/testes-33%20testes-brightgreen)

Demo de estudo que cadastra produtos com **preço-alvo**, extrai o preço
de uma página HTML, guarda o **histórico de leituras em SQLite** (com
timestamp) e gera **alerta** quando o preço cai em relação à leitura
anterior ou atinge o alvo.

Usa **só a biblioteca padrão** (`urllib`, `html.parser`, `sqlite3`,
`argparse`, `decimal`) — nada para instalar. Sou desenvolvedor Python
(ADS, Estácio), de Aracaju/SE, focado em automação de processos, APIs
e IA aplicada; este projeto é um exercício de portfólio do fluxo
*coletar → interpretar → persistir → alertar*.

> **Uso responsável:** isto é uma demonstração, não uma ferramenta de
> coleta em massa. A demo e os testes rodam **offline**, com HTML de
> exemplo incluído. Se você apontar o `verificar` (sem `--html`) para
> um site real, respeite o `robots.txt` e os termos de uso dele, não
> faça requisições em excesso e **não tente contornar bloqueios**
> (403, CAPTCHA, login, anti-bot): o programa faz uma única requisição
> identificada e, se for bloqueado, apenas reporta o erro e para.
> O programa **não** interpreta `robots.txt` automaticamente — essa
> checagem é responsabilidade de quem roda.

## Como rodar (demo offline)

Requer Python 3.10+. Sem dependências:

```bash
git clone https://github.com/ARGENTUM21/monitor-de-precos-python.git
cd monitor-de-precos-python

python monitor_precos.py adicionar --nome "Fone de ouvido fictício" \
    --url https://example.com/fone --preco-alvo "1.350,00"
python monitor_precos.py listar
python monitor_precos.py verificar 1 --html exemplos/produto.html
python monitor_precos.py verificar 1 --html exemplos/produto-promocao.html
python monitor_precos.py historico 1
```

Saída real dessa sequência (execução local; os timestamps variam):

```text
Produto #1 cadastrado: Fone de ouvido fictício
  URL: https://example.com/fone
  Preço-alvo: R$ 1.350,00
#1 Fone de ouvido fictício — alvo R$ 1.350,00 — último preço: sem leituras
    https://example.com/fone
Produto #1: Fone de ouvido fictício
Preço atual: R$ 1.299,90
Preço-alvo: R$ 1.350,00
Leitura anterior: nenhuma (primeira verificação)
ALERTA: preço R$ 1.299,90 atingiu o alvo de R$ 1.350,00
Registrado no histórico em 2026-12-19T22:35:41+00:00
Produto #1: Fone de ouvido fictício
Preço atual: R$ 1.149,90
Preço-alvo: R$ 1.350,00
Leitura anterior: R$ 1.299,90
ALERTA: preço caiu 11,5% — de R$ 1.299,90 para R$ 1.149,90
ALERTA: preço R$ 1.149,90 atingiu o alvo de R$ 1.350,00
Registrado no histórico em 2026-12-19T22:35:41+00:00
Histórico de #1 Fone de ouvido fictício (alvo R$ 1.350,00):
  2026-12-19T22:35:41+00:00  R$ 1.149,90  (html-local)
  2026-12-19T22:35:41+00:00  R$ 1.299,90  (html-local)
```

O banco padrão é `precos.db` no diretório atual (criado na primeira
execução). Para usar outro arquivo, `--db caminho.db` funciona antes
ou depois do subcomando. `--verbose` mostra os logs (inclusive os
alertas) no stderr; sem ele, os alertas saem só no stdout.

Opcionalmente, `pip install .` instala o comando `monitor-precos`
equivalente.

## Comandos

| Comando | O que faz |
| --- | --- |
| `adicionar --nome N --url U --preco-alvo V` | Cadastra produto (URL única; alvo aceita `1.350,00` ou `1350.00`) |
| `listar` | Produtos cadastrados, alvo e último preço lido |
| `verificar ID [--html ARQUIVO]` | Extrai o preço, compara, alerta e registra no histórico. Com `--html`, lê arquivo local (offline); sem, busca a URL cadastrada |
| `historico ID [--limite N]` | Últimas leituras (padrão 20), da mais recente para a mais antiga |

Erros esperados (URL inválida, HTML sem preço, arquivo inexistente,
produto inexistente, URL duplicada) imprimem `Erro: ...` no stderr e
saem com código **1**; erro de uso do CLI sai com código 2 (argparse).
Exemplo:

```text
$ python monitor_precos.py verificar 1 --html exemplos/produto-sem-preco.html
Erro: nenhum preço encontrado no HTML (sem meta tag de preço, JSON-LD ou padrão 'R$' no texto)
```

## Como o preço é extraído

Parser tolerante a HTML malformado (`html.parser`), nesta ordem de
preferência:

1. **Meta tags** — `product:price:amount`, `og:price:amount`,
   `price` / `itemprop="price"`;
2. **JSON-LD** — `offers.price`, `price` ou `lowPrice`, inclusive
   dentro de listas e `@graph` (JSON quebrado é ignorado, não quebra
   a extração);
3. **Texto visível** — primeiro padrão `R$ ...` válido da página.

Formatos aceitos (convertidos com `Decimal`, sem erro de float):

| Entrada | Valor |
| --- | --- |
| `R$ 1.299,90` | 1299.90 |
| `89,90` | 89.90 |
| `1.299` | 1299.00 (ponto de milhar) |
| `1299.90` / `1,299.90` | 1299.90 (meta tag / JSON-LD) |

Preço zero, negativo ou não numérico é rejeitado. A URL é validada
antes de qualquer busca: só `http://`/`https://` com host válido.

## Alertas e histórico

A cada `verificar`, a leitura é salva na tabela `leituras` do SQLite
(`produto_id`, `preco`, `coletado_em` em UTC ISO 8601, `fonte` =
`html-local` ou `url`) e comparada:

- **queda** vs. leitura anterior → `ALERTA: preço caiu X% — de ... para ...`;
- **alvo atingido** (preço ≤ alvo) → `ALERTA: preço ... atingiu o alvo de ...`;
- sem queda e acima do alvo → mensagem "Sem alerta".

Se a extração falhar, **nada é registrado** no histórico.

## Exemplos incluídos

- `exemplos/produto.html` — página fictícia com preço na meta tag, no
  JSON-LD e no texto (R$ 1.299,90);
- `exemplos/produto-promocao.html` — mesma página "depois da queda",
  preço só no texto (R$ 1.149,90), para demonstrar o caminho de reserva;
- `exemplos/produto-sem-preco.html` — página sem preço, para o erro.

## Limitações (honestas)

- **Sem JavaScript:** páginas que só mostram o preço depois de rodar
  JS (SPA, carregamento dinâmico) não terão o preço no HTML bruto.
- **Primeiro `R$` do texto:** no caminho de reserva, páginas com
  vários valores (parcela, frete, "de/por") podem devolver um valor
  que não é o preço de venda — por isso meta tag e JSON-LD têm
  prioridade, mas nem toda loja os publica.
- **Só BRL:** assume real; a moeda declarada na página não é conferida.
- **Sem agendamento nem notificação:** roda quando você chama (dá para
  agendar por fora, ex.: cron/Agendador de Tarefas); o alerta é
  stdout/log, sem e-mail/Telegram.
- **Sem contorno de bloqueio:** login, CAPTCHA e anti-bot encerram a
  verificação com erro — por desenho.
- É uma demo de estudo: para monitorar preços de verdade, prefira
  APIs oficiais/afiliados da loja quando existirem.

## Testes

33 testes `unittest`, todos offline (HTML de exemplo, SQLite em
memória/temporário e busca de URL simulada com um abridor falso —
nenhum acesso à rede):

```bash
python -m unittest test_monitor_precos -v
```

Cobrem: formatos de preço BR e de meta/JSON-LD, prioridade
meta > JSON-LD > texto, JSON-LD quebrado, HTML malformado/sem preço,
validação de URL, cadastro/duplicidade, histórico ordenado com
timestamp, lógica de alerta (queda, alvo, sem alerta), erros da CLI
(código 1) e o fluxo completo `adicionar → listar → verificar →
historico`.

## Estrutura

```text
monitor_precos.py          # programa inteiro (CLI + extração + SQLite)
test_monitor_precos.py     # 33 testes offline
exemplos/                  # HTMLs fictícios da demo
pyproject.toml             # metadados; zero dependências
```

## Licença

MIT — veja [LICENSE](LICENSE).
