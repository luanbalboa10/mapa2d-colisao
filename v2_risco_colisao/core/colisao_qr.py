"""
Risco de colisao de UM objeto vigiado -- o que leva o QR code -- contra todas
as outras formas detectadas na area.

Por que um objeto marcado, e nao todos os pares (core/colisao.py):
  - identidade: o QR diz qual mancha e o veiculo. Nao ha como trocar de id
    quando duas manchas se juntam ou uma se parte;
  - velocidade: vem do CENTRO DO QR, um ponto impresso e rigido. Nao depende
    do contorno da mancha, que cresce quando encosta em algo, encolhe quando
    sai pela borda da area e treme com a sombra;
  - orientacao: os 4 cantos do QR dao o angulo do veiculo.

A cada quadro:

  1. Pose. Posicao e angulo do QR. Sem QR neste quadro (borrado em movimento),
     a pose e prevista pela velocidade e corrigida pelo centroide da mancha,
     se a mancha estiver "limpa" (ver 2). Sem QR por mais de `perda_rastro_s`,
     o objeto e dado como ausente e o alarme se cala.
  2. Molde. A forma do objeto e aprendida no referencial do QR enquanto a
     mancha que contem o QR tem a area esperada. Quando ele encosta em algo, as
     duas manchas viram uma (area maior que o molde): o molde, levado para a
     pose atual, diz o que e veiculo e o que e obstaculo. O molde e reaprendido
     sozinho se a area mudar de forma estavel sem que haja alerta (carga
     colocada/retirada, molde aprendido com algo encostado).
  3. Obstaculos: toda forma detectada que nao e o objeto vigiado. Cada um e
     rastreado entre quadros e tem velocidade propria (pelo centroide), e o
     risco usa a velocidade RELATIVA: uma caixa empurrada contra o objeto
     parado alerta do mesmo jeito que o objeto indo ate a caixa.
  4. Risco:
       - folga: a menor distancia entre o contorno do objeto e um obstaculo;
       - tempo ate o contato: o contorno e EMPURRADO ao longo da velocidade
         (sphere tracing sobre a transformada de distancia dos obstaculos) ate
         encostar em algo. Vale para qualquer formato: o obstaculo que esta na
         frente conta, o que esta do lado (andando paralelo) nao;
       - aproximacao: a velocidade projetada na linha dos pontos mais proximos.

Niveis (iguais ao modo antigo): CONTATO > ALTO > MEDIO. Sobe na hora, desce
depois de `retencao_alerta_s`.
"""

import logging
from collections import deque
from dataclasses import dataclass, field

import cv2
import numpy as np

from core.colisao import PESO, Risco

log = logging.getLogger(__name__)

ID_ALVO = 0


@dataclass
class Forma:
    """Objeto desenhavel (mesma interface que render/celulas_em_risco usam)."""

    id: int
    mascara: np.ndarray
    contornos: list
    centro_m: np.ndarray
    velocidade: np.ndarray = field(default_factory=lambda: np.zeros(2))
    rotulo: str = None

    @property
    def rapidez_cm_s(self):
        return float(np.hypot(*self.velocidade)) * 100.0


class RiscoQR(Risco):
    def descrever(self):
        texto = (f"QR x obstaculo: {self.nivel.upper()} | folga {self.folga_cm:.0f} cm"
                 f" | aproximando a {self.aproximacao_cm_s:.0f} cm/s")
        if np.isfinite(self.tempo_s) and self.nivel != "contato" and "contato em" not in self.motivo:
            texto += f" | contato em {self.tempo_s:.1f} s"
        return f"{texto} | {self.motivo}"


def _rot(angulo):
    c, s = np.cos(angulo), np.sin(angulo)
    return np.array([[c, -s], [s, c]])


class MonitorAlvoQR:
    def __init__(
        self,
        px_por_metro,
        velocidade_minima_cm_s=5.0,
        janela_velocidade_s=0.4,
        perda_rastro_s=0.5,
        contato_cm=3.0,
        distancia_alta_cm=10.0,
        distancia_media_cm=25.0,
        tempo_alto_s=1.5,
        tempo_medio_s=3.0,
        retencao_alerta_s=0.5,
        area_minima_cm2=25.0,
        raio_agrupar_cm=1.5,
        margem_molde_cm=1.5,
        tolerancia_molde=0.2,
        reaprender_s=1.5,
        portao_cm=25.0,
        variacao_area_max=0.35,
        velocidade_coleta_cm_s=10.0,
        janela_coleta_s=1.0,
        velocidade_carga_max_cm_s=25.0,
        lado_coleta="marcador",
        angulo_coleta_graus=60.0,
        deslocamento_carregar_cm=8.0,
        deslocamento_largar_cm=5.0,
    ):
        self.px_por_metro = float(px_por_metro)
        self.px_por_cm = self.px_por_metro / 100.0
        self.v_min = float(velocidade_minima_cm_s) / 100.0
        self.janela_s = float(janela_velocidade_s)
        self.perda_s = float(perda_rastro_s)
        self.contato_cm = float(contato_cm)
        self.dist_alta_cm = float(distancia_alta_cm)
        self.dist_media_cm = float(distancia_media_cm)
        self.tempo_alto_s = float(tempo_alto_s)
        self.tempo_medio_s = float(tempo_medio_s)
        self.retencao_s = float(retencao_alerta_s)
        self.area_minima_px = float(area_minima_cm2) * self.px_por_cm ** 2
        self.tol = float(tolerancia_molde)
        self.reaprender_s = float(reaprender_s)
        self.portao_obst_m = float(portao_cm) / 100.0
        self.variacao_area_max = float(variacao_area_max)
        self.v_coleta = float(velocidade_coleta_cm_s) / 100.0
        self.janela_coleta_s = float(janela_coleta_s)
        self.v_carga_max = float(velocidade_carga_max_cm_s) / 100.0
        self.lado_coleta = str(lado_coleta).lower()        # marcador | oposto | todos
        self.cos_coleta = float(np.cos(np.radians(angulo_coleta_graus)))
        self.desl_carregar_m = float(deslocamento_carregar_cm) / 100.0
        self.desl_largar_m = float(deslocamento_largar_cm) / 100.0

        raio = max(1, int(round(float(raio_agrupar_cm) * self.px_por_cm)))
        self._k_agrupar = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * raio + 1,) * 2)
        # A margem precisa ficar ABAIXO do contato: e a folga que sobra entre o
        # molde e o obstaculo quando os dois viraram uma mancha so.
        margem = min(float(margem_molde_cm), 0.8 * self.contato_cm)
        rm = max(1, int(round(margem * self.px_por_cm)))
        self._k_margem = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * rm + 1,) * 2)
        # Sobras do proprio veiculo em volta do molde (molde nao bate pixel a
        # pixel com a mancha): finas, sao removidas por uma abertura.
        ra = max(1, int(round(1.0 * self.px_por_cm)))
        self._k_sobra = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * ra + 1,) * 2)
        rp = max(1, int(round((margem + 1.5) * self.px_por_cm)))
        self._k_perto = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * rp + 1,) * 2)

        self.limpar()

    # -- API ----------------------------------------------------------------

    def limpar(self):
        """Esquece tudo, inclusive o molde (ex.: depois de trocar a base)."""
        self.molde = None             # contornos (lista de (N,2) em metros, referencial do QR)
        self.area_molde_px = 0.0
        self._offset_local = np.zeros(2)  # centroide do objeto no referencial do QR (m)
        self.reaprender()
        self.pose_m = None            # (centro_m, angulo)
        self.visto_em = -1e9
        self.velocidade = np.zeros(2)
        self.historico = deque(maxlen=90)
        self._alerta = None           # (RiscoQR, instante)
        self._obst = []               # obstaculos rastreados (para a velocidade deles)
        self.estado = "procurando QR"
        self.coletando = False        # encostado numa carga pelo lado de coleta, devagar
        self._coleta_ativa = False    # trava: coleta comecou e ainda estao encostados
        self._colisao_ativa = False   # trava: houve CONTATO e ainda estao encostados
        self._coleta_quadro = self._contato_quadro = False
        self.v_media = None           # m/s, deslocamento medio em janela_coleta_s

    def reaprender(self):
        """Joga o molde fora: a forma e aprendida de novo no proximo quadro limpo."""
        self.molde = None
        self.area_molde_px = 0.0
        self._candidato = None        # (area, desde) para reaprender sozinho
        self._reaprendendo = False
        self._acc = None              # media das manchas no referencial do QR (ver _aprender)
        self._n_acc = 0
        self._esquecer_carga("vazio")
        self._largou = False          # acabou de largar: a caixa ainda encostada nao e nova coleta

    def atualizar(self, resultado, pose, t):
        """
        `pose`: PoseQR deste quadro ou None. Devolve (formas, riscos) -- formas
        com o objeto vigiado (id 0) primeiro; riscos com no maximo um item.
        """
        m = (resultado.mascara > 0).astype(np.uint8)
        h, w = m.shape

        # 2a. grupos de pixels detectados (usados ja na conferencia da pose)
        n, rot = cv2.connectedComponents(cv2.dilate(m, self._k_agrupar), connectivity=8)
        rot = rot * m          # rotulo do grupo, so nos pixels detectados

        # 1. pose -----------------------------------------------------------
        if (pose is not None and not getattr(pose, "lido", True)
                and not self._rotulo_do_objeto(rot, pose, None, None, (h, w))):
            # Pose so rastreada (bits nao lidos) num lugar onde o detector nao ve
            # nada: o marcador preto sobre o piso SEMPRE aparece como objeto, entao
            # o rastreio pegou algo que esta na base (ralo, rejunte). Descarta.
            pose = None
        medido = pose is not None
        if medido:
            centro, angulo = np.asarray(pose.centro_m, float), float(pose.angulo)
        elif self.pose_m is not None and t - self.visto_em <= self.perda_s:
            # Extrapola no maximo _PREVISAO_MAX_S: o carrinho freia e vira rapido,
            # e meio segundo a 30 cm/s jogava o contorno 15 cm a frente -- em
            # cima do ralo, com um CONTATO falso.
            centro = self.pose_m[0] + self.velocidade * min(t - self.visto_em, self._PREVISAO_MAX_S)
            angulo = self.pose_m[1]
        else:
            if self.pose_m is not None:
                log.warning("objeto vigiado perdido: QR fora de vista ha mais de %.1f s", self.perda_s)
            self.pose_m, self._alerta = None, None
            self.velocidade = np.zeros(2)
            self.historico.clear()
            self.estado = "QR nao encontrado"
            self.coletando = False
            return [], []

        # 2. mancha do objeto -------------------------------------------------
        rotulo = self._rotulo_do_objeto(rot, pose, centro, angulo, (h, w))
        mancha = (rot == rotulo) if rotulo else np.zeros((h, w), bool)
        area = float(mancha.sum())
        cortada = False
        if area:
            ys, xs = np.nonzero(mancha)
            cortada = xs.min() <= 1 or ys.min() <= 1 or xs.max() >= w - 2 or ys.max() >= h - 2

        recem = self.molde is None
        if self.molde is None:
            razao = 1.0
            if area >= self.area_minima_px and not cortada and medido:
                self._aprender(mancha, centro, angulo, t)
                self.estado = "molde aprendido"
            else:
                self.estado = "aprendendo a forma"
        else:
            esperada = self.area_molde_px + (self.area_carga_px if self.carregado else 0.0)
            razao = area / esperada if esperada else 0.0
        limpa = bool(self.molde is not None and area and abs(razao - 1.0) <= self.tol)

        if limpa and not medido and self.carga == "vazio":
            # QR borrado, mas a mancha e so o objeto: o centroide dela corrige a previsao
            centro = (np.array(self._centroide(mancha)) / self.px_por_metro
                      - _rot(angulo) @ self._offset_local)
        if limpa:
            self._candidato = None
        if (medido and not cortada and area >= self.area_minima_px
                and not recem and self.molde is not None and 0.4 <= razao <= 1 + self.tol
                and self.carga == "vazio"):
            # Entra na media tambem a mancha MENOR que o molde: o que e do objeto
            # aparece na maioria dos quadros e fica; o que entrou no molde por
            # acaso (sombra/papel com o carrinho parado no inicio) some em ~20
            # quadros. Mancha MAIOR fica de fora: pode ser o obstaculo encostado;
            # um caco (< 40% do molde) tambem, para nao corroer o molde.
            self._aprender(mancha, centro, angulo, t)
        if self.molde is not None and not limpa and self.carga == "vazio":
            self._talvez_reaprender(mancha, area, razao, cortada, medido, centro, angulo, t)

        if self.molde is None:
            pegada = mancha
            self.estado = "aprendendo a forma"
        elif limpa:
            # o molde (media) na pose do QR: contorno estavel, que anda rigido
            # com o objeto, em vez da mancha crua deste quadro
            pegada = self._pegada(centro, angulo, (h, w))
            self.estado = "livre"
        else:
            pegada = self._pegada(centro, angulo, (h, w))
            self.estado = "encostado/fundido" if razao > 1 + self.tol else (
                "parcial (borda ou QR perdido)" if area else "so o QR")

        # 3. velocidade ------------------------------------------------------
        self.pose_m = (centro, angulo)
        if medido or limpa:
            self.visto_em = t
            self.historico.append((t, centro.copy()))
            self.velocidade = self._velocidade(t)
        self.v_media = self._velocidade_media(t)

        # 3b. carga transportada ---------------------------------------------
        if medido and self.molde is not None:
            self._atualizar_carga(m, centro, angulo, t)
            if self.carregado:
                pegada = self._pegada(centro, angulo, (h, w))

        # 4. obstaculos ------------------------------------------------------
        if limpa or self.molde is None:
            obst = m.astype(bool) & ~(rot == rotulo) if rotulo else m.astype(bool)
            obst = self._sem_pequenos(obst.astype(np.uint8))
        else:
            tirar = cv2.dilate(pegada.astype(np.uint8), self._k_margem) > 0
            obst = (m > 0) & ~tirar
            obst = cv2.morphologyEx(obst.astype(np.uint8), cv2.MORPH_OPEN, self._k_sobra)
            obst = self._sem_pequenos(obst)
        obst = self._sem_sombra_propria(obst, pegada, getattr(resultado, "sombra", None))

        alvo = Forma(ID_ALVO, pegada.astype(bool), self._contornos(pegada), centro.copy(),
                     self.velocidade.copy(), rotulo="QR")
        bruto, obstaculo = self._risco(alvo, obst, t)
        if not medido and not area:
            # So previsao, sem nada detectado embaixo: nao da para afirmar risco
            # novo (o alerta que ja existia continua pela retencao).
            bruto, obstaculo = None, None
        if not medido and self._coleta_ativa:
            # Marcador sumiu no meio da coleta: a pose e so previsao, e 1 cm de
            # erro ja faz o proprio veiculo parecer um obstaculo encostado do outro
            # lado (CONTATO falso, medido na simulacao). Segura a coleta ate ele voltar.
            bruto, obstaculo = None, None
            self._coleta_quadro = self._contato_quadro = True
        # travas: batida segue colisao, coleta segue coleta, ate desencostarem
        if bruto is not None and bruto.nivel == "contato":
            self._colisao_ativa = True
        if not self._contato_quadro:
            self._colisao_ativa = False
        if not self._contato_quadro:
            self._largou = False
        if not self._coleta_quadro:
            self._coleta_ativa = False
        elif not self._coleta_ativa and not self._largou:
            self._coleta_ativa = True
            if bruto is None:
                self._alerta = None   # coleta reconhecida: o alarme retido cala na hora
            log.info("COLETA DE CARGA: encostou devagar (%.0f cm/s em %.1f s) pelo lado de coleta",
                     (self.v_media or 0.0) * 100, self.janela_coleta_s)
        riscos = self._reter(bruto, t)
        self.coletando = self._coleta_ativa and not riscos
        if self.coletando:
            self.estado = "COLETA DE CARGA"
        alvo.rotulo = {"carregado": "QR+carga", "descarregando": "QR+carga"}.get(self.carga, "QR")
        formas = [alvo]
        if riscos and obstaculo is not None:
            formas.append(obstaculo)
        return formas, riscos

    # -- molde --------------------------------------------------------------

    def _rotulo_do_objeto(self, rot, pose, centro, angulo, forma):
        h, w = forma
        if pose is not None:
            x, y = (int(round(v)) for v in pose.cantos_px.mean(axis=0))
            if 0 <= x < w and 0 <= y < h and rot[y, x]:
                return int(rot[y, x])
            poli = np.zeros((h, w), np.uint8)
            cv2.fillConvexPoly(poli, np.round(pose.cantos_px).astype(np.int32), 1)
            regiao = rot[poli > 0]
        elif self.molde is not None:
            regiao = rot[self._molde_na_pose(centro, angulo, forma)]
        else:
            return 0
        regiao = regiao[regiao > 0]
        if regiao.size == 0:
            return 0
        return int(np.bincount(regiao).argmax())

    # O molde e uma MEDIA das manchas no referencial do QR, nao a mancha do
    # ultimo quadro. Antes, cada quadro limpo substituia o molde pela mancha crua
    # daquele quadro, e o contorno do objeto "respirava" com o ruido: medido no
    # carrinho de controle remoto, 160 a 330 cm2 de um quadro para outro (sombra
    # do marcador, papel claro na borda do limiar, rodas). O objeto e rigido: no
    # referencial do QR a forma dele e fixa, e o que nao e dele (sombra, que gira
    # em relacao ao carrinho quando ele vira; ruido) some na media.
    _MEIO_ACC_CM = 60.0               # o referencial cobre +-60 cm em volta do QR
    _ALFA_MIN = 0.05                  # memoria de ~20 quadros depois de aquecido
    _ALFA_REAPRENDER = 0.1            # forma mudou de verdade: converge em ~10 quadros

    def _para_local(self, centro, angulo):
        """Matriz afim: pixel da vista top-down -> pixel do referencial do QR."""
        meio = self._MEIO_ACC_CM * self.px_por_cm
        r_inv = _rot(-angulo)
        c_px = np.asarray(centro) * self.px_por_metro
        return np.hstack([r_inv, (meio - r_inv @ c_px)[:, None]]).astype(np.float32)

    def _aprender(self, mancha, centro, angulo, t, do_zero=False, alfa=None):
        lado = int(round(2 * self._MEIO_ACC_CM * self.px_por_cm))
        local = cv2.warpAffine(mancha.astype(np.float32), self._para_local(centro, angulo),
                               (lado, lado), flags=cv2.INTER_LINEAR)
        primeira = self.molde is None
        if do_zero or self._acc is None:
            self._acc, self._n_acc = local, 1
        else:
            self._n_acc += 1
            alfa = max(1.0 / self._n_acc, self._ALFA_MIN if alfa is None else alfa)
            self._acc = (1 - alfa) * self._acc + alfa * local
        forma = (self._acc >= 0.5).astype(np.uint8)
        conts, _ = cv2.findContours(forma, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not conts:
            return
        meio = self._MEIO_ACC_CM * self.px_por_cm
        self.molde = [(c.reshape(-1, 2).astype(float) - meio) / self.px_por_metro for c in conts]
        self.area_molde_px = float(forma.sum())
        ys, xs = np.nonzero(forma)
        self._offset_local = (np.array([xs.mean(), ys.mean()]) - meio) / self.px_por_metro
        if primeira:
            log.info("forma do objeto vigiado aprendida: %.0f cm2", self.area_molde_px / self.px_por_cm ** 2)

    def _talvez_reaprender(self, mancha, area, razao, cortada, medido, centro, angulo, t):
        """
        Area diferente do molde de forma ESTAVEL por `reaprender_s`:
          - menor, sem estar cortada pela borda: o molde foi aprendido com algo
            encostado, ou a carga saiu;
          - maior, com o objeto andando e sem nenhum alerta: o que esta colado
            nele anda junto, entao e parte dele (carga colocada). Com alerta, e
            o obstaculo em que ele bateu -- nao vira molde.
        """
        if not medido or cortada or area < self.area_minima_px:
            self._candidato, self._reaprendendo = None, False
            return
        menor = razao < 1 - self.tol
        # "maior" nao vira mais molde do veiculo: carga transportada tem molde
        # proprio (ver _atualizar_carga) e o molde vazio fica congelado
        maior = False
        if not (menor or maior):
            self._candidato, self._reaprendendo = None, False
            return
        if self._candidato is None or abs(area / self._candidato[0] - 1) > 0.15:
            self._candidato, self._reaprendendo = (area, t), False
            return
        if t - self._candidato[1] >= self.reaprender_s:
            # Nao zera o molde: puxa a media para a forma nova (~10 quadros).
            # Zerar fazia o contorno saltar entre dois tamanhos (com e sem a
            # sombra do marcador) a cada vez que a mancha crua oscilava.
            if not self._reaprendendo:
                log.info("forma do objeto vigiado mudando (%.0f -> %.0f cm2): ajustando o molde",
                         self.area_molde_px / self.px_por_cm ** 2, area / self.px_por_cm ** 2)
            self._reaprendendo = True
            self._aprender(mancha, centro, angulo, t, alfa=self._ALFA_REAPRENDER)

    # -- carga transportada -------------------------------------------------
    # Dois moldes no referencial do marcador: o do VEICULO VAZIO (self.molde),
    # congelado enquanto ha carga, e o da CARGA (self.molde_carga). A pegada usada
    # no risco e vazio + carga quando carregado, so vazio quando nao.
    #
    #   vazio --coleta (encostou devagar no lado de coleta)--> coletando
    #   coletando --o que encostou anda JUNTO por deslocamento_carregar_cm--> carregado
    #   coletando --o que encostou ficou no chao / sumiu--> vazio (so encostou)
    #   carregado --a carga deixa de estar onde o molde dela diz--> descarregando
    #   descarregando --veiculo se afastou deslocamento_largar_cm--> vazio
    #   descarregando --a carga voltou ao lugar--> carregado
    #
    # "Anda junto": o excesso (o que e detectado alem do veiculo vazio, encostado
    # nele pelo lado de coleta), levado ao referencial do marcador, fica no mesmo
    # lugar quadro a quadro (IoU com a media). Um obstaculo parado no chao, visto
    # do marcador, se move -- e assim que "carregar" se separa de "raspar em algo".
    _IOU_RIGIDA = 0.5
    _ALFA_CARGA = 0.05
    _PRESENCA_OK = 0.6
    _PRESENCA_SAIU = 0.4

    @property
    def carregado(self):
        return self.carga in ("carregado", "descarregando") and bool(self.molde_carga)

    def _esquecer_carga(self, estado):
        self.carga = estado           # vazio | coletando | carregado | descarregando
        self.molde_carga = None
        self.area_carga_px = 0.0
        self._acc_carga, self._n_carga = None, 0
        self._ref_carga = None        # posicao do veiculo quando a fase comecou (m)
        self._falta_carga = 0

    def texto_carga(self):
        if self.carga == "vazio" or self.molde is None:
            return "VAZIO"
        if self.carga == "coletando":
            return "COLETANDO (confirmando se a carga anda junto)"
        txt = f"CARREGADO: carga de {self.area_carga_px / self.px_por_cm ** 2:.0f} cm2"
        return txt + (" -- LARGANDO" if self.carga == "descarregando" else "")

    def _excesso_local(self, m, centro, angulo):
        """O que esta alem do veiculo vazio, encostado nele pelo lado de coleta, no
        referencial do marcador (float 0/1, grade de _para_local)."""
        h, w = m.shape
        vazio = self._molde_na_pose(centro, angulo, (h, w)).astype(np.uint8)
        ex = (m > 0) & ~(cv2.dilate(vazio, self._k_margem) > 0)
        ex = cv2.morphologyEx(ex.astype(np.uint8), cv2.MORPH_OPEN, self._k_sobra)
        perto = cv2.dilate(vazio, self._k_perto) > 0
        n, rot, st, cents = cv2.connectedComponentsWithStats(ex, connectivity=8)
        sel = np.zeros(n, bool)
        for k in range(1, n):
            if (st[k, cv2.CC_STAT_AREA] >= self.area_minima_px and (perto & (rot == k)).any()
                    and self._no_lado_de_coleta(cents[k])):
                sel[k] = True
        lado = int(round(2 * self._MEIO_ACC_CM * self.px_por_cm))
        return cv2.warpAffine(sel[rot].astype(np.float32), self._para_local(centro, angulo),
                              (lado, lado), flags=cv2.INTER_LINEAR)

    def _atualizar_carga(self, m, centro, angulo, t):
        if self.carga == "vazio":
            if self._coleta_ativa and not self._largou:
                self._esquecer_carga("coletando")
                self._ref_carga = centro.copy()
                log.info("carga: COLETANDO -- confirmando se o que encostou anda junto")
            return
        desl = float(np.hypot(*(centro - self._ref_carga))) if self._ref_carga is not None else 0.0

        if self.carga == "coletando":
            local = self._excesso_local(m, centro, angulo)
            if local.sum() < self.area_minima_px:
                self._falta_carga += 1
                if self._falta_carga > 15:          # ~0,5 s sem nada encostado
                    log.info("carga: nada encostado -- continua VAZIO")
                    self._esquecer_carga("vazio")
                return
            self._falta_carga = 0
            if self._acc_carga is not None and desl >= 0.03:
                iou = self._iou(local >= 0.5, self._acc_carga >= 0.5)
                if iou < self._IOU_RIGIDA:
                    log.info("carga: o que encostou nao anda junto (IoU %.2f) -- continua VAZIO", iou)
                    self._esquecer_carga("vazio")
                    return
            self._acumular_carga(local, alfa=None)
            if desl >= self.desl_carregar_m and self._n_carga >= 10:
                self.carga, self._ref_carga = "carregado", None
                log.info("carga: CARREGADO -- carga de %.0f cm2 anda junto com o veiculo (%.0f cm)",
                         self.area_carga_px / self.px_por_cm ** 2, desl * 100)
            return

        # carregado / descarregando: a carga ainda esta onde o molde dela diz?
        h, w = m.shape
        no_lugar = self._poligonos_na_pose(self.molde_carga, centro, angulo, (h, w))
        presenca = float((no_lugar & (m > 0)).sum()) / max(float(no_lugar.sum()), 1.0)
        if presenca >= self._PRESENCA_OK:
            if self.carga == "descarregando":
                log.info("carga: voltou ao lugar -- CARREGADO")
            self.carga, self._ref_carga = "carregado", None
            local = self._excesso_local(m, centro, angulo)
            if self._iou(local >= 0.5, self._acc_carga >= 0.5) >= self._IOU_RIGIDA:
                self._acumular_carga(local, alfa=self._ALFA_CARGA)   # refina devagar
            return
        if self.carga == "carregado":
            self.carga, self._ref_carga = "descarregando", centro.copy()
            return
        if presenca < self._PRESENCA_SAIU and desl >= self.desl_largar_m:
            log.info("carga: LARGADA (o veiculo se afastou %.0f cm dela) -- VAZIO", desl * 100)
            self._esquecer_carga("vazio")
            self._largou = True

    def _acumular_carga(self, local, alfa):
        if self._acc_carga is None:
            self._acc_carga, self._n_carga = local, 1
        else:
            self._n_carga += 1
            a = max(1.0 / self._n_carga, self._ALFA_MIN if alfa is None else alfa)
            self._acc_carga = (1 - a) * self._acc_carga + a * local
        forma = (self._acc_carga >= 0.5).astype(np.uint8)
        conts, _ = cv2.findContours(forma, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        meio = self._MEIO_ACC_CM * self.px_por_cm
        self.molde_carga = [(c.reshape(-1, 2).astype(float) - meio) / self.px_por_metro for c in conts]
        self.area_carga_px = float(forma.sum())

    @staticmethod
    def _iou(a, b):
        uniao = float((a | b).sum())
        return float((a & b).sum()) / uniao if uniao else 0.0

    def _pegada(self, centro, angulo, forma):
        p = self._molde_na_pose(centro, angulo, forma)
        if self.carregado:
            p |= self._poligonos_na_pose(self.molde_carga, centro, angulo, forma)
        return p

    def _poligonos_na_pose(self, polis_m, centro, angulo, forma):
        img = np.zeros(forma, np.uint8)
        if polis_m:
            r = _rot(angulo)
            cv2.fillPoly(img, [np.round((p @ r.T + centro) * self.px_por_metro).astype(np.int32)
                               for p in polis_m], 1)
        return img > 0

    def _molde_na_pose(self, centro, angulo, forma):
        img = np.zeros(forma, np.uint8)
        if self.molde:
            r = _rot(angulo)
            polis = [np.round((p @ r.T + centro) * self.px_por_metro).astype(np.int32) for p in self.molde]
            cv2.fillPoly(img, polis, 1)
        return img > 0

    # -- auxiliares ---------------------------------------------------------

    @staticmethod
    def _centroide(mancha):
        ys, xs = np.nonzero(mancha)
        return float(xs.mean()), float(ys.mean())

    @staticmethod
    def _contornos(mascara):
        conts, _ = cv2.findContours(mascara.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        return list(conts)

    # Sombra lancada pelo proprio objeto (o cartao do marcador fica acima do
    # carrinho): encosta nele com aresta nitida, o detector a devolve como
    # objeto, e ela virava um "obstaculo" a 2 cm -- CONTATO falso com o carrinho
    # parado no meio da area. Medido no carrinho de controle remoto: razao de
    # luminosidade 0,84 e cor igual ao piso (da 1, db 5). Pedaco de obstaculo
    # que ENCOSTA no objeto e e na maior parte essa assinatura sai. Obstaculo
    # claro (caixa branca), de outra cor ou bem escuro nao tem a assinatura; e
    # um cinza da cor do piso so seria descartado enquanto encostado -- antes
    # disso ja esta separado e o risco de aproximacao foi dado.
    _FRACAO_SOMBRA = 0.5
    _PREVISAO_MAX_S = 0.15

    def _sem_sombra_propria(self, obst, pegada, sombra):
        if sombra is None or not obst.any() or not pegada.any():
            return obst
        perto = cv2.dilate(pegada.astype(np.uint8), self._k_perto) > 0
        n, rot = cv2.connectedComponents(obst.astype(np.uint8), connectivity=8)
        if n <= 1:
            return obst
        total = np.bincount(rot.ravel(), minlength=n)
        sombreado = np.bincount(rot[sombra], minlength=n)
        encosta = np.bincount(rot[perto], minlength=n) > 0
        tirar = encosta & (sombreado >= self._FRACAO_SOMBRA * np.maximum(total, 1))
        tirar[0] = False
        return obst & ~tirar[rot]

    def _sem_pequenos(self, m):
        n, rot, stats, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
        manter = np.zeros(n, bool)
        manter[1:] = stats[1:, cv2.CC_STAT_AREA] >= self.area_minima_px
        return manter[rot]

    def _velocidade(self, t):
        """Reta posicao x tempo do centro do QR na janela; zero sem historico suficiente."""
        return self._regressao(self.historico, t)

    def _regressao(self, historico, t):
        pts = [p for p in historico if t - p[0] <= self.janela_s]
        if len(pts) < 3 or pts[-1][0] - pts[0][0] < 0.15:
            return np.zeros(2)
        tt = np.array([p[0] for p in pts])
        xy = np.array([p[1] for p in pts])
        tt = tt - tt.mean()
        den = float((tt ** 2).sum())
        if den <= 0:
            return np.zeros(2)
        return (tt[:, None] * (xy - xy.mean(axis=0))).sum(axis=0) / den

    # -- risco --------------------------------------------------------------

    def _rastrear_obstaculos(self, n, stats, cents, t):
        """
        Liga cada obstaculo ao do quadro anterior (centro mais proximo, area
        parecida) e mede a velocidade dele. Sem isso, empurrar uma caixa contra
        o objeto do QR PARADO nao dava alerta nenhum: so ele tinha velocidade.
        Devolve {rotulo: velocidade m/s}.
        """
        atuais = {}
        for lab in range(1, n):
            atuais[lab] = (cents[lab] / self.px_por_metro, float(stats[lab, cv2.CC_STAT_AREA]))
        pares = []
        for i, r in enumerate(self._obst):
            dt = max(0.0, t - r["t"])
            previsto = r["centro"] + r["vel"] * dt
            portao = self.portao_obst_m + float(np.hypot(*r["vel"])) * dt
            for lab, (c, a) in atuais.items():
                d = float(np.hypot(*(c - previsto)))
                if d <= portao and 0.5 <= a / max(r["area"], 1.0) <= 2.0:
                    pares.append((d, i, lab))
        pares.sort()
        usados_r, usados_l, novos, vel = set(), set(), [], {}
        for _, i, lab in pares:
            if i in usados_r or lab in usados_l:
                continue
            usados_r.add(i)
            usados_l.add(lab)
            r = self._obst[i]
            c, a = atuais[lab]
            if not (1 - self.variacao_area_max) <= a / max(r["area"], 1.0) <= 1 / (1 - self.variacao_area_max):
                r["hist"].clear()        # juntou/partiu: o centroide salta, nao e movimento
            r["hist"].append((t, c))
            r.update(centro=c, area=a, t=t, vel=self._vel_obstaculo(r["hist"], t))
            novos.append(r)
            vel[lab] = r["vel"]
        for lab, (c, a) in atuais.items():
            if lab not in usados_l:
                h = deque(maxlen=90)
                h.append((t, c))
                novos.append(dict(centro=c, area=a, t=t, vel=np.zeros(2), hist=h))
                vel[lab] = np.zeros(2)
        self._obst = novos
        return vel

    _DESLOC_OBST_MIN_M = 0.015

    def _vel_obstaculo(self, hist, t):
        """
        Velocidade do obstaculo pelo centroide, mas so se ele ANDOU de verdade
        (>= 1,5 cm na janela). Medido com o carrinho parado ao lado de um anel de
        fita: a borda da mancha do anel treme, o centroide salta milimetros e a
        regressao dava 5 a 40 cm/s de "aproximacao" -- ALTO falso com tudo parado.
        Uma caixa empurrada de verdade a 5 cm/s anda 2 cm em 0,4 s.
        """
        pts = [p for p in hist if t - p[0] <= self.janela_s]
        if len(pts) < 3 or float(np.hypot(*(pts[-1][1] - pts[0][1]))) < self._DESLOC_OBST_MIN_M:
            return np.zeros(2)
        return self._regressao(hist, t)

    def _risco(self, alvo, obst, t):
        """
        Para cada obstaculo ao alcance, com a velocidade RELATIVA (objeto do QR
        menos obstaculo) -- vale tanto para o objeto indo ate a caixa quanto para
        a caixa vindo ate o objeto parado:
          - folga: menor distancia entre os contornos;
          - tempo ate o contato: o contorno do objeto e empurrado ao longo da
            velocidade relativa (sphere tracing sobre a transformada de distancia
            daquele obstaculo) ate encostar;
          - aproximacao: velocidade relativa na linha dos pontos mais proximos.
        Fica o pior obstaculo.
        """
        self._coleta_quadro = self._contato_quadro = False
        n, rot, stats, cents = cv2.connectedComponentsWithStats(obst.astype(np.uint8), connectivity=8)
        vel_obst = self._rastrear_obstaculos(n, stats, cents, t)
        if n <= 1 or not alvo.mascara.any():
            return None, None
        h, w = obst.shape

        pts = np.vstack([c.reshape(-1, 2) for c in
                         cv2.findContours(alvo.mascara.astype(np.uint8), cv2.RETR_EXTERNAL,
                                          cv2.CHAIN_APPROX_NONE)[0]]).astype(float)
        if len(pts) > 400:
            pts = pts[np.linspace(0, len(pts) - 1, 400).astype(int)]
        ax0, ay0 = pts.min(axis=0)
        ax1, ay1 = pts.max(axis=0)

        def amostrar(campo, p):
            xi, yi = np.round(p[:, 0]).astype(int), np.round(p[:, 1]).astype(int)
            dentro = (xi >= 0) & (xi < w) & (yi >= 0) & (yi < h)
            d = np.full(len(p), np.inf)
            d[dentro] = campo[yi[dentro], xi[dentro]]   # fora da area: nada conhecido
            return d

        ja_em_alerta = self._alerta is not None
        v_alvo = alvo.velocidade
        pior = None
        for lab in range(1, n):
            v_obst = vel_obst.get(lab, np.zeros(2))
            v = v_alvo - v_obst                          # objeto do QR visto pelo obstaculo
            rapidez = float(np.hypot(*v))

            # descarte barato: nem vindo de frente alcanca dentro do horizonte
            x, y, bw, bh = (int(q) for q in stats[lab, :4])
            gx = max(0.0, max(ax0, x) - min(ax1, x + bw - 1) - 1)
            gy = max(0.0, max(ay0, y) - min(ay1, y + bh - 1) - 1)
            alcance_cm = max(self.dist_media_cm, rapidez * 100 * self.tempo_medio_s, self.contato_cm)
            if float(np.hypot(gx, gy)) / self.px_por_cm > alcance_cm:
                continue

            so_ele = rot == lab
            dist = cv2.distanceTransform((~so_ele).astype(np.uint8), cv2.DIST_L2, 5)
            d0 = amostrar(dist, pts)
            k = int(np.argmin(d0))
            if not np.isfinite(d0[k]):
                continue
            folga_cm = float(d0[k]) / self.px_por_cm
            pa = pts[k]
            pb = self._mais_proximo(so_ele, pa, d0[k])

            tempo = float("inf")
            if rapidez >= self.v_min and d0[k] > 0:
                direcao = v / rapidez
                # Ja mais perto que o contato (passando rente, ou encostado e saindo):
                # so conta se chegar MAIS perto do que ja esta. Sem isso, andar
                # paralelo a 2 cm de uma parede dava "contato em 0 s".
                contato_px = min(self.contato_cm * self.px_por_cm, 0.5 * float(d0[k]))
                alcance_px = rapidez * self.tempo_medio_s * self.px_por_metro + contato_px
                s = 0.0
                for _ in range(80):
                    d = amostrar(dist, pts + direcao * s)
                    j = int(np.argmin(d))
                    if not np.isfinite(d[j]) or s > alcance_px:
                        break
                    if d[j] <= contato_px:
                        tempo = (s / self.px_por_metro) / rapidez
                        break
                    s += max(float(d[j]) - contato_px, 0.5)

            encostado = folga_cm <= self.contato_cm
            self._contato_quadro |= encostado
            if self._e_coleta(pa, v_obst, folga_cm):
                if encostado:
                    self._coleta_quadro = True
                continue

            normal = pb - pa
            if not np.any(normal):
                normal = v if rapidez > 0 else np.array([1.0, 0.0])
            aprox = float(np.dot(v, normal / np.linalg.norm(normal)))    # m/s, > 0 = se aproximando

            nivel, motivo = self._nivel(folga_cm, aprox, tempo, rapidez, ja_em_alerta)
            if not nivel:
                continue
            chave = (PESO[nivel], -tempo, -folga_cm)
            if pior is None or chave > pior[0]:
                pior = (chave, nivel, motivo, folga_cm, aprox, tempo, pa, pb, lab, v_obst)
        if pior is None:
            return None, None

        _, nivel, motivo, folga_cm, aprox, tempo, pa, pb, lab, v_obst = pior
        mo = rot == lab
        obstaculo = Forma(lab, mo, self._contornos(mo), cents[lab] / self.px_por_metro, v_obst.copy())
        risco = RiscoQR(ID_ALVO, lab, nivel, folga_cm, aprox * 100.0, tempo,
                        tuple(int(round(c)) for c in pa), tuple(int(round(c)) for c in pb), motivo)
        return risco, obstaculo

    # -- coleta de carga ----------------------------------------------------
    # O veiculo encosta DEVAGAR numa carga para coleta-la: isso nao e colisao.
    # Primeira versao (rejeitada no teste com o carrinho): usava a velocidade
    # instantanea do veiculo E a relativa ao obstaculo. O carrinho de controle
    # remoto anda aos trancos (6 -> 18 cm/s em poucos quadros) e a velocidade do
    # obstaculo vem do centroide da mancha, que salta quando ela encosta -- a
    # coleta virava CONTATO 0,1 s depois em 2/3 das vezes. Agora:
    #   - velocidade do veiculo = DESLOCAMENTO MEDIO em janela_coleta_s (os
    #     trancos se cancelam); a do obstaculo so precisa ficar abaixo de um
    #     limite folgado (pega a caixa atirada contra o veiculo parado);
    #   - so vale no LADO DE COLETA (por padrao o lado do marcador);
    #   - trava: comecou a coleta, segue coleta enquanto estiverem encostados
    #     (inclusive saindo com a carga); bateu rapido, segue colisao.
    def _e_coleta(self, ponto_px, v_obst, folga_cm):
        if self._colisao_ativa or not self._no_lado_de_coleta(ponto_px):
            return False
        if self._coleta_ativa and folga_cm <= self.contato_cm:
            return True
        if self.v_media is None or self.v_media > self.v_coleta:
            return False
        return float(np.hypot(*v_obst)) <= self.v_carga_max

    def _velocidade_media(self, t):
        pts = [p for p in self.historico if t - p[0] <= self.janela_coleta_s]
        if len(pts) < 3 or pts[-1][0] - pts[0][0] < 0.4 * self.janela_coleta_s:
            return None               # pouco historico (acabou de achar o marcador)
        return float(np.hypot(*(pts[-1][1] - pts[0][1]))) / (pts[-1][0] - pts[0][0])

    def _no_lado_de_coleta(self, ponto_px):
        """
        O ponto de contato esta no lado de coleta? Na aplicacao o marcador vai na
        FRENTE do veiculo; no carrinho de teste ele esta em cima, na parte de tras
        -- em ambos o lado de coleta e o lado do marcador: a direcao do centroide
        do veiculo (molde) ate o centro do marcador, +-angulo_coleta_graus.
        """
        if self.lado_coleta == "todos":
            return True
        if self.pose_m is None or float(np.hypot(*self._offset_local)) < 0.02:
            return False              # marcador no meio do molde: lado indefinido
        centro, angulo = self.pose_m
        r = _rot(angulo)
        corpo = centro + r @ self._offset_local
        lado = -(r @ self._offset_local)                  # corpo -> marcador
        if self.lado_coleta == "oposto":
            lado = -lado
        rel = np.asarray(ponto_px, float) / self.px_por_metro - corpo
        nr = float(np.hypot(*rel))
        return nr > 1e-6 and float(np.dot(rel, lado)) / (nr * float(np.hypot(*lado))) >= self.cos_coleta

    def _nivel(self, folga_cm, aprox, tempo, rapidez, ja_em_alerta):
        fechando = rapidez >= self.v_min and (np.isfinite(tempo) or aprox >= self.v_min)
        if folga_cm <= self.contato_cm and (fechando or ja_em_alerta):
            return "contato", f"folga de {folga_cm:.0f} cm depois de se aproximar"
        if fechando and (tempo <= self.tempo_alto_s or folga_cm <= self.dist_alta_cm):
            return "alto", (f"contato em {tempo:.1f} s" if tempo <= self.tempo_alto_s
                            else f"a {folga_cm:.0f} cm e se aproximando")
        if fechando and (tempo <= self.tempo_medio_s or folga_cm <= self.dist_media_cm):
            return "medio", (f"contato em {tempo:.1f} s" if tempo <= self.tempo_medio_s
                             else f"a {folga_cm:.0f} cm e se aproximando")
        return None, ""

    @staticmethod
    def _mais_proximo(obst, p, raio):
        """Pixel de obstaculo mais perto de p (busca so numa janela de lado ~2*raio)."""
        h, w = obst.shape
        r = int(np.ceil(raio)) + 2
        x0, y0 = max(0, int(p[0]) - r), max(0, int(p[1]) - r)
        x1, y1 = min(w, int(p[0]) + r + 1), min(h, int(p[1]) + r + 1)
        ys, xs = np.nonzero(obst[y0:y1, x0:x1])
        if len(xs) == 0:
            return np.asarray(p, float)
        d = (xs + x0 - p[0]) ** 2 + (ys + y0 - p[1]) ** 2
        i = int(np.argmin(d))
        return np.array([xs[i] + x0, ys[i] + y0], float)

    def _reter(self, risco, t):
        """Sobe na hora; so desce (ou some) depois de `retencao_alerta_s`."""
        if risco is not None:
            anterior = self._alerta
            if anterior is None or PESO[risco.nivel] >= PESO[anterior[0].nivel]:
                if anterior is None or risco.nivel != anterior[0].nivel:
                    log.warning("RISCO %s", risco.descrever())
                self._alerta = (risco, t)
            elif t - anterior[1] > self.retencao_s:
                log.info("risco diminuiu: %s", risco.descrever())
                self._alerta = (risco, t)
            else:
                antigo = anterior[0]
                antigo.folga_cm, antigo.tempo_s = risco.folga_cm, risco.tempo_s
                antigo.aproximacao_cm_s = risco.aproximacao_cm_s
                antigo.ponto_a, antigo.ponto_b = risco.ponto_a, risco.ponto_b
        elif self._alerta is not None and t - self._alerta[1] > self.retencao_s:
            log.info("risco encerrado")
            self._alerta = None
        return [self._alerta[0]] if self._alerta else []
