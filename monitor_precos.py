"""Monitor de preços em Python (demo de estudo, só biblioteca padrão).

Cadastra produtos com preço-alvo, extrai o preço de uma página HTML
(meta tags, JSON-LD ou padrão ``R$`` no texto), guarda o histórico de
leituras em SQLite e avisa quando o preço cai em relação à leitura
anterior ou atinge o alvo.

Uso típico (offline, com o HTML de exemplo incluído)::

    python monitor_precos.py adicionar --nome "Fone fictício" \\
        --url https://example.com/fone --preco-alvo "1.350,00"
    python monitor_precos.py listar
    python monitor_precos.py verificar 1 --html exemplos/produto.html
    python monitor_precos.py historico 1

Sem ``--html``, ``verificar`` busca a URL cadastrada com ``urllib``.
Isso é apenas uma demonstração: antes de apontar para um site real,
respeite o ``robots.txt`` e os termos de uso dele, não faça requisições
em excesso e não tente contornar bloqueios (403, CAPTCHA, login etc.) —
se o site bloquear, o programa só reporta o erro e para.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable, Optional, Union
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())  # quem usa a lib decide o log

DB_PADRAO = "precos.db"
_CENTAVO = Decimal("0.01")
_LIMITE_HTML_BYTES = 2_000_000

# Meta tags aceitas, em ordem de preferência.
_META_PRECO = (
    "product:price:amount",
    "og:price:amount",
    "twitter:data1",
    "price",
)

_RE_PRECO_TEXTO = re.compile(r"R\$\s*([0-9][0-9.,]*)")


class ErroMonitor(Exception):
    """Erro esperado do programa (mensagem pronta para o usuário)."""


class URLInvalidaError(ErroMonitor, ValueError):
    """URL fora do formato http(s)://host aceito."""


class PrecoInvalidoError(ErroMonitor, ValueError):
    """Valor de preço não interpretável ou não positivo."""


class PrecoNaoEncontradoError(ErroMonitor):
    """Nenhum preço reconhecível no HTML analisado."""


class ProdutoNaoEncontradoError(ErroMonitor):
    """Produto inexistente no banco."""


class ErroBuscaError(ErroMonitor):
    """Falha ao buscar a URL (rede, HTTP, timeout...)."""


# ---------------------------------------------------------------------------
# Valores monetários (formato brasileiro e variantes de meta/JSON-LD)
# ---------------------------------------------------------------------------

def _quantizar(valor: Decimal) -> Decimal:
    return valor.quantize(_CENTAVO, rounding=ROUND_HALF_UP)


def parse_valor(texto: Union[str, int, float, Decimal]) -> Decimal:
    """Converte um preço em texto/número para ``Decimal`` com 2 casas.

    Aceita os formatos comuns no Brasil e em meta tags/JSON-LD:

    >>> parse_valor("1.299,90")
    Decimal('1299.90')
    >>> parse_valor("R$ 89,90")
    Decimal('89.90')
    >>> parse_valor("1299.90")
    Decimal('1299.90')
    >>> parse_valor("1.299")
    Decimal('1299.00')

    Regras: com vírgula e ponto, o último separador é o decimal
    (``1.299,90`` e ``1,299.90`` funcionam); só vírgula é decimal
    (``89,90``); só ponto com grupos de 3 dígitos é milhar
    (``1.299`` = 1299), senão é decimal (``1299.90``).
    Levanta :class:`PrecoInvalidoError` para texto vazio/sem número,
    zero ou negativo.
    """
    if isinstance(texto, Decimal):
        valor = texto
    elif isinstance(texto, (int, float)):
        valor = Decimal(str(texto))
    elif isinstance(texto, str):
        bruto = texto.strip().replace("\xa0", " ")
        bruto = re.sub(r"(?i)^R\$\s*", "", bruto).strip()
        bruto = bruto.rstrip(".,").replace(" ", "")
        if not bruto or not re.fullmatch(r"[0-9.,]+", bruto):
            raise PrecoInvalidoError(f"preço não reconhecido: {texto!r}")
        try:
            valor = Decimal(_normalizar_numero(bruto))
        except InvalidOperation:
            raise PrecoInvalidoError(
                f"preço não reconhecido: {texto!r}") from None
    else:
        raise PrecoInvalidoError(f"preço não reconhecido: {texto!r}")
    if valor <= 0:
        raise PrecoInvalidoError(f"preço deve ser positivo: {texto!r}")
    return _quantizar(valor)


def _normalizar_numero(bruto: str) -> str:
    """Transforma '1.299,90'/'1,299.90'/'1.299' em texto p/ Decimal."""
    tem_ponto = "." in bruto
    tem_virgula = "," in bruto
    if tem_ponto and tem_virgula:
        if bruto.rfind(",") > bruto.rfind("."):  # 1.299,90
            return bruto.replace(".", "").replace(",", ".")
        return bruto.replace(",", "")  # 1,299.90
    if tem_virgula:  # 89,90 (vírgula decimal)
        partes = bruto.split(",")
        if len(partes) > 2:  # 1,299,000 -> milhar
            return bruto.replace(",", "")
        return bruto.replace(",", ".")
    if tem_ponto:
        partes = bruto.split(".")
        # 1.299 / 1.299.000: grupos de 3 dígitos = separador de milhar.
        if all(len(p) == 3 for p in partes[1:]):
            return bruto.replace(".", "")
        if len(partes) > 2:
            raise InvalidOperation(bruto)
        return bruto  # 1299.90
    return bruto


def formatar_preco(valor: Union[Decimal, float, int]) -> str:
    """``Decimal('1299.9')`` -> ``'R$ 1.299,90'``."""
    numero = _quantizar(Decimal(str(valor)))
    inteiro, _, centavos = f"{numero:.2f}".partition(".")
    grupos = []
    while len(inteiro) > 3:
        grupos.append(inteiro[-3:])
        inteiro = inteiro[:-3]
    grupos.append(inteiro)
    return "R$ " + ".".join(reversed(grupos)) + "," + centavos


# ---------------------------------------------------------------------------
# Validação de URL
# ---------------------------------------------------------------------------

def validar_url(url: str) -> str:
    """Valida e devolve a URL; levanta :class:`URLInvalidaError`."""
    if not isinstance(url, str) or not url.strip() or " " in url.strip():
        raise URLInvalidaError(f"URL inválida: {url!r}")
    url = url.strip()
    partes = urlparse(url)
    host = partes.hostname or ""
    if partes.scheme not in ("http", "https") or not host:
        raise URLInvalidaError(
            f"URL inválida (esperado http:// ou https:// com host): {url!r}")
    if "." not in host and host != "localhost":
        raise URLInvalidaError(f"URL inválida (host sem domínio): {url!r}")
    return url


# ---------------------------------------------------------------------------
# Extração de preço do HTML
# ---------------------------------------------------------------------------

class _ParserPreco(HTMLParser):
    """Coleta meta tags, blocos JSON-LD e texto visível, tolerando
    HTML malformado (tags sem fechar, atributos estranhos etc.)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.metas: list[tuple[str, str]] = []       # (chave, conteúdo)
        self.json_ld: list[str] = []
        self.textos: list[str] = []
        self._em_script_ld = False
        self._ignorar_texto = 0  # dentro de <script>/<style>
        self._buffer_ld: list[str] = []

    def handle_starttag(self, tag, attrs):
        atributos = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            chave = (atributos.get("property") or atributos.get("name")
                     or atributos.get("itemprop") or "").strip().lower()
            conteudo = atributos.get("content", "").strip()
            if chave and conteudo:
                self.metas.append((chave, conteudo))
        elif tag == "script":
            self._ignorar_texto += 1
            if atributos.get("type", "").strip().lower() == "application/ld+json":
                self._em_script_ld = True
                self._buffer_ld = []
        elif tag == "style":
            self._ignorar_texto += 1

    def handle_endtag(self, tag):
        if tag == "script":
            if self._em_script_ld:
                self.json_ld.append("".join(self._buffer_ld))
                self._em_script_ld = False
            self._ignorar_texto = max(0, self._ignorar_texto - 1)
        elif tag == "style":
            self._ignorar_texto = max(0, self._ignorar_texto - 1)

    def handle_data(self, data):
        if self._em_script_ld:
            self._buffer_ld.append(data)
        elif self._ignorar_texto == 0 and data.strip():
            self.textos.append(data.strip())


def _preco_em_json_ld(obj) -> Optional[Decimal]:
    """Procura ``offers.price``/``price``/``lowPrice`` recursivamente."""
    if isinstance(obj, dict):
        # offers primeiro: é onde lojas costumam pôr o preço de venda.
        for chave in ("offers", "price", "lowPrice"):
            if chave in obj:
                achado = _preco_em_json_ld(obj[chave]) \
                    if chave == "offers" else _tentar_parse(obj[chave])
                if achado is not None:
                    return achado
        for valor in obj.values():
            achado = _preco_em_json_ld(valor)
            if achado is not None:
                return achado
    elif isinstance(obj, list):
        for item in obj:
            achado = _preco_em_json_ld(item)
            if achado is not None:
                return achado
    return None


def _tentar_parse(valor) -> Optional[Decimal]:
    try:
        return parse_valor(valor)
    except (PrecoInvalidoError, TypeError):
        return None


def extrair_preco_html(html: Union[str, bytes]) -> Decimal:
    """Extrai o preço de um HTML, nesta ordem de preferência:

    1. meta tags de preço (``product:price:amount``, ``og:price:amount``,
       ``price``/``itemprop="price"``);
    2. JSON-LD (``offers.price``, ``price``, ``lowPrice``);
    3. primeiro padrão ``R$ ...`` do texto visível.

    Levanta :class:`PrecoNaoEncontradoError` se nada for reconhecido.
    Limitação conhecida: no passo 3, páginas com vários valores
    (parcelas, frete, "de/por") podem devolver o primeiro ``R$`` da
    página, que nem sempre é o preço de venda — por isso meta/JSON-LD
    têm prioridade.
    """
    if isinstance(html, bytes):
        html = html.decode("utf-8", errors="replace")
    parser = _ParserPreco()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # HTML muito quebrado: usa o que já foi coletado
        logger.debug("parser interrompido; usando coleta parcial",
                     exc_info=True)

    metas = dict(parser.metas)
    for chave in _META_PRECO:
        if chave in metas:
            preco = _tentar_parse(metas[chave])
            if preco is not None:
                return preco

    for bloco in parser.json_ld:
        try:
            dados = json.loads(bloco)
        except (json.JSONDecodeError, ValueError):
            continue  # JSON-LD quebrado não impede os próximos passos
        preco = _preco_em_json_ld(dados)
        if preco is not None:
            return preco

    texto = " ".join(parser.textos)
    for correspondencia in _RE_PRECO_TEXTO.finditer(texto):
        preco = _tentar_parse(correspondencia.group(1))
        if preco is not None:
            return preco

    raise PrecoNaoEncontradoError(
        "nenhum preço encontrado no HTML "
        "(sem meta tag de preço, JSON-LD ou padrão 'R$' no texto)")


# ---------------------------------------------------------------------------
# Busca da página (opcional; a demo/testes são offline)
# ---------------------------------------------------------------------------

def buscar_html(url: str, timeout: float = 10.0,
                abrir: Callable = urlopen) -> str:
    """Busca o HTML da URL com ``urllib`` (1 requisição, sem retries).

    Respeite ``robots.txt``/termos do site antes de usar isto num site
    real. Bloqueios (403, CAPTCHA...) viram :class:`ErroBuscaError` —
    o programa não tenta contorná-los.
    """
    url = validar_url(url)
    requisicao = Request(url, headers={
        "User-Agent": "monitor-de-precos-python/1.0 "
                      "(demo de estudo; respeite robots.txt)",
        "Accept": "text/html",
    })
    try:
        with abrir(requisicao, timeout=timeout) as resposta:
            corpo = resposta.read(_LIMITE_HTML_BYTES + 1)
            charset = None
            cabecalhos = getattr(resposta, "headers", None)
            if cabecalhos is not None and hasattr(
                    cabecalhos, "get_content_charset"):
                charset = cabecalhos.get_content_charset()
    except HTTPError as erro:
        raise ErroBuscaError(
            f"site respondeu HTTP {erro.code} para {url} "
            "(sem tentativa de contornar o bloqueio)") from erro
    except (URLError, TimeoutError, OSError) as erro:
        raise ErroBuscaError(f"falha ao buscar {url}: {erro}") from erro
    return corpo[:_LIMITE_HTML_BYTES].decode(
        charset or "utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Banco SQLite: produtos e histórico de leituras
# ---------------------------------------------------------------------------

@dataclass
class Produto:
    id: int
    nome: str
    url: str
    preco_alvo: Decimal
    criado_em: str


@dataclass
class Leitura:
    id: int
    produto_id: int
    preco: Decimal
    coletado_em: str
    fonte: str


@dataclass
class ResultadoVerificacao:
    produto: Produto
    preco_atual: Decimal
    preco_anterior: Optional[Decimal]
    coletado_em: str
    alertas: list[str] = field(default_factory=list)


def _agora_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def conectar(db: Union[str, Path] = DB_PADRAO) -> sqlite3.Connection:
    """Abre (criando se preciso) o SQLite e garante as tabelas."""
    conexao = sqlite3.connect(str(db))
    conexao.row_factory = sqlite3.Row
    conexao.execute("PRAGMA foreign_keys = ON")
    conexao.executescript(
        """
        CREATE TABLE IF NOT EXISTS produtos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            url TEXT NOT NULL UNIQUE,
            preco_alvo REAL NOT NULL CHECK (preco_alvo > 0),
            criado_em TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS leituras (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            produto_id INTEGER NOT NULL REFERENCES produtos(id),
            preco REAL NOT NULL CHECK (preco > 0),
            coletado_em TEXT NOT NULL,
            fonte TEXT NOT NULL
        );
        """
    )
    conexao.commit()
    return conexao


def _linha_para_produto(linha: sqlite3.Row) -> Produto:
    return Produto(id=linha["id"], nome=linha["nome"], url=linha["url"],
                   preco_alvo=_quantizar(Decimal(str(linha["preco_alvo"]))),
                   criado_em=linha["criado_em"])


def adicionar_produto(conexao: sqlite3.Connection, nome: str, url: str,
                      preco_alvo: Union[str, float, Decimal]) -> Produto:
    """Cadastra produto; valida nome, URL e alvo (> 0, aceita '1.299,90')."""
    if not nome or not nome.strip():
        raise ErroMonitor("nome do produto não pode ser vazio")
    url = validar_url(url)
    alvo = parse_valor(preco_alvo)
    try:
        cursor = conexao.execute(
            "INSERT INTO produtos (nome, url, preco_alvo, criado_em) "
            "VALUES (?, ?, ?, ?)",
            (nome.strip(), url, float(alvo), _agora_iso()))
        conexao.commit()
    except sqlite3.IntegrityError:
        raise ErroMonitor(
            f"já existe um produto cadastrado com a URL {url}") from None
    return obter_produto(conexao, cursor.lastrowid)


def obter_produto(conexao: sqlite3.Connection, produto_id: int) -> Produto:
    linha = conexao.execute(
        "SELECT * FROM produtos WHERE id = ?", (produto_id,)).fetchone()
    if linha is None:
        raise ProdutoNaoEncontradoError(
            f"produto #{produto_id} não encontrado "
            "(use 'listar' para ver os cadastrados)")
    return _linha_para_produto(linha)


def listar_produtos(conexao: sqlite3.Connection) -> list[Produto]:
    linhas = conexao.execute(
        "SELECT * FROM produtos ORDER BY id").fetchall()
    return [_linha_para_produto(linha) for linha in linhas]


def registrar_leitura(conexao: sqlite3.Connection, produto_id: int,
                      preco: Union[str, float, Decimal],
                      coletado_em: Optional[str] = None,
                      fonte: str = "html-local") -> Leitura:
    obter_produto(conexao, produto_id)  # valida existência
    valor = parse_valor(preco)
    quando = coletado_em or _agora_iso()
    cursor = conexao.execute(
        "INSERT INTO leituras (produto_id, preco, coletado_em, fonte) "
        "VALUES (?, ?, ?, ?)",
        (produto_id, float(valor), quando, fonte))
    conexao.commit()
    return Leitura(id=cursor.lastrowid, produto_id=produto_id, preco=valor,
                   coletado_em=quando, fonte=fonte)


def historico(conexao: sqlite3.Connection, produto_id: int,
              limite: int = 20) -> list[Leitura]:
    """Últimas leituras do produto, da mais recente para a mais antiga."""
    obter_produto(conexao, produto_id)
    if limite <= 0:
        raise ErroMonitor("limite do histórico deve ser positivo")
    linhas = conexao.execute(
        "SELECT * FROM leituras WHERE produto_id = ? "
        "ORDER BY coletado_em DESC, id DESC LIMIT ?",
        (produto_id, limite)).fetchall()
    return [Leitura(id=l["id"], produto_id=l["produto_id"],
                    preco=_quantizar(Decimal(str(l["preco"]))),
                    coletado_em=l["coletado_em"], fonte=l["fonte"])
            for l in linhas]


def ultima_leitura(conexao: sqlite3.Connection,
                   produto_id: int) -> Optional[Leitura]:
    leituras = historico(conexao, produto_id, limite=1)
    return leituras[0] if leituras else None


# ---------------------------------------------------------------------------
# Lógica de alerta e verificação
# ---------------------------------------------------------------------------

def avaliar_alertas(preco_atual: Decimal, preco_alvo: Decimal,
                    preco_anterior: Optional[Decimal] = None) -> list[str]:
    """Alertas de queda vs. leitura anterior e de alvo atingido."""
    alertas: list[str] = []
    if preco_anterior is not None and preco_atual < preco_anterior:
        queda = (preco_anterior - preco_atual) / preco_anterior * 100
        percentual = f"{queda:.1f}".replace(".", ",")
        alertas.append(
            f"ALERTA: preço caiu {percentual}% — de "
            f"{formatar_preco(preco_anterior)} para "
            f"{formatar_preco(preco_atual)}")
    if preco_atual <= preco_alvo:
        alertas.append(
            f"ALERTA: preço {formatar_preco(preco_atual)} atingiu o alvo "
            f"de {formatar_preco(preco_alvo)}")
    return alertas


def verificar_produto(conexao: sqlite3.Connection, produto_id: int,
                      html: Optional[Union[str, bytes]] = None,
                      buscar: Callable[[str], str] = buscar_html
                      ) -> ResultadoVerificacao:
    """Extrai o preço (do ``html`` dado ou buscando a URL), compara com
    a leitura anterior e o alvo, registra no histórico e devolve o
    resultado com os alertas. Se a extração falhar, nada é registrado.
    """
    produto = obter_produto(conexao, produto_id)
    if html is None:
        html = buscar(produto.url)
        fonte = "url"
    else:
        fonte = "html-local"
    preco = extrair_preco_html(html)
    anterior = ultima_leitura(conexao, produto_id)
    preco_anterior = anterior.preco if anterior else None
    leitura = registrar_leitura(conexao, produto_id, preco, fonte=fonte)
    alertas = avaliar_alertas(preco, produto.preco_alvo, preco_anterior)
    for alerta in alertas:
        logger.warning("%s (%s)", alerta, produto.nome)
    logger.info("produto #%s: %s registrado em %s",
                produto.id, formatar_preco(preco), leitura.coletado_em)
    return ResultadoVerificacao(
        produto=produto, preco_atual=preco, preco_anterior=preco_anterior,
        coletado_em=leitura.coletado_em, alertas=alertas)


# ---------------------------------------------------------------------------
# CLI (argparse)
# ---------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    comum = argparse.ArgumentParser(add_help=False)
    comum.add_argument("--db", default=argparse.SUPPRESS,
                       help=f"arquivo SQLite (padrão: {DB_PADRAO})")
    comum.add_argument("--verbose", action="store_true",
                       default=argparse.SUPPRESS,
                       help="mostra logs detalhados no stderr")

    parser = argparse.ArgumentParser(
        prog="monitor_precos.py",
        description="Monitor de preços (demo): cadastra produtos, extrai "
                    "preço de HTML, guarda histórico em SQLite e alerta "
                    "em quedas. Respeite robots.txt/termos dos sites.")
    parser.add_argument("--db", default=argparse.SUPPRESS,
                        help=f"arquivo SQLite (padrão: {DB_PADRAO})")
    parser.add_argument("--verbose", action="store_true",
                        default=argparse.SUPPRESS,
                        help="mostra logs detalhados no stderr")
    sub = parser.add_subparsers(dest="comando", required=True)

    p_add = sub.add_parser("adicionar", parents=[comum],
                           help="cadastra um produto com preço-alvo")
    p_add.add_argument("--nome", required=True, help="nome do produto")
    p_add.add_argument("--url", required=True, help="URL do produto")
    p_add.add_argument("--preco-alvo", required=True,
                       help='preço-alvo, ex.: "1.350,00" ou 1350.00')

    sub.add_parser("listar", parents=[comum],
                   help="lista os produtos cadastrados")

    p_ver = sub.add_parser(
        "verificar", parents=[comum],
        help="verifica o preço agora e registra no histórico")
    p_ver.add_argument("id", type=int, help="id do produto (ver 'listar')")
    p_ver.add_argument("--html", metavar="ARQUIVO",
                       help="lê o HTML de um arquivo local (demo offline) "
                            "em vez de buscar a URL")

    p_hist = sub.add_parser("historico", parents=[comum],
                            help="mostra o histórico de leituras")
    p_hist.add_argument("id", type=int, help="id do produto")
    p_hist.add_argument("--limite", type=int, default=20,
                        help="quantas leituras mostrar (padrão: 20)")
    return parser


def _cmd_adicionar(conexao, args) -> int:
    produto = adicionar_produto(conexao, args.nome, args.url,
                                args.preco_alvo)
    print(f"Produto #{produto.id} cadastrado: {produto.nome}")
    print(f"  URL: {produto.url}")
    print(f"  Preço-alvo: {formatar_preco(produto.preco_alvo)}")
    return 0


def _cmd_listar(conexao, args) -> int:
    produtos = listar_produtos(conexao)
    if not produtos:
        print("Nenhum produto cadastrado. Use 'adicionar' para começar.")
        return 0
    for produto in produtos:
        ultima = ultima_leitura(conexao, produto.id)
        ultimo_preco = (formatar_preco(ultima.preco) if ultima
                        else "sem leituras")
        print(f"#{produto.id} {produto.nome} — alvo "
              f"{formatar_preco(produto.preco_alvo)} — último preço: "
              f"{ultimo_preco}")
        print(f"    {produto.url}")
    return 0


def _cmd_verificar(conexao, args) -> int:
    html = None
    if args.html:
        caminho = Path(args.html)
        if not caminho.is_file():
            raise ErroMonitor(f"arquivo HTML não encontrado: {args.html}")
        html = caminho.read_bytes()
    resultado = verificar_produto(conexao, args.id, html=html)
    produto = resultado.produto
    print(f"Produto #{produto.id}: {produto.nome}")
    print(f"Preço atual: {formatar_preco(resultado.preco_atual)}")
    print(f"Preço-alvo: {formatar_preco(produto.preco_alvo)}")
    if resultado.preco_anterior is not None:
        print("Leitura anterior: "
              f"{formatar_preco(resultado.preco_anterior)}")
    else:
        print("Leitura anterior: nenhuma (primeira verificação)")
    if resultado.alertas:
        for alerta in resultado.alertas:
            print(alerta)
    else:
        print("Sem alerta: preço acima do alvo e sem queda "
              "em relação à leitura anterior.")
    print(f"Registrado no histórico em {resultado.coletado_em}")
    return 0


def _cmd_historico(conexao, args) -> int:
    produto = obter_produto(conexao, args.id)
    leituras = historico(conexao, args.id, limite=args.limite)
    print(f"Histórico de #{produto.id} {produto.nome} "
          f"(alvo {formatar_preco(produto.preco_alvo)}):")
    if not leituras:
        print("  Nenhuma leitura ainda. Rode 'verificar' primeiro.")
        return 0
    for leitura in leituras:
        print(f"  {leitura.coletado_em}  {formatar_preco(leitura.preco)}"
              f"  ({leitura.fonte})")
    return 0


_COMANDOS = {
    "adicionar": _cmd_adicionar,
    "listar": _cmd_listar,
    "verificar": _cmd_verificar,
    "historico": _cmd_historico,
}


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(
        level=logging.INFO if getattr(args, "verbose", False)
        else logging.CRITICAL,
        format="%(levelname)s %(message)s", force=True)
    conexao = conectar(getattr(args, "db", DB_PADRAO))
    try:
        return _COMANDOS[args.comando](conexao, args)
    except ErroMonitor as erro:
        print(f"Erro: {erro}", file=sys.stderr)
        return 1
    finally:
        conexao.close()


if __name__ == "__main__":
    raise SystemExit(main())
