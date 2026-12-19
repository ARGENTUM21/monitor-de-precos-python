"""Testes offline do monitor de preços (unittest, sem rede).

Rodar:  python -m unittest test_monitor_precos -v
"""

import contextlib
import io
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError

import monitor_precos as mp

EXEMPLOS = Path(__file__).parent / "exemplos"


def ler_exemplo(nome: str) -> str:
    return (EXEMPLOS / nome).read_text(encoding="utf-8")


class TestParseValor(unittest.TestCase):
    def test_formatos_brasileiros(self):
        casos = {
            "1.299,90": "1299.90",
            "R$ 1.299,90": "1299.90",
            "R$89,90": "89.90",
            "89,90": "89.90",
            "2.499,00": "2499.00",
            "1.299": "1299.00",        # ponto de milhar, sem centavos
            "1.299.000,00": "1299000.00",
            "750": "750.00",
            "0,99": "0.99",
        }
        for texto, esperado in casos.items():
            with self.subTest(texto=texto):
                self.assertEqual(mp.parse_valor(texto), Decimal(esperado))

    def test_formatos_meta_e_json_ld(self):
        self.assertEqual(mp.parse_valor("1299.90"), Decimal("1299.90"))
        self.assertEqual(mp.parse_valor("1,299.90"), Decimal("1299.90"))
        self.assertEqual(mp.parse_valor(1299.9), Decimal("1299.90"))
        self.assertEqual(mp.parse_valor(Decimal("10")), Decimal("10.00"))

    def test_valores_invalidos(self):
        for texto in ("", "abc", "R$", "0,00", "0", "-10,00", None):
            with self.subTest(texto=texto):
                with self.assertRaises(mp.PrecoInvalidoError):
                    mp.parse_valor(texto)

    def test_formatar_preco(self):
        self.assertEqual(mp.formatar_preco(Decimal("1299.9")),
                         "R$ 1.299,90")
        self.assertEqual(mp.formatar_preco(Decimal("89.9")), "R$ 89,90")
        self.assertEqual(mp.formatar_preco(Decimal("1299000")),
                         "R$ 1.299.000,00")


class TestValidarUrl(unittest.TestCase):
    def test_urls_validas(self):
        for url in ("https://example.com/produto",
                    "http://loja.exemplo.com.br/item?id=1",
                    "http://localhost:8000/produto"):
            with self.subTest(url=url):
                self.assertEqual(mp.validar_url(url), url)

    def test_urls_invalidas(self):
        for url in ("", "produto", "example.com/produto",
                    "ftp://example.com/arquivo", "https://",
                    "https://exa mple.com", "https://semdominio"):
            with self.subTest(url=url):
                with self.assertRaises(mp.URLInvalidaError):
                    mp.validar_url(url)


class TestExtrairPreco(unittest.TestCase):
    def test_exemplo_completo(self):
        preco = mp.extrair_preco_html(ler_exemplo("produto.html"))
        self.assertEqual(preco, Decimal("1299.90"))

    def test_exemplo_so_texto(self):
        preco = mp.extrair_preco_html(ler_exemplo("produto-promocao.html"))
        self.assertEqual(preco, Decimal("1149.90"))

    def test_exemplo_sem_preco(self):
        with self.assertRaises(mp.PrecoNaoEncontradoError):
            mp.extrair_preco_html(ler_exemplo("produto-sem-preco.html"))

    def test_meta_tem_prioridade_sobre_texto(self):
        html = ('<meta property="product:price:amount" content="999.90">'
                "<p>de R$ 1.499,90 por tempo limitado</p>")
        self.assertEqual(mp.extrair_preco_html(html), Decimal("999.90"))

    def test_meta_itemprop_formato_br(self):
        html = '<meta itemprop="price" content="1.299,90">'
        self.assertEqual(mp.extrair_preco_html(html), Decimal("1299.90"))

    def test_json_ld_offers(self):
        html = """<script type="application/ld+json">
        {"@type": "Product", "offers": {"price": 749.9}}
        </script><p>sem preço no texto</p>"""
        self.assertEqual(mp.extrair_preco_html(html), Decimal("749.90"))

    def test_json_ld_lista_e_graph(self):
        html = """<script type="application/ld+json">
        {"@graph": [{"@type": "WebPage"},
                    {"@type": "Product",
                     "offers": [{"price": "1.049,90"}]}]}
        </script>"""
        self.assertEqual(mp.extrair_preco_html(html), Decimal("1049.90"))

    def test_json_ld_quebrado_cai_para_texto(self):
        html = ('<script type="application/ld+json">{quebrado</script>'
                "<p>R$ 59,90</p>")
        self.assertEqual(mp.extrair_preco_html(html), Decimal("59.90"))

    def test_texto_primeiro_preco_valido(self):
        html = "<p>Frete R$ 0,00 — produto por R$ 199,90</p>"
        # R$ 0,00 não é preço válido; o extrator segue para o próximo.
        self.assertEqual(mp.extrair_preco_html(html), Decimal("199.90"))

    def test_html_malformado_tolerado(self):
        html = "<div><p>Preço: R$ 349,90<span>sem fechar"
        self.assertEqual(mp.extrair_preco_html(html), Decimal("349.90"))

    def test_bytes_e_html_vazio(self):
        self.assertEqual(mp.extrair_preco_html(b"<p>R$ 10,00</p>"),
                         Decimal("10.00"))
        with self.assertRaises(mp.PrecoNaoEncontradoError):
            mp.extrair_preco_html("")


class _RespostaFalsa:
    headers = None

    def __init__(self, corpo: bytes):
        self._corpo = corpo

    def read(self, limite=-1):
        return self._corpo[:limite] if limite > 0 else self._corpo

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestBuscarHtml(unittest.TestCase):
    def test_busca_com_abridor_falso(self):
        chamadas = []

        def abrir(requisicao, timeout=None):
            chamadas.append(requisicao.full_url)
            return _RespostaFalsa(b"<p>R$ 10,00</p>")

        html = mp.buscar_html("https://example.com/p", abrir=abrir)
        self.assertIn("R$ 10,00", html)
        self.assertEqual(chamadas, ["https://example.com/p"])

    def test_url_invalida_nao_chama_rede(self):
        def abrir(requisicao, timeout=None):  # pragma: no cover
            raise AssertionError("não deveria buscar")

        with self.assertRaises(mp.URLInvalidaError):
            mp.buscar_html("nao-e-url", abrir=abrir)

    def test_http_403_vira_erro_claro(self):
        def abrir(requisicao, timeout=None):
            raise HTTPError(requisicao.full_url, 403, "Forbidden",
                            hdrs=None, fp=None)

        with self.assertRaises(mp.ErroBuscaError) as ctx:
            mp.buscar_html("https://example.com/p", abrir=abrir)
        self.assertIn("403", str(ctx.exception))


class TestBancoEAlertas(unittest.TestCase):
    def setUp(self):
        self.conexao = mp.conectar(":memory:")
        self.produto = mp.adicionar_produto(
            self.conexao, "Fone fictício", "https://example.com/fone",
            "1.350,00")

    def tearDown(self):
        self.conexao.close()

    def test_adicionar_e_listar(self):
        produtos = mp.listar_produtos(self.conexao)
        self.assertEqual(len(produtos), 1)
        self.assertEqual(produtos[0].preco_alvo, Decimal("1350.00"))

    def test_adicionar_invalido(self):
        with self.assertRaises(mp.URLInvalidaError):
            mp.adicionar_produto(self.conexao, "X", "sem-url", "10,00")
        with self.assertRaises(mp.PrecoInvalidoError):
            mp.adicionar_produto(self.conexao, "X",
                                 "https://example.com/x", "0,00")
        with self.assertRaises(mp.ErroMonitor):
            mp.adicionar_produto(self.conexao, "  ",
                                 "https://example.com/x", "10,00")

    def test_url_duplicada(self):
        with self.assertRaises(mp.ErroMonitor):
            mp.adicionar_produto(self.conexao, "Outro",
                                 "https://example.com/fone", "10,00")

    def test_historico_ordem_e_timestamp(self):
        mp.registrar_leitura(self.conexao, self.produto.id, "1.299,90",
                             coletado_em="2026-12-19T10:00:00+00:00")
        mp.registrar_leitura(self.conexao, self.produto.id, "1.149,90",
                             coletado_em="2026-12-20T10:00:00+00:00")
        leituras = mp.historico(self.conexao, self.produto.id)
        self.assertEqual([str(l.preco) for l in leituras],
                         ["1149.90", "1299.90"])
        self.assertEqual(leituras[0].coletado_em,
                         "2026-12-20T10:00:00+00:00")
        self.assertEqual(mp.ultima_leitura(self.conexao,
                                           self.produto.id).preco,
                         Decimal("1149.90"))

    def test_produto_inexistente(self):
        with self.assertRaises(mp.ProdutoNaoEncontradoError):
            mp.historico(self.conexao, 999)
        with self.assertRaises(mp.ProdutoNaoEncontradoError):
            mp.registrar_leitura(self.conexao, 999, "10,00")

    def test_alerta_alvo_atingido(self):
        alertas = mp.avaliar_alertas(Decimal("1350.00"),
                                     Decimal("1350.00"))
        self.assertEqual(len(alertas), 1)
        self.assertIn("atingiu o alvo", alertas[0])

    def test_alerta_queda_com_percentual(self):
        alertas = mp.avaliar_alertas(Decimal("900.00"),
                                     Decimal("500.00"),
                                     Decimal("1000.00"))
        self.assertEqual(len(alertas), 1)
        self.assertIn("caiu 10,0%", alertas[0])

    def test_sem_alerta(self):
        self.assertEqual(mp.avaliar_alertas(Decimal("1400.00"),
                                            Decimal("1350.00")), [])
        # Subiu em relação à anterior e segue acima do alvo.
        self.assertEqual(mp.avaliar_alertas(Decimal("1500.00"),
                                            Decimal("1350.00"),
                                            Decimal("1400.00")), [])
        # Mesmo preço de antes, acima do alvo: sem alerta.
        self.assertEqual(mp.avaliar_alertas(Decimal("1400.00"),
                                            Decimal("1350.00"),
                                            Decimal("1400.00")), [])

    def test_verificar_offline_registra_e_alerta(self):
        resultado = mp.verificar_produto(
            self.conexao, self.produto.id,
            html=ler_exemplo("produto.html"))
        self.assertEqual(resultado.preco_atual, Decimal("1299.90"))
        self.assertIsNone(resultado.preco_anterior)
        self.assertTrue(any("atingiu o alvo" in a
                            for a in resultado.alertas))

        resultado2 = mp.verificar_produto(
            self.conexao, self.produto.id,
            html=ler_exemplo("produto-promocao.html"))
        self.assertEqual(resultado2.preco_anterior, Decimal("1299.90"))
        self.assertTrue(any("caiu" in a for a in resultado2.alertas))
        self.assertEqual(len(mp.historico(self.conexao, self.produto.id)),
                         2)

    def test_verificar_sem_preco_nao_registra(self):
        with self.assertRaises(mp.PrecoNaoEncontradoError):
            mp.verificar_produto(
                self.conexao, self.produto.id,
                html=ler_exemplo("produto-sem-preco.html"))
        self.assertEqual(mp.historico(self.conexao, self.produto.id), [])


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "precos.db")

    def tearDown(self):
        self.tmp.cleanup()

    def rodar(self, *args):
        saida, erros = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(saida), \
                contextlib.redirect_stderr(erros):
            codigo = mp.main(list(args))
        return codigo, saida.getvalue(), erros.getvalue()

    def test_fluxo_completo_offline(self):
        codigo, saida, _ = self.rodar(
            "--db", self.db, "adicionar", "--nome", "Fone fictício",
            "--url", "https://example.com/fone",
            "--preco-alvo", "1.350,00")
        self.assertEqual(codigo, 0)
        self.assertIn("Produto #1 cadastrado", saida)

        codigo, saida, _ = self.rodar("listar", "--db", self.db)
        self.assertEqual(codigo, 0)
        self.assertIn("sem leituras", saida)

        codigo, saida, _ = self.rodar(
            "--db", self.db, "verificar", "1",
            "--html", str(EXEMPLOS / "produto.html"))
        self.assertEqual(codigo, 0)
        self.assertIn("Preço atual: R$ 1.299,90", saida)
        self.assertIn("ALERTA", saida)

        codigo, saida, _ = self.rodar(
            "--db", self.db, "verificar", "1",
            "--html", str(EXEMPLOS / "produto-promocao.html"))
        self.assertEqual(codigo, 0)
        self.assertIn("caiu", saida)

        codigo, saida, _ = self.rodar("--db", self.db, "historico", "1")
        self.assertEqual(codigo, 0)
        self.assertIn("R$ 1.149,90", saida)
        self.assertIn("R$ 1.299,90", saida)

    def test_erros_retornam_1(self):
        codigo, _, erros = self.rodar(
            "--db", self.db, "adicionar", "--nome", "X",
            "--url", "invalida", "--preco-alvo", "10,00")
        self.assertEqual(codigo, 1)
        self.assertIn("Erro:", erros)

        self.rodar("--db", self.db, "adicionar", "--nome", "Fone",
                   "--url", "https://example.com/fone",
                   "--preco-alvo", "1.350,00")

        codigo, _, erros = self.rodar(
            "--db", self.db, "verificar", "1",
            "--html", str(EXEMPLOS / "produto-sem-preco.html"))
        self.assertEqual(codigo, 1)
        self.assertIn("nenhum preço encontrado", erros)

        codigo, _, erros = self.rodar(
            "--db", self.db, "verificar", "1",
            "--html", str(EXEMPLOS / "nao-existe.html"))
        self.assertEqual(codigo, 1)
        self.assertIn("não encontrado", erros)

        codigo, _, _ = self.rodar("--db", self.db, "historico", "99")
        self.assertEqual(codigo, 1)

    def test_listar_vazio(self):
        codigo, saida, _ = self.rodar("--db", self.db, "listar")
        self.assertEqual(codigo, 0)
        self.assertIn("Nenhum produto cadastrado", saida)


if __name__ == "__main__":
    unittest.main()
