"""
Risco de colisao entre os objetos do mapa 2D.

Nao a colisao em si -- o RISCO dela: quem esta se aproximando de quem, com que
folga, e em quanto tempo encostaria se nada mudar. Vale para qualquer par de
objetos dentro da area.

A cada quadro:

  1. Objetos. Os fragmentos da deteccao a ate `raio_agrupar_cm` uns dos outros
     viram UM objeto. Medido numa cena real: um cabo de forca e uma pessoa
     saiam em pedacos colados, que se juntavam e separavam a cada quadro -- 28
     "objetos" em 6,6 s e alerta de CONTATO falso em 96% dos quadros. Juntar o
     que esta a menos de 2 x 1,5 cm e coerente com o proprio limiar de contato
     (3 cm): tao perto assim, ja contaria como encostado.
  2. Rastreamento. Cada objeto e associado ao do quadro anterior (identidade
     estavel: #3, #7...), o que permite medir velocidade.
  3. Velocidade. Regressao linear numa janela curta, das BORDAS do objeto que
     nao estao cortadas pela borda da area. Medido: um objeto entrando na area
     tem o centroide visivel andando a METADE da velocidade real, e o tempo ate o
     contato saia otimista justamente no caso mais comum (um veiculo entrando).
     Se a area do objeto muda de repente (dividiu ou juntou), o historico e
     zerado: senao o centroide salta e aparece velocidade fantasma (medido:
     217 cm/s num objeto quase parado).
  4. Risco por PAR de objetos, a partir de tres numeros:
       - folga: a menor distancia entre os CONTORNOS, nao entre os centros. A
         carga que passa das margens da empilhadeira e justamente o caso em que
         o centro mente: o veiculo esta a 1 m do obstaculo e a ponta da carga a
         10 cm (testado: erro de 0,03 s no tempo ate o contato, contra ~1 s se
         fosse pelo centro);
       - aproximacao: a velocidade relativa projetada na linha que liga os dois
         pontos mais proximos. Dois objetos andando lado a lado, juntos, tem
         aproximacao zero -- nao ha risco, por mais perto que estejam;
       - tempo ate o contato = folga / aproximacao.
  5. Contato. So como DESFECHO de uma aproximacao: o par ja estava em alerta, ou
     estava se aproximando quando as manchas se juntaram. Dois pedacos parados
     que se encostam nao sao colisao.

Niveis: CONTATO > ALTO > MEDIO. Um alerta sobe na hora e so desce depois de
`retencao_alerta_s`, para nao piscar quando a estimativa oscila em cima do limite.
"""

import itertools
import logging
from collections import deque
from dataclasses import dataclass, field

import cv2
import numpy as np

log = logging.getLogger(__name__)

PESO = {None: 0, "medio": 1, "alto": 2, "contato": 3}


@dataclass
class Rastro:
    """Um objeto acompanhado ao longo do tempo."""

    id: int
    mascara: np.ndarray                 # bool (h, w) do ultimo quadro em que foi visto
    contornos: list                     # poligonos em px da vista top-down
    caixa_px: tuple                     # (x0, y0, x1, y1) inclusive
    centro_m: np.ndarray                # (x, y) em metros
    area_m2: float
    criado_em: float
    visto_em: float
    historico: deque = field(default_factory=lambda: deque(maxlen=60))
    velocidade: np.ndarray = field(default_factory=lambda: np.zeros(2))  # m/s
    fundido_com: set = field(default_factory=set)   # ids com quem virou mancha unica

    @property
    def rapidez_cm_s(self):
        return float(np.hypot(*self.velocidade)) * 100.0


@dataclass
class Risco:
    """Risco de colisao entre dois rastros."""

    a: int
    b: int
    nivel: str                          # "medio" | "alto" | "contato"
    folga_cm: float
    aproximacao_cm_s: float             # > 0 = se aproximando
    tempo_s: float                      # ate o contato; inf se nao estao se aproximando
    ponto_a: tuple                      # px do ponto de A mais perto de B
    ponto_b: tuple                      # px do ponto de B mais perto de A
    motivo: str

    @property
    def par(self):
        return (min(self.a, self.b), max(self.a, self.b))

    def descrever(self):
        texto = (f"#{self.a} x #{self.b}: {self.nivel.upper()} | folga {self.folga_cm:.0f} cm"
                 f" | aproximando a {self.aproximacao_cm_s:.0f} cm/s")
        if np.isfinite(self.tempo_s) and self.nivel != "contato" and "contato em" not in self.motivo:
            texto += f" | contato em {self.tempo_s:.1f} s"
        return f"{texto} | {self.motivo}"


def _caixas_sobrepoem(a, b, folga=0):
    return not (a[2] + folga < b[0] or b[2] + folga < a[0] or a[3] + folga < b[1] or b[3] + folga < a[1])


class MonitorColisao:
    def __init__(
        self,
        px_por_metro,
        velocidade_minima_cm_s=5.0,
        janela_velocidade_s=0.4,
        portao_cm=25.0,
        perda_rastro_s=0.5,
        contato_cm=3.0,
        distancia_alta_cm=10.0,
        distancia_media_cm=25.0,
        tempo_alto_s=1.5,
        tempo_medio_s=3.0,
        retencao_alerta_s=0.5,
        area_minima_cm2=25.0,
        raio_agrupar_cm=1.5,
        variacao_area_max=0.35,
    ):
        self.px_por_metro = float(px_por_metro)
        self.px_por_cm = self.px_por_metro / 100.0
        self.v_min = float(velocidade_minima_cm_s) / 100.0     # m/s
        self.janela_s = float(janela_velocidade_s)
        self.portao_m = float(portao_cm) / 100.0
        self.perda_s = float(perda_rastro_s)
        self.contato_cm = float(contato_cm)
        self.dist_alta_cm = float(distancia_alta_cm)
        self.dist_media_cm = float(distancia_media_cm)
        self.tempo_alto_s = float(tempo_alto_s)
        self.tempo_medio_s = float(tempo_medio_s)
        self.retencao_s = float(retencao_alerta_s)
        self.area_minima_m2 = float(area_minima_cm2) / 1e4
        self.variacao_area_max = float(variacao_area_max)

        raio = max(1, int(round(float(raio_agrupar_cm) * self.px_por_cm)))
        self._k_agrupar = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * raio + 1,) * 2)
        self._raio_fusao = max(1, int(round(self.px_por_cm)))
        self._k_fusao = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * self._raio_fusao + 1,) * 2)

        self.rastros = {}           # id -> Rastro
        self._proximo_id = 1
        self._alertas = {}          # par -> (Risco, instante em que foi confirmado pela ultima vez)
        self._contatos = set()      # pares fundidos cujo contato foi validado

    # -- API ----------------------------------------------------------------

    def atualizar(self, resultado, t):
        """
        Recebe o ResultadoOcupacao do quadro e o instante (s) em que ele foi
        capturado. Devolve (rastros vistos agora, riscos), riscos do mais grave
        para o menos grave.
        """
        objetos = self._objetos(resultado)
        fusoes = self._associar(objetos, t)
        self._esquecer(t)
        vistos = [r for r in self.rastros.values() if r.visto_em == t]
        relevantes = [r for r in vistos if r.area_m2 >= self.area_minima_m2]
        brutos = self._avaliar_pares(relevantes, fusoes)
        riscos = self._reter(brutos, t)
        return vistos, riscos

    def limpar(self):
        """Esquece tudo (ex.: depois de trocar a base)."""
        self.rastros.clear()
        self._alertas.clear()
        self._contatos.clear()

    # -- objetos do quadro --------------------------------------------------

    def _objetos(self, resultado):
        """
        Mascara do detector -> objetos (dicts), com os fragmentos proximos
        agrupados num objeto so.
        """
        m = (resultado.mascara > 0).astype(np.uint8)
        if not m.any():
            return []
        h, w = m.shape
        grupos = cv2.dilate(m, self._k_agrupar)
        n, rot, stats, _ = cv2.connectedComponentsWithStats(grupos, connectivity=8)
        saida = []
        for i in range(1, n):
            x, y, bw, bh = (int(v) for v in stats[i, :4])
            sub = (rot[y:y + bh, x:x + bw] == i) & (m[y:y + bh, x:x + bw] > 0)
            ys, xs = np.nonzero(sub)
            if len(ys) == 0:
                continue
            mask = np.zeros((h, w), bool)
            mask[y:y + bh, x:x + bw] = sub
            conts, _ = cv2.findContours(sub.astype(np.uint8), cv2.RETR_EXTERNAL,
                                        cv2.CHAIN_APPROX_SIMPLE, offset=(x, y))
            cx, cy = xs.mean() + x, ys.mean() + y
            x0, x1, y0, y1 = xs.min() + x, xs.max() + x, ys.min() + y, ys.max() + y
            saida.append(dict(
                mascara=mask, contornos=list(conts),
                caixa=(int(x0), int(y0), int(x1), int(y1)),
                centro=np.array([cx, cy]) / self.px_por_metro,
                area=len(ys) / self.px_por_metro ** 2,
                bordas=np.array([x0, x1, y0, y1], dtype=float) / self.px_por_metro,
                cortado=(x0 <= 1, x1 >= w - 2, y0 <= 1, y1 >= h - 2)))
        return saida

    # -- rastreamento -------------------------------------------------------

    def _associar(self, objetos, t):
        """
        Liga cada objeto do quadro a um rastro. Devolve {par: aproximacao m/s}
        das FUSOES (dois ou mais rastros conhecidos dentro de uma mancha so),
        com a aproximacao medida ANTES da fusao -- depois, o centroide da mancha
        unida nao diz mais nada sobre como eles chegaram ali.
        """
        fusoes = {}
        usados_rastro, usados_obj = set(), set()
        vivos = list(self.rastros.values())
        dilatada = {}

        def ultima_dilatada(r):
            if r.id not in dilatada:
                dilatada[r.id] = cv2.dilate(r.mascara.astype(np.uint8), self._k_fusao) > 0
            return dilatada[r.id]

        # 1. fusao: um objeto cobrindo a ultima posicao de dois ou mais rastros
        for j, ob in enumerate(objetos):
            cobertos = []
            for r in vivos:
                if r.id in usados_rastro or not _caixas_sobrepoem(r.caixa_px, ob["caixa"], self._raio_fusao):
                    continue
                inter = int((ultima_dilatada(r) & ob["mascara"]).sum())
                if inter >= 0.2 * min(int(r.mascara.sum()), int(ob["mascara"].sum())):
                    cobertos.append(r)
            if len(cobertos) >= 2:
                cobertos.sort(key=lambda r: r.criado_em)
                ids = [r.id for r in cobertos]
                for ra, rb in itertools.combinations(cobertos, 2):
                    par = (min(ra.id, rb.id), max(ra.id, rb.id))
                    fusoes[par] = self._aproximacao(ra, rb, None)
                for r in cobertos:
                    r.fundido_com |= set(ids) - {r.id}
                    usados_rastro.add(r.id)
                self._atualizar_rastro(cobertos[0], ob, t)
                for r in cobertos[1:]:
                    r.visto_em = t          # continua presente, dentro da mancha
                    r.mascara, r.contornos, r.caixa_px = ob["mascara"], ob["contornos"], ob["caixa"]
                usados_obj.add(j)

        # 2. associacao gulosa pelo centro previsto (com pre-filtro pela caixa)
        pares = []
        for r in vivos:
            if r.id in usados_rastro:
                continue
            dt = max(0.0, t - r.visto_em)
            previsto = r.centro_m + r.velocidade * dt
            portao = self.portao_m + float(np.hypot(*r.velocidade)) * dt
            for j, ob in enumerate(objetos):
                if j in usados_obj:
                    continue
                d = float(np.hypot(*(ob["centro"] - previsto)))
                sobrepoe = (_caixas_sobrepoem(r.caixa_px, ob["caixa"])
                            and bool((r.mascara & ob["mascara"]).any()))
                if d <= portao or sobrepoe:
                    pares.append((0.0 if sobrepoe else d, d, r.id, j))
        pares.sort()
        for _, _, rid, j in pares:
            if rid in usados_rastro or j in usados_obj:
                continue
            usados_rastro.add(rid)
            usados_obj.add(j)
            r = self.rastros[rid]
            if r.fundido_com:               # separou: o contato acabou
                for outro in r.fundido_com:
                    self._contatos.discard((min(rid, outro), max(rid, outro)))
                r.fundido_com.clear()
            self._atualizar_rastro(r, objetos[j], t)

        # 3. o que sobrou vira objeto novo
        for j, ob in enumerate(objetos):
            if j in usados_obj:
                continue
            r = Rastro(id=self._proximo_id, mascara=ob["mascara"], contornos=ob["contornos"],
                       caixa_px=ob["caixa"], centro_m=ob["centro"], area_m2=ob["area"],
                       criado_em=t, visto_em=t)
            r.historico.append((t, ob["centro"], ob["bordas"], ob["cortado"]))
            self.rastros[r.id] = r
            self._proximo_id += 1

        return fusoes

    def _atualizar_rastro(self, r, ob, t):
        # Area mudou de repente (dividiu/juntou): o centroide salta, e a reta do
        # historico inventaria velocidade. Recomeca a medir do zero.
        if r.area_m2 > 0:
            k = ob["area"] / r.area_m2
            if not (1 - self.variacao_area_max) <= k <= 1 / (1 - self.variacao_area_max):
                r.historico.clear()
        r.mascara, r.contornos, r.caixa_px = ob["mascara"], ob["contornos"], ob["caixa"]
        r.centro_m, r.area_m2, r.visto_em = ob["centro"], ob["area"], t
        r.historico.append((t, ob["centro"], ob["bordas"], ob["cortado"]))
        r.velocidade = self._velocidade(r.historico, t)

    def _velocidade(self, historico, t):
        """
        Velocidade (m/s) nos ultimos `janela_velocidade_s`.

        Em cada eixo, inclinacao da reta posicao x tempo das bordas da caixa que
        NAO estavam cortadas pela borda da area (so os pontos em que cada uma
        estava livre); com as duas livres, a media delas. Se nenhuma borda do eixo
        tem historico livre suficiente, cai para o centroide.

        Com menos de 3 pontos ou menos de 0,15 s de historico devolve zero: um
        objeto recem-visto ainda nao tem velocidade confiavel, e zero e o lado
        conservador do tempo-ate-contato (vira 'nao esta se aproximando').
        """
        pts = [p for p in historico if t - p[0] <= self.janela_s]
        if len(pts) < 3 or pts[-1][0] - pts[0][0] < 0.15:
            return np.zeros(2)

        def inclinacao(tt, yy):
            if len(tt) < 3 or tt[-1] - tt[0] < 0.15:
                return None
            tt = np.asarray(tt) - np.mean(tt)
            den = float((tt ** 2).sum())
            return None if den <= 0 else float((tt * (np.asarray(yy) - np.mean(yy))).sum() / den)

        v = np.zeros(2)
        for eixo, (lado_a, lado_b) in enumerate(((0, 1), (2, 3))):
            inclinacoes = []
            for lado in (lado_a, lado_b):
                livres = [(p[0], p[2][lado]) for p in pts if not p[3][lado]]
                k = inclinacao([a for a, _ in livres], [b for _, b in livres])
                if k is not None:
                    inclinacoes.append(k)
            if inclinacoes:
                v[eixo] = float(np.mean(inclinacoes))
            else:
                k = inclinacao([p[0] for p in pts], [p[1][eixo] for p in pts])
                v[eixo] = 0.0 if k is None else k
        return v

    def _esquecer(self, t):
        for rid in [rid for rid, r in self.rastros.items() if t - r.visto_em > self.perda_s]:
            for outro in self.rastros[rid].fundido_com:
                self._contatos.discard((min(rid, outro), max(rid, outro)))
            del self.rastros[rid]

    # -- risco --------------------------------------------------------------

    def _avaliar_pares(self, ativos, fusoes):
        """
        Risco de cada par -- mas so dos pares que fisicamente PODEM dar alerta.

        A folga entre as caixas envolventes e um limite inferior da folga real, e a
        aproximacao nao passa da soma das rapidezes. Se nem com os dois vindo de
        frente um contra o outro eles se alcancam dentro de `tempo_medio_s`, e a
        caixa ja esta mais longe que `distancia_media_cm`, o par nao tem como dar
        alerta e e descartado sem conta nenhuma.
        """
        riscos = []
        if len(ativos) < 2:
            return riscos

        candidatos = []
        for ra, rb in itertools.combinations(ativos, 2):
            par = (min(ra.id, rb.id), max(ra.id, rb.id))
            if par in fusoes or rb.id in ra.fundido_com:
                candidatos.append((ra, rb, par))
                continue
            a, b = ra.caixa_px, rb.caixa_px
            gx = max(0, max(a[0], b[0]) - min(a[2], b[2]) - 1)
            gy = max(0, max(a[1], b[1]) - min(a[3], b[3]) - 1)
            folga_min_cm = float(np.hypot(gx, gy)) / self.px_por_cm
            alcance_cm = max(self.dist_media_cm,
                             (ra.rapidez_cm_s + rb.rapidez_cm_s) * self.tempo_medio_s,
                             self.contato_cm)
            if folga_min_cm <= alcance_cm:
                candidatos.append((ra, rb, None))

        dist, pixels = {}, {}

        def dist_de(r):
            if r.id not in dist:
                dist[r.id] = cv2.distanceTransform((~r.mascara).astype(np.uint8), cv2.DIST_L2, 3)
            return dist[r.id]

        def pixels_de(r):
            if r.id not in pixels:
                pixels[r.id] = np.nonzero(r.mascara)
            return pixels[r.id]

        for ra, rb, par_fundido in candidatos:
            if par_fundido is not None:
                r = self._contato_por_fusao(ra, rb, par_fundido, fusoes)
            else:
                r = self._risco_do_par(ra, rb, dist_de, pixels_de)
            if r is not None:
                riscos.append(r)
        return riscos

    def _contato_por_fusao(self, ra, rb, par, fusoes):
        """
        Duas manchas conhecidas viraram uma. So e CONTATO se for o desfecho de
        uma aproximacao: o par ja estava em alerta, ou se aproximava na hora da
        fusao. Depois de validado, continua contato ate eles se separarem.
        """
        if par not in self._contatos:
            aprox = fusoes.get(par, 0.0)
            if par in self._alertas or aprox >= self.v_min:
                self._contatos.add(par)
            else:
                return None
        c = (tuple(int(v) for v in np.round(ra.centro_m * self.px_por_metro)),
             tuple(int(v) for v in np.round(rb.centro_m * self.px_por_metro)))
        return Risco(ra.id, rb.id, "contato", 0.0, fusoes.get(par, 0.0) * 100.0, 0.0,
                     c[0], c[1], "encostaram: viraram uma mancha so")

    def _risco_do_par(self, ra, rb, dist_de, pixels_de):
        ya, xa = pixels_de(ra)
        yb, xb = pixels_de(rb)
        if len(ya) == 0 or len(yb) == 0:
            return None
        # ponto de B mais perto de A, e de A mais perto de B: so nos pixels de cada um
        vb = dist_de(ra)[yb, xb]
        kb = int(np.argmin(vb))
        va = dist_de(rb)[ya, xa]
        ka = int(np.argmin(va))
        folga_cm = float(vb[kb]) / self.px_por_cm
        pa, pb = (int(xa[ka]), int(ya[ka])), (int(xb[kb]), int(yb[kb]))

        normal = np.array([pb[0] - pa[0], pb[1] - pa[1]], dtype=float)
        aprox = self._aproximacao(ra, rb, normal)          # m/s, > 0 = se aproximando
        algum_movendo = max(ra.rapidez_cm_s, rb.rapidez_cm_s) / 100.0 >= self.v_min
        fechando = algum_movendo and aprox >= self.v_min
        tempo = (folga_cm / 100.0) / aprox if fechando else float("inf")
        par = (min(ra.id, rb.id), max(ra.id, rb.id))
        ja_em_alerta = par in self._alertas

        nivel, motivo = None, ""
        if folga_cm <= self.contato_cm and (fechando or ja_em_alerta):
            nivel, motivo = "contato", f"folga de {folga_cm:.0f} cm depois de se aproximar"
        elif fechando and (tempo <= self.tempo_alto_s or folga_cm <= self.dist_alta_cm):
            nivel = "alto"
            motivo = (f"contato em {tempo:.1f} s" if tempo <= self.tempo_alto_s
                      else f"a {folga_cm:.0f} cm e se aproximando")
        elif fechando and (tempo <= self.tempo_medio_s or folga_cm <= self.dist_media_cm):
            nivel = "medio"
            motivo = (f"contato em {tempo:.1f} s" if tempo <= self.tempo_medio_s
                      else f"a {folga_cm:.0f} cm e se aproximando")
        if nivel is None:
            return None
        return Risco(ra.id, rb.id, nivel, folga_cm, aprox * 100.0, tempo, pa, pb, motivo)

    @staticmethod
    def _aproximacao(ra, rb, normal):
        """
        Velocidade com que A e B se aproximam ao longo de `normal` (de A para B).
        Sem normal (objetos encostados), usa a linha entre os centros.
        """
        if normal is None or not np.any(normal):
            normal = rb.centro_m - ra.centro_m
        n = np.linalg.norm(normal)
        if n == 0:
            return 0.0
        normal = normal / n
        relativa = rb.velocidade - ra.velocidade
        return float(-np.dot(relativa, normal))

    def _reter(self, brutos, t):
        """
        Alerta sobe na hora e so desce depois de `retencao_alerta_s`. Sem isso o
        nivel piscaria entre MEDIO e ALTO toda vez que o tempo-ate-contato
        oscilasse em cima do limite.
        """
        atuais = {r.par: r for r in brutos}
        for par, risco in atuais.items():
            anterior = self._alertas.get(par)
            if anterior is None or PESO[risco.nivel] >= PESO[anterior[0].nivel]:
                if anterior is None or risco.nivel != anterior[0].nivel:
                    log.warning("RISCO %s", risco.descrever())
                self._alertas[par] = (risco, t)
            else:
                antigo, desde = anterior
                if t - desde > self.retencao_s:
                    log.info("risco diminuiu: %s", risco.descrever())
                    self._alertas[par] = (risco, t)
                else:
                    antigo.folga_cm, antigo.tempo_s = risco.folga_cm, risco.tempo_s
                    antigo.aproximacao_cm_s = risco.aproximacao_cm_s
                    antigo.ponto_a, antigo.ponto_b = risco.ponto_a, risco.ponto_b

        vistos = {r.id for r in self.rastros.values() if r.visto_em == t}
        for par in list(self._alertas):
            if par in atuais:
                continue
            risco, desde = self._alertas[par]
            if t - desde > self.retencao_s or not set(par) <= vistos:
                log.info("risco encerrado: #%d x #%d", *par)
                del self._alertas[par]

        saida = [r for r, _ in self._alertas.values()]
        saida.sort(key=lambda r: (-PESO[r.nivel], r.tempo_s, r.folga_cm))
        return saida


def celulas_em_risco(rastros, riscos, celula_px):
    """{(linha, coluna): nivel} das celulas do mapa ocupadas por objetos em risco."""
    pior = {}
    for k in riscos:
        for i in (k.a, k.b):
            if PESO[k.nivel] > PESO[pior.get(i)]:
                pior[i] = k.nivel
    saida = {}
    for r in rastros:
        nivel = pior.get(r.id)
        if not nivel:
            continue
        h, w = r.mascara.shape
        n_lin, n_col = h // celula_px, w // celula_px
        blocos = r.mascara[:n_lin * celula_px, :n_col * celula_px].reshape(
            n_lin, celula_px, n_col, celula_px).any(axis=(1, 3))
        for i, j in zip(*np.nonzero(blocos)):
            if PESO[nivel] > PESO[saida.get((int(i), int(j)))]:
                saida[(int(i), int(j))] = nivel
    return saida
