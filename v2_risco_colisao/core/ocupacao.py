"""
Deteccao de ocupacao: compara o mapa do chao vazio com o mapa ao vivo e produz a
grade de quadradinhos ocupados.

O problema real nao e "ver que algo mudou" -- e separar objeto de sombra e de
variacao de luz, senao a sombra da empilhadeira vira carga fantasma no mapa. Por
isso a comparacao nao e feita em BGR, e sim em CIELAB, onde luminosidade (L) e
cromaticidade (a, b) ficam em eixos separados:

  - objeto real  -> muda a cor (a, b) e/ou escurece muito alem da faixa de sombra
  - sombra       -> escurece L de forma proporcional mas PRESERVA a e b
  - textura      -> o termo de gradiente recupera objetos claros sobre piso claro,
                    que a diferenca de cor sozinha perderia
"""

import logging
from dataclasses import dataclass, field

import cv2
import numpy as np

log = logging.getLogger(__name__)


@dataclass
class ResultadoOcupacao:
    """Saida de um frame. `matriz` e o mapa 2D que alimenta a predicao de colisao."""

    matriz: np.ndarray                      # (n_lin, n_col) uint8: 0 livre, 1 ocupada
    fracoes: np.ndarray                     # (n_lin, n_col) float: fracao ocupada da celula
    mascara: np.ndarray                     # mascara binaria limpa, resolucao total
    mascara_crua: np.ndarray                # antes da morfologia/filtros (diagnostico)
    contornos: list = field(default_factory=list)        # poligonos precisos dos objetos
    caixas_orientadas: list = field(default_factory=list)  # (box_pts, (cx,cy), (w,h), angulo)
    fantasma: np.ndarray = None             # regioes onde a BASE esta desatualizada (nao contam)
    sombra: np.ndarray = None               # assinatura FROUXA de sombra (mais escuro, mesma cor),
                                            # antes da regra da aresta: para quem sabe que um
                                            # objeto conhecido lanca sombra (ver colisao_qr)

    @property
    def celulas_ocupadas(self):
        return int(self.matriz.sum())

    @property
    def total_celulas(self):
        return int(self.matriz.size)


class DetectorOcupacao:
    def __init__(
        self,
        base_topdown,
        px_por_metro=200.0,
        celula_cm=10.0,
        fracao_minima=0.25,
        limiar_cor=12.0,
        limiar_lum=40.0,
        razao_sombra_min=0.40,
        razao_sombra_max=0.92,
        peso_gradiente=0.6,
        limiar_gradiente=30.0,
        area_minima_cm2=100.0,
        desfoque=3,
        margem_seguranca_cm=0.0,
        histerese=0.6,
        persistencia_frames=3,
        movimento_max_cm=6.0,
        compensacao_local_cm=30.0,
        limiar_fraco=0.5,
        sombra_simetrica=True,
        detectar_fantasmas=True,
        curar_fantasmas_frames=60,
        retencao_frames=6,
        tolerancia_alinhamento_px=2,
    ):
        self.tolerancia_px = int(tolerancia_alinhamento_px)
        self.px_por_metro = float(px_por_metro)
        self.celula_cm = float(celula_cm)
        self.fracao_minima = float(fracao_minima)

        self.limiar_cor = float(limiar_cor)
        self.limiar_lum = float(limiar_lum)
        self.razao_sombra_min = float(razao_sombra_min)
        self.razao_sombra_max = float(razao_sombra_max)
        self.peso_gradiente = float(peso_gradiente)
        self.limiar_gradiente = float(limiar_gradiente)
        self.area_minima_cm2 = float(area_minima_cm2)

        # Lado da celula em pixels. Com 200 px/m e celula de 10 cm da 20 px exatos,
        # entao a grade fatia a imagem sem sobra nem arredondamento.
        self.celula_px = max(1, int(round(self.px_por_metro * self.celula_cm / 100.0)))
        self.px_por_cm = self.px_por_metro / 100.0
        self.area_minima_px = self.area_minima_cm2 * (self.px_por_cm ** 2)

        # Kernels definidos em cm, para nao mudarem de efeito quando px_por_metro muda.
        # A abertura precisa ser MENOR que o objeto mais fino a detectar (uma caneta
        # tem ~1 cm): 0,4 cm tira o chuvisco do sensor sem apagar a caneta.
        self._kernel_abrir = self._kernel_cm(0.4)
        self._kernel_fechar = self._kernel_cm(1.2)

        # O desfoque troca ruido por precisao de borda: medido neste piso, cada nivel
        # de desfoque engorda o objeto em ~0,5 cm por lado (1 -> +1 cm no total,
        # 5 -> +2 cm). O erro e sempre para MAIS, o lado seguro num detector de
        # colisao. 3 e o compromisso: absorve ruido do sensor mantendo o erro < 1 cm.
        self.desfoque = int(desfoque) if int(desfoque) % 2 == 1 else int(desfoque) + 1
        self.desfoque = max(1, self.desfoque)

        # Margem de seguranca DELIBERADA, somada ao contorno real do objeto.
        self.margem_seguranca_cm = float(margem_seguranca_cm)
        raio_margem = int(round(self.margem_seguranca_cm * self.px_por_cm))
        self._kernel_margem = (
            cv2.getStructuringElement(cv2.MORPH_ELLIPSE,
                                      (2 * raio_margem + 1, 2 * raio_margem + 1))
            if raio_margem > 0 else None
        )

        # Histerese NO NIVEL DA CELULA. A tentacao aqui e filtrar no tempo pixel a
        # pixel, mas isso sai caro nos dois sentidos: exigir que o pixel persista
        # ERODE o veiculo em movimento (a cada quadro ele ocupa pixels diferentes),
        # e relaxar para a uniao deixa um RASTRO do caminho ja percorrido. Ambos
        # mentem exatamente quando o mapa mais precisa estar certo.
        # A cintilacao real acontece na celula que fica em cima do limiar, entao e
        # la que ela se resolve: a celula acende em `fracao_minima` e so apaga
        # abaixo de `fracao_minima * histerese`. O contorno do objeto fica intacto.
        self.histerese = float(np.clip(histerese, 0.0, 1.0))
        self._matriz_anterior = None

        # Confirmacao temporal NO NIVEL DO OBJETO (componente conexo), nao do pixel.
        # Uma mancha so entra no mapa depois de aparecer em `persistencia_frames`
        # quadros seguidos na mesma regiao -- o chuvisco que pisca um quadro morre
        # aqui. Nao tem os defeitos do filtro por pixel: o objeto confirmado sai com
        # a forma INTEIRA do quadro atual (sem erosao, sem rastro), e basta ele se
        # sobrepor a posicao anterior com folga de `movimento_max_cm` por quadro.
        self.persistencia_frames = max(1, int(persistencia_frames))
        # Quadrado, nao disco: uma elipse de 49x49 px custava 6 ms por dilatacao (e
        # sao duas por quadro); o retangulo o OpenCV faz em passes separaveis, 0,3 ms.
        # Para uma folga de movimento a diferenca de forma nao importa.
        _lado = max(3, int(round(2 * float(movimento_max_cm) * self.px_por_cm)) | 1)
        self._kernel_movimento = cv2.getStructuringElement(cv2.MORPH_RECT, (_lado, _lado))
        self._idade = None

        # Campo de luz local calculado numa imagem reduzida (1 px ~ 2 cm): barato
        self._fator_luz = max(1, int(round(self.px_por_cm * 2)))
        janela = int(round(float(compensacao_local_cm) / 2.0))
        self._janela_luz_px = (max(3, janela) | 1) if compensacao_local_cm > 0 else 0

        # Histerese ESPACIAL (como no Canny): pixel acima do limiar e semente;
        # pixel acima de `limiar_fraco` x limiar so entra se estiver ligado a uma
        # semente. E o que recupera o miolo do objeto claro sobre piso claro.
        # Medido no piso vazio desta camera: score mediano 0,15, p99,9 = 0,45 --
        # a 0,5 passam 0,06% dos pixels do chao, todos soltos, sem semente perto.
        # Uma caixa clara de 40x30 cm tinha o miolo em 0,72 e era detectada em 0%.
        self.limiar_fraco = float(np.clip(limiar_fraco, 0.05, 1.0))
        self.sombra_simetrica = bool(sombra_simetrica)

        # Fantasma: algo estava no chao quando a base foi capturada e saiu. Ali a
        # base esta errada -- o chao esta livre mas difere da referencia. Ver
        # _separar_fantasmas. Apos `curar_fantasmas_frames` quadros seguidos como
        # fantasma, a base e corrigida naquele pedaco (0 = nunca corrige sozinho).
        self.detectar_fantasmas = bool(detectar_fantasmas)
        self.curar_fantasmas_frames = int(curar_fantasmas_frames)
        self._idade_fantasma = None
        self.curas = 0  # quantas vezes a base foi corrigida sozinha
        self._recentes = []   # ultimos quadros top-down: a cura usa a mediana deles

        # Retencao da celula: acende NA HORA, apaga so depois de `retencao_frames`
        # quadros seguidos abaixo do limiar de desligar. Medido com a area vazia e
        # uma perna de cadeira entrando 2 cm pela borda: o mapa trocava ~22 vezes
        # por segundo. A celula acende com 3% (48 px) e apaga abaixo de 1,8% (29 px);
        # a borda de um objeto fino tremendo 1-2 px em cima da divisa entre duas
        # celulas passa pelos dois valores. Atrasar o ACENDER custaria tempo de
        # reacao; atrasar so o APAGAR custa um rastro curto quando algo sai.
        self.retencao_frames = max(0, int(retencao_frames))
        self._abaixo = None

        # Objeto ja confirmado nao morre por uma falha de 1-2 quadros. Medido: uma
        # perna de cadeira sempre presente na mascara crua sumia apos a limpeza em
        # 13% dos quadros; como cada sumico zerava a idade e a volta exigia mais
        # `persistencia_frames` quadros, os 13% viravam 40% de ausencia -- a
        # confirmacao temporal, feita para matar pisca-pisca, multiplicava o pisca
        # de objeto real. Agora: idade guardada por `FALHAS_TOLERADAS` quadros e
        # area minima pela metade para quem ja estava confirmado.
        self._sem_ver = None
        self._confirmado_antes = None

        self.atualizar_base(base_topdown)

    def _kernel_cm(self, diametro_cm):
        lado = max(3, int(round(diametro_cm * self.px_por_cm)) | 1)
        return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (lado, lado))

    # -- base de referencia -------------------------------------------------

    def atualizar_base(self, base_topdown):
        """Define (ou troca em tempo real) a imagem do chao vazio."""
        if base_topdown is None:
            raise ValueError("A imagem base nao pode ser None.")

        self.base = base_topdown.copy()
        self._recalcular_base()

        self._matriz_anterior = None
        self._idade = None
        self._idade_fantasma = None
        self._sem_ver = None
        self._confirmado_antes = None
        log.info("Base de referencia definida (%dx%d px).",
                 base_topdown.shape[1], base_topdown.shape[0])

    def _recalcular_base(self):
        """Deriva da base tudo o que a deteccao usa (sem zerar historicos)."""
        base_suave = self._suavizar(self.base)
        lab = cv2.cvtColor(base_suave, cv2.COLOR_BGR2LAB).astype(np.float32)
        self._base_L, self._base_a, self._base_b = cv2.split(lab)
        self._base_grad = self._gradiente(base_suave)
        # Faixa da base na vizinhanca de +-tolerancia_px: o ao vivo so "difere" se
        # sair do minimo..maximo da base em volta. Uma linha fina e forte (rejunte,
        # pe da parede) que andou 1-2 px com a camera continua dentro da faixa; um
        # objeto real difere da vizinhanca inteira.
        if self.tolerancia_px > 0:
            k = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * self.tolerancia_px + 1,) * 2)
            self._faixa = {nome: (cv2.erode(c, k), cv2.dilate(c, k)) for nome, c in
                           (("L", self._base_L), ("a", self._base_a), ("b", self._base_b),
                            ("g", self._base_grad))}
        else:
            self._faixa = None
        self._modelo_piso()

    def _modelo_piso(self):
        """
        Como e o CHAO nesta camera: cor dominante da base e brilho local do piso.

        So entram pixels CONFIAVELMENTE piso: cor de piso e brilho a +-25% do
        piso global. O brilho local vem de uma media normalizada (soma dos pixels
        de piso / quantidade deles, numa janela larga): onde havia um objeto na
        base, o buraco e preenchido pelo chao em volta. A versao anterior trocava
        o objeto pela mediana global e depois tirava uma mediana local -- e um
        assento marrom com cor parecida com a do piso, mais a sombra dele, puxavam
        a referencia para 153 onde o chao real tinha 199. Com isso o chao livre
        ao vivo parecia 'claro demais para ser chao' e o fantasma nao era visto.
        """
        a0 = float(np.median(self._base_a))
        b0 = float(np.median(self._base_b))
        croma_ok = cv2.magnitude(self._base_a - a0, self._base_b - b0) <= self.limiar_cor
        L = self._base_L
        L_global = float(np.median(L[croma_ok])) if croma_ok.any() else float(np.median(L))
        confiavel = croma_ok & (np.abs(L / max(L_global, 1.0) - 1.0) <= 0.25)

        f = self._fator_luz
        h, w = L.shape
        tam = (max(1, w // f), max(1, h // f))
        peso = cv2.resize(confiavel.astype(np.float32), tam, interpolation=cv2.INTER_AREA)
        soma = cv2.resize(L * confiavel, tam, interpolation=cv2.INTER_AREA)
        janela = self._janela_luz_px if self._janela_luz_px else 15
        sigma = max(1.0, janela / 2.0)
        soma = cv2.GaussianBlur(soma, (0, 0), sigma)
        peso = cv2.GaussianBlur(peso, (0, 0), sigma)
        ref = np.where(peso > 1e-3, soma / np.maximum(peso, 1e-3), L_global)
        self._piso_L = cv2.resize(ref.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
        self._piso_a, self._piso_b = a0, b0
        self._base_e_piso = self._parece_piso(self._base_L, self._base_a, self._base_b)

    def _parece_piso(self, L, a, b):
        """Pixel com a cor do piso e brilho dentro de -20%/+25% do piso local."""
        croma = cv2.magnitude(a - self._piso_a, b - self._piso_b) <= self.limiar_cor
        r = L / np.maximum(self._piso_L, 1.0)
        return croma & (r >= 0.80) & (r <= 1.25)

    def _suavizar(self, img):
        """Desfoque de entrada; desfoque 1 significa nenhum."""
        if self.desfoque <= 1:
            return img
        return cv2.GaussianBlur(img, (self.desfoque, self.desfoque), 0)

    @staticmethod
    def _gradiente(img_bgr):
        """Magnitude do gradiente Sobel em escala de cinza."""
        cinza = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        gx = cv2.Sobel(cinza, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(cinza, cv2.CV_32F, 0, 1, ksize=3)
        return cv2.magnitude(gx, gy)

    # -- deteccao -----------------------------------------------------------

    def detectar(self, frame_topdown):
        """Vista top-down ao vivo -> ResultadoOcupacao."""
        if frame_topdown.shape[:2] != self.base.shape[:2]:
            raise ValueError(
                f"Frame {frame_topdown.shape[:2]} incompativel com a base "
                f"{self.base.shape[:2]}. Recalibre ou recapture a base."
            )

        vivo_suave = self._suavizar(frame_topdown)
        lab = cv2.cvtColor(vivo_suave, cv2.COLOR_BGR2LAB).astype(np.float32)
        L, a, b = cv2.split(lab)

        # 0. Compensacao de exposicao e balanco de branco ---------------------
        # A camera ajusta exposicao e cor sozinha, e a base pode ter vindo de outra
        # captura. Sem compensar, o chao inteiro "muda" alguns tons e os limiares
        # precisam ficar altos -- e ai o objeto claro sobre piso claro some.
        L, a, b = self._compensar(L, a, b)

        # 1. Evidencias separadas -------------------------------------------
        d_cor = cv2.magnitude(self._fora_da_faixa(a, "a", self._base_a),
                              self._fora_da_faixa(b, "b", self._base_b))
        d_lum = self._fora_da_faixa(L, "L", self._base_L)

        # Luz local (faixas de lampada, reflexos): a correcao local so pode
        # REDUZIR a diferenca, nunca cria-la. O campo de luz e suave; numa borda
        # nitida (sombra dura, objeto escuro) ele "vaza" e faria o chao vizinho
        # parecer mais claro. Com o minimo, mancha de luz some (pequena no local),
        # o vazamento some (pequeno no global) e objeto real fica (grande nos dois).
        if self._janela_luz_px:
            L_local = L / self._campo_de_luz(L, a, b)
            d_lum = np.minimum(d_lum, self._fora_da_faixa(L_local, "L", self._base_L))

        score = np.maximum(d_cor / self.limiar_cor, d_lum / self.limiar_lum)

        g_vivo = self._gradiente(vivo_suave)
        if self._faixa is not None:
            # aresta nova: mais forte que qualquer aresta da base em volta; aresta
            # que sumiu: a base tinha, e o ao vivo nao tem em nenhum lugar perto
            k = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * self.tolerancia_px + 1,) * 2)
            d_grad = np.maximum(g_vivo - self._faixa["g"][1],
                                self._base_grad - cv2.dilate(g_vivo, k)).clip(min=0)
        else:
            d_grad = np.abs(g_vivo - self._base_grad)
        if self.peso_gradiente > 0:
            score = np.maximum(score, self.peso_gradiente * (d_grad / self.limiar_gradiente))

        # 2. Rejeicao de sombra ---------------------------------------------
        # Sombra escurece L proporcionalmente mas nao mexe na cor. Se o pixel cai
        # nessa assinatura, ele sai da mascara mesmo tendo passado no score.
        razao = L / np.maximum(self._base_L, 1.0)
        mesma_cor = d_cor <= self.limiar_cor
        e_sombra = mesma_cor & (razao >= self.razao_sombra_min) & (razao <= self.razao_sombra_max)
        if self.sombra_simetrica:
            # O espelho: a sombra estava na BASE e sumiu. Acontece sempre que a
            # base e capturada com alguem sentado ou parado perto da area -- a
            # pessoa sai, o chao fica mais claro que a referencia e acendia como
            # objeto (medido: 8 celulas com a area vazia, so por isso).
            e_sombra |= mesma_cor & (razao >= 1.0 / self.razao_sombra_max) & (razao <= 1.0 / self.razao_sombra_min)

        # 3. Histerese espacial ---------------------------------------------
        # Antes isto era um limiar simples, e o objeto claro so aparecia pela
        # borda fina -- que a abertura morfologica logo abaixo apagava antes de o
        # preenchimento (4b) poder usa-la. O preenchimento sozinho tambem nao
        # servia: rejunte desalinhado forma quadrados fechados de 60 cm.
        # Sombra muda a luz do chao, nao cria contorno: a penumbra e suave. Uma
        # regiao com assinatura de sombra mas CERCADA de aresta nitida e objeto
        # neutro -- caixa branca, palete cinza. Sem isto a regra simetrica acima
        # apagava a caixa branca (91% -> 3% detectada) e o A4 branco (100% -> 0%).
        # Sombra do proprio objeto vigiado encosta nele com aresta nitida e volta
        # a ser objeto aqui; quem conhece o objeto filtra com esta assinatura.
        sombra_frouxa = ((d_cor <= 1.5 * self.limiar_cor) & (razao >= self.razao_sombra_min)
                         & (razao <= 0.98))
        e_sombra = self._devolver_objetos_neutros(e_sombra, d_grad)

        forte = (score >= 1.0) & ~e_sombra
        fraco = (score >= self.limiar_fraco) & ~e_sombra
        mascara_crua = self._histerese_espacial(forte, fraco)

        # 4. Limpeza morfologica --------------------------------------------
        # Abrir antes de fechar: o inverso inflaria o ruido em vez de elimina-lo.
        # Medido: abertura + filtro de area sozinhos ja seguram ruido gaussiano ate
        # sigma=20 sem uma unica celula falsa, entao nao ha filtro temporal de
        # pixel aqui para estragar a forma do objeto.
        mascara = cv2.morphologyEx(mascara_crua, cv2.MORPH_OPEN, self._kernel_abrir)
        mascara = cv2.morphologyEx(mascara, cv2.MORPH_CLOSE, self._kernel_fechar)

        # 4b. Preenche o miolo dos objetos -------------------------------------
        # Num objeto claro sobre piso claro, muitas vezes so a BORDA (gradiente)
        # passa no limiar; o miolo tem a mesma cor do chao. Preencher o contorno
        # externo devolve a forma solida do objeto.
        contornos_ext, _ = cv2.findContours(mascara, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(mascara, contornos_ext, -1, 255, cv2.FILLED)

        # 5. Descarte de componentes pequenos demais para ser carga ----------
        mascara = self._filtrar_por_area(mascara, manter=self._confirmado_antes)

        # 5-. Fantasmas: onde a base esta desatualizada -------------------
        mascara, fantasma = self._separar_fantasmas(mascara, L, a, b, g_vivo)
        self._curar_fantasmas(fantasma, frame_topdown)

        # 5a. Confirmacao temporal por objeto ---------------------------------
        mascara = self._confirmar_no_tempo(mascara)

        # 5b. Margem de seguranca explicita ----------------------------------
        # Fica DEPOIS do filtro de area, senao o ruido seria inflado junto e
        # passaria a sobreviver ao corte.
        if self._kernel_margem is not None:
            mascara = cv2.dilate(mascara, self._kernel_margem)

        # 6. Forma e margem dos objetos --------------------------------------
        contornos, caixas = self._extrair_formas(mascara)

        # 7. Grade de ocupacao -----------------------------------------------
        fracoes = self._calcular_fracoes(mascara)
        matriz = self._aplicar_histerese(fracoes)

        return ResultadoOcupacao(
            matriz=matriz,
            fracoes=fracoes,
            mascara=mascara,
            mascara_crua=mascara_crua,
            contornos=contornos,
            caixas_orientadas=caixas,
            fantasma=fantasma,
            sombra=sombra_frouxa,
        )

    def _fora_da_faixa(self, vivo, nome, base):
        """|vivo - base|, ou o quanto o vivo sai da faixa da base na vizinhanca."""
        if self._faixa is None:
            return np.abs(vivo - base)
        lo, hi = self._faixa[nome]
        return np.maximum(lo - vivo, vivo - hi).clip(min=0)

    def _compensar(self, L, a, b):
        """
        Ajusta o frame ao vivo para a mesma exposicao/cor da base.

        Ganho em L e deslocamento em a, b, estimados pela mediana. A segunda
        passada usa so os pixels que ja batem com a base, para que um objeto
        grande na cena nao puxe a estimativa. A estimativa usa 1 pixel a cada
        4 em cada eixo: a mediana nao muda e o custo cai 16x.
        """
        s = slice(None, None, 4)
        Ls, as_, bs = L[s, s], a[s, s], b[s, s]
        Lb, ab, bb = self._base_L[s, s], self._base_a[s, s], self._base_b[s, s]

        chao = np.ones(Ls.shape, dtype=bool)
        ganho, da, db = 1.0, 0.0, 0.0
        for _ in range(2):
            ganho = float(np.median(Lb[chao]) / max(np.median(Ls[chao]), 1.0))
            ganho = float(np.clip(ganho, 0.6, 1.6))
            da = float(np.median(as_[chao] - ab[chao]))
            db = float(np.median(bs[chao] - bb[chao]))
            chao = ((np.abs(Ls * ganho - Lb) < 12)
                    & (np.abs(as_ - da - ab) < 6)
                    & (np.abs(bs - db - bb) < 6))
            if chao.sum() < 0.2 * chao.size:  # cena quase toda ocupada: nao compensa
                return L, a, b
        L, a, b = L * ganho, a - da, b - db

        return L, a, b

    def _campo_de_luz(self, L, a, b):
        """
        Iluminacao LOCAL relativa a base: razao L_vivo / L_base suavizada por uma
        mediana larga (compensacao_local_cm).

        Corrige o que o ganho global nao alcanca: faixas de lampada (flicker no
        obturador rolante), reflexos e manchas de luz de janela. A mediana ignora
        objetos que cobrem menos da metade da janela; objeto claro maior que isso
        perde o miolo aqui, mas a borda continua detectada e o preenchimento
        (passo 4b) devolve a forma. Pixels que mudaram de COR sao objeto, nao luz,
        e ficam fora da estimativa -- senao criariam um halo em volta deles.
        """
        f = self._fator_luz
        h, w = L.shape
        tam = (w // f, h // f)
        reduz = lambda img: cv2.resize(img, tam, interpolation=cv2.INTER_AREA)

        razao = reduz(L) / np.maximum(reduz(self._base_L), 1.0)
        mudou_cor = cv2.magnitude(reduz(a) - reduz(self._base_a),
                                  reduz(b) - reduz(self._base_b)) > self.limiar_cor
        razao[mudou_cor | (razao < self.razao_sombra_min)] = 1.0

        q = np.clip(razao * 128.0, 0, 255).astype(np.uint8)  # medianBlur largo exige uint8
        campo = cv2.medianBlur(q, self._janela_luz_px).astype(np.float32) / 128.0
        campo = cv2.GaussianBlur(campo, (0, 0), self._janela_luz_px / 4.0)
        campo = cv2.resize(campo, (w, h), interpolation=cv2.INTER_LINEAR)
        return np.clip(campo, 0.6, 1.6)

    def _devolver_objetos_neutros(self, e_sombra, d_grad, fracao_nitida=0.5):
        """
        Componentes de `e_sombra` cuja borda e majoritariamente aresta nitida
        deixam de ser sombra.

        Nitida = d_grad >= limiar_gradiente. Medido nesta camera: a penumbra de
        sombras lancadas de 30% e 50% chega no maximo a 36 e 59; a de uma sombra
        real que sumiu, a 34; ja a borda de caixa branca/cinza fica em p90 ~300,
        e a de um A4 branco sem aresta em p90 100. A sombra de um objeto encosta
        nele de um lado (e la a borda e nitida), mas o resto do contorno e
        penumbra -- por isso o criterio e a FRACAO da borda, nao existir aresta.
        A beira da imagem nao conta: ali nao ha como medir aresta.

        Limite conhecido: objeto claro da cor do piso que entra numa regiao que
        estava SOMBREADA na base e fica com parte da borda colada em algo escuro
        da base pode ser lido como 'sombra que sumiu' (caso sintetico: 21%
        detectado). Tentar descontar a borda colada em objeto piorou tudo -- a
        propria aresta do objeto e 'objeto' -- e foi revertido.
        """
        m = e_sombra.astype(np.uint8)
        n, rotulos = cv2.connectedComponents(m, connectivity=8)
        if n <= 1:
            return e_sombra

        borda = (m - cv2.erode(m, np.ones((3, 3), np.uint8))) > 0
        borda[0, :] = borda[-1, :] = borda[:, 0] = borda[:, -1] = False
        nitida = cv2.dilate((d_grad >= self.limiar_gradiente).astype(np.uint8),
                            self._kernel_cm(0.8)) > 0

        total = np.bincount(rotulos[borda], minlength=n)
        nitidos = np.bincount(rotulos[borda & nitida], minlength=n)
        objeto = (total > 0) & (nitidos >= fracao_nitida * total)
        objeto[0] = False
        return e_sombra & ~objeto[rotulos]

    @staticmethod
    def _histerese_espacial(forte, fraco):
        """Componentes de `fraco` que contem ao menos um pixel `forte`."""
        fraco = fraco | forte
        n, rotulos = cv2.connectedComponents(fraco.astype(np.uint8), connectivity=8)
        if n <= 1:
            return np.zeros(forte.shape, dtype=np.uint8)
        semente = np.zeros(n, dtype=bool)
        semente[np.unique(rotulos[forte])] = True
        semente[0] = False  # fundo
        return semente[rotulos].astype(np.uint8) * 255

    def _separar_fantasmas(self, mascara, L, a, b, g_vivo):
        """
        Tira da mascara as regioes em que a diferenca vem de a BASE estar errada.

        O discriminador e onde esta a aresta. Um objeto real tem contorno no
        frame AO VIVO; um fantasma tem contorno so na BASE (o do objeto que saiu)
        e, ao vivo, ali e chao continuo. Medido com uma cadeira empurrada depois
        da captura: a borda da regiao detectada se dividiu limpa entre contorno
        so-ao-vivo (a cadeira na posicao nova) e so-na-base (a posicao antiga).

        1. Candidato = detectado, com cara de chao AO VIVO, sem cara de chao NA
           BASE, e longe de aresta ao vivo. A aresta ao vivo SEPARA candidatos:
           uma caixa cor-de-piso sem contorno escuro, colocada dentro da pegada
           de um objeto que saiu, nao se funde ao fantasma em volta dela.
        2. No anel em volta de cada candidato, a borda que encosta em algo que
           ESTA LA AGORA (detectado e sem cara de chao ao vivo) sai da conta.
           Sem isso a cadeira na posicao nova, colada na posicao antiga, votava
           contra o fantasma com a propria aresta. Medido: so 144 cm2 da pegada
           antiga eram reconhecidos.
        3. Fantasma se, no que sobra do anel, aresta so-na-base supera aresta ao
           vivo. Se quase todo o anel encosta em objeto (caixa com aresta escura),
           nao sobra o que votar e o candidato continua objeto -- o lado seguro.
        """
        vazio = np.zeros_like(mascara)
        if not self.detectar_fantasmas or not mascara.any():
            return mascara, vazio

        detectado = mascara > 0
        piso_vivo = self._parece_piso(L, a, b)
        aresta_vivo = g_vivo >= self.limiar_gradiente
        aresta_base = self._base_grad >= self.limiar_gradiente

        perto_aresta_vivo = cv2.dilate(aresta_vivo.astype(np.uint8), self._kernel_cm(0.5)) > 0
        cand = detectado & piso_vivo & ~self._base_e_piso & ~perto_aresta_vivo
        if not cand.any():
            return mascara, vazio

        m = cand.astype(np.uint8)
        k5 = np.ones((5, 5), np.uint8)
        expandido = cv2.dilate(m, k5)
        n, rot = cv2.connectedComponents(expandido, connectivity=8)
        anel = (expandido > 0) & ~(cv2.erode(m, k5) > 0)

        objeto_agora = detectado & ~piso_vivo
        encosta_objeto = cv2.dilate(objeto_agora.astype(np.uint8), k5) > 0
        vota = anel & ~encosta_objeto

        so_base = np.bincount(rot[vota & aresta_base & ~aresta_vivo], minlength=n)
        no_vivo = np.bincount(rot[vota & aresta_vivo], minlength=n)
        votantes = np.bincount(rot[vota], minlength=n)
        anel_total = np.bincount(rot[anel], minlength=n)

        e_fantasma = ((so_base > no_vivo)
                      & (so_base >= 0.15 * np.maximum(votantes, 1))
                      & (votantes >= 0.25 * anel_total))
        e_fantasma[0] = False

        # O fantasma inclui a faixa de aresta-da-base em volta (que nao tem cara
        # de chao nem perto de aresta ao vivo), senao ela ficava acesa sozinha
        fant = detectado & e_fantasma[rot] & ~objeto_agora
        fant |= cand & e_fantasma[rot]
        if not fant.any():
            return mascara, vazio

        limpa = mascara.copy()
        limpa[fant] = 0
        # sobras finas da faixa de transicao em volta do fantasma
        limpa = cv2.morphologyEx(limpa, cv2.MORPH_OPEN, self._kernel_abrir)
        limpa = self._filtrar_por_area(limpa)
        return limpa, fant.astype(np.uint8) * 255

    def _curar_fantasmas(self, fantasma, frame_topdown):
        """
        Fantasma que persiste por `curar_fantasmas_frames` quadros seguidos e
        corrigido na base: ali passa a valer o que a camera ve agora (o chao).

        So mexe onde ja foi confirmado como fantasma (cara de chao ao vivo, sem
        contorno ao vivo) e de forma estavel. E o que impede que uma cadeira
        arrastada deixe a sua silhueta acesa no mapa ate alguem recapturar a base.
        """
        if self.curar_fantasmas_frames <= 0:
            return
        self._recentes.append(frame_topdown)
        if len(self._recentes) > 9:
            self._recentes.pop(0)
        if self._idade_fantasma is None or self._idade_fantasma.shape != fantasma.shape:
            self._idade_fantasma = np.zeros(fantasma.shape, dtype=np.uint16)

        ativo = fantasma > 0
        self._idade_fantasma[ativo] += 1
        self._idade_fantasma[~ativo] = 0

        pronto = self._idade_fantasma >= self.curar_fantasmas_frames
        if not pronto.any():
            return

        # Cura o COMPONENTE inteiro que amadureceu, nao so os pixels que chegaram
        # ao limite: as franjas da borda amadurecem um ou dois quadros depois e
        # geravam uma rajada de curas de 4-7 cm2, cada uma recalculando a base.
        n, rot = cv2.connectedComponents(ativo.astype(np.uint8), connectivity=8)
        maduros = np.unique(rot[pronto])
        # e, de carona, os que ja passaram da metade: nasceram juntos, so depois
        meio = self._idade_fantasma >= max(1, self.curar_fantasmas_frames // 2)
        maduros = np.union1d(maduros, np.unique(rot[meio & ativo]))
        maduros = maduros[maduros > 0]
        alvo = np.isin(rot, maduros)
        regiao = cv2.dilate(alvo.astype(np.uint8), self._kernel_cm(2.0)) > 0
        # mediana dos ultimos quadros, nao um quadro so: senao o remendo carrega o
        # ruido daquele quadro e vira fonte de pisca-pisca ali mesmo
        remendo = np.median(np.stack(self._recentes), axis=0).astype(np.uint8)
        self.base[regiao] = remendo[regiao]
        self._recalcular_base()
        self._idade_fantasma[regiao] = 0
        self.curas += 1
        area_cm2 = regiao.sum() / self.px_por_cm ** 2
        (log.info if area_cm2 >= 20 else log.debug)(
            "Base corrigida sozinha num fantasma de %.0f cm2 (cura n. %d).", area_cm2, self.curas)

    def _filtrar_por_area(self, mascara, manter=None):
        """
        Descarta componentes menores que `area_minima_cm2`. Os que encostam em
        `manter` (objetos confirmados no quadro anterior, com folga de movimento)
        precisam so da metade: histerese de area, para um objeto real perto do
        minimo nao entrar e sair a cada quadro.
        """
        n, rotulos, stats, _ = cv2.connectedComponentsWithStats(mascara, connectivity=8)
        if n <= 1:
            return mascara

        minimo = np.full(n, self.area_minima_px, dtype=np.float64)
        if manter is not None and manter.shape == mascara.shape:
            vivos = np.unique(rotulos[(rotulos > 0) & manter])
            minimo[vivos] = 0.5 * self.area_minima_px
        ok = stats[:, cv2.CC_STAT_AREA] >= minimo
        ok[0] = False
        return np.where(ok[rotulos], 255, 0).astype(np.uint8)

    def _extrair_formas(self, mascara):
        """Poligono preciso + caixa orientada de cada objeto."""
        # Suaviza a borda antes de extrair o contorno: o ruido do sensor deixa a
        # mascara serrilhada pixel a pixel. Desfocar e re-limiarizar em 50% tira a
        # serrilha sem mover a borda (nem engordar o objeto).
        sigma = 0.4 * self.px_por_cm
        suave = cv2.GaussianBlur(mascara, (0, 0), sigma) if sigma >= 0.5 else mascara
        _, suave = cv2.threshold(suave, 127, 255, cv2.THRESH_BINARY)
        contornos, _ = cv2.findContours(suave, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        # Componente que a suavizacao apagou (fino, perto do minimo) continua na
        # mascara e acendendo celula -- entao ganha o contorno cru. Antes ele
        # sumia do painel 2 e o mapa mostrava celula acesa "do nada" (medido: 238
        # celula-quadro assim em 17 s). O corte de area ja foi feito na mascara.
        coberto = np.zeros_like(mascara)
        if contornos:
            cv2.drawContours(coberto, contornos, -1, 255, cv2.FILLED)
        sobra = cv2.bitwise_and(mascara, cv2.bitwise_not(coberto))
        if sobra.any():
            crus, _ = cv2.findContours(sobra, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            contornos = list(contornos) + [c for c in crus if cv2.contourArea(c) >= 4]

        poligonos, caixas = [], []
        for c in contornos:

            # approxPolyDP suaviza a serrilha do contorno sem perder os cantos reais
            epsilon = 0.008 * cv2.arcLength(c, True)
            poligonos.append(cv2.approxPolyDP(c, epsilon, True))

            # A caixa ORIENTADA e o que revela carga que ultrapassa as margens do
            # veiculo: ela acompanha a rotacao real, ao contrario de um bounding box.
            (cx, cy), (w, h), ang = cv2.minAreaRect(c)
            caixas.append({
                "pontos": cv2.boxPoints(((cx, cy), (w, h), ang)).astype(np.int32),
                "centro_m": (cx / self.px_por_metro, cy / self.px_por_metro),
                "dimensoes_m": (w / self.px_por_metro, h / self.px_por_metro),
                "angulo": ang,
                "area_m2": cv2.contourArea(c) / (self.px_por_metro ** 2),
            })

        return poligonos, caixas

    FALHAS_TOLERADAS = 2

    def _confirmar_no_tempo(self, mascara):
        """
        Idade de cada objeto = maior idade que ele encontra na vizinhanca da
        memoria + 1. So passam os objetos com idade >= persistencia_frames.

        A memoria guarda a idade por ate FALHAS_TOLERADAS quadros depois que o
        objeto some: uma falha curta nao zera a contagem (ver __init__).
        """
        if self.persistencia_frames <= 1:
            self._confirmado_antes = cv2.dilate(mascara, self._kernel_movimento) > 0
            return mascara

        n, rotulos = cv2.connectedComponents(mascara, connectivity=8)
        if self._idade is None or self._idade.shape != mascara.shape:
            self._idade = np.zeros(mascara.shape, dtype=np.uint8)
            self._sem_ver = np.zeros(mascara.shape, dtype=np.uint8)

        # Dilatacao em tons de cinza = maximo local: da a folga de movimento
        anterior = cv2.dilate(self._idade, self._kernel_movimento)

        idade_rotulo = np.zeros(n, dtype=np.uint8)
        sel = (rotulos > 0) & (anterior > 0)
        np.maximum.at(idade_rotulo, rotulos[sel], anterior[sel])
        idade_rotulo = np.minimum(idade_rotulo.astype(np.int32) + 1, 255).astype(np.uint8)
        idade_rotulo[0] = 0  # fundo

        atual = idade_rotulo[rotulos]
        presente = rotulos > 0
        # memoria: onde ha objeto agora, a idade atual; onde nao ha, a idade
        # antiga sobrevive ate FALHAS_TOLERADAS quadros sem ver nada ali
        self._sem_ver = np.where(presente, 0, np.minimum(self._sem_ver.astype(np.int32) + 1, 255)).astype(np.uint8)
        self._idade = np.where(presente, atual,
                               np.where(self._sem_ver <= self.FALHAS_TOLERADAS, self._idade, 0)).astype(np.uint8)

        confirmados = idade_rotulo >= self.persistencia_frames
        final = np.where(confirmados[rotulos], 255, 0).astype(np.uint8)
        self._confirmado_antes = cv2.dilate(final, self._kernel_movimento) > 0
        return final

    def _aplicar_histerese(self, fracoes):
        """
        Fracoes -> celulas acesas.

        Acende em `fracao_minima`, na hora. Uma celula acesa continua acesa
        enquanto estiver acima de `fracao_minima * histerese`, e mesmo abaixo
        disso por mais `retencao_frames` quadros seguidos. So a histerese de
        valor nao bastava: o tremor da borda de um objeto fino atravessa a faixa
        inteira entre os dois limiares (ver __init__).
        """
        acende = fracoes >= self.fracao_minima

        if self._matriz_anterior is None or self._matriz_anterior.shape != fracoes.shape:
            self._abaixo = np.zeros(fracoes.shape, dtype=np.int32)
            matriz = acende.astype(np.uint8)
        else:
            acima_do_desligar = fracoes >= self.fracao_minima * self.histerese
            self._abaixo = np.where(acima_do_desligar, 0, self._abaixo + 1)
            mantem = (self._matriz_anterior > 0) & (self._abaixo <= self.retencao_frames)
            matriz = (acende | mantem).astype(np.uint8)

        self._matriz_anterior = matriz
        return matriz

    def _calcular_fracoes(self, mascara):
        """
        Fracao de pixels ocupados por celula.

        O reshape em blocos faz a conta de todas as celulas de uma vez, sem laco
        Python -- o custo fica desprezivel mesmo a 30 FPS.
        """
        c = self.celula_px
        h, w = mascara.shape[:2]
        n_lin, n_col = h // c, w // c

        if n_lin == 0 or n_col == 0:
            return np.zeros((max(n_lin, 1), max(n_col, 1)), dtype=np.float32)

        recorte = (mascara[:n_lin * c, :n_col * c] > 0).astype(np.float32)
        return recorte.reshape(n_lin, c, n_col, c).mean(axis=(1, 3))


# ---------------------------------------------------------------------------
# Conferencia da base
# ---------------------------------------------------------------------------

# Limiares medidos neste piso (ver docstring de conferir_base):
#   base valida + ruido sigma<=4 ........ cc 0,87 a 0,95   desloc 0,01 cm
#   base valida + luz +-15% ............. cc 0,97 a 1,00   desloc 0,01 cm
#   camera deslocada 1 / 5 / 12 cm ...... cc 0,95 a 0,99   desloc exato
#   objeto cobrindo 5% da area .......... cc 0,21          desloc sem sentido
CORRELACAO_MINIMA = 0.70
DESLOCAMENTO_MAXIMO_CM = 1.0


def conferir_base(base_topdown, frame_topdown, px_por_metro):
    """
    A base ainda corresponde ao que a camera ve? Use com a AREA VAZIA.

    Sem esta conferencia a falha e silenciosa e perigosa: com a base de outra
    posicao da camera, o chao inteiro vira "diferenca", a limpeza morfologica
    engole quase tudo e sobram duas ou tres celulas acesas -- o mapa PARECE uma
    area vazia com um pouco de ruido, quando na verdade a referencia esta errada.

    O alinhamento e medido por ECC (translacao) sobre o contraste realcado, que
    e o que torna visivel o rejunte de um piso claro. Medido neste piso:

      - o DESLOCAMENTO recuperado e a medida da camera ter saido do lugar; ele
        acerta na mosca (1, 5 e 12 cm reais devolveram 0,99, 5,00 e 12,50 cm);
      - a CORRELACAO nao mede isso: ela continua alta (0,98) mesmo com a camera
        12 cm fora, porque o ECC justamente corrige a translacao. O que derruba
        a correlacao e a cena ser outra -- inclusive um objeto dentro da area,
        que ja a leva a 0,21 cobrindo so 5%.

    Por isso correlacao baixa nao e veredito de base velha, e sim de medicao
    INCONCLUSIVA: ou tem coisa na area, ou a cena mudou por completo.

    Devolve dict com: ok, veredito, correlacao, deslocamento_cm, mensagem.
    """
    cinza = lambda img: cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    realce = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    a = realce.apply(cinza(base_topdown)).astype(np.float32) / 255.0
    b = realce.apply(cinza(frame_topdown)).astype(np.float32) / 255.0

    try:
        cc, W = cv2.findTransformECC(
            a, b, np.eye(2, 3, dtype=np.float32), cv2.MOTION_TRANSLATION,
            (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 200, 1e-6), None, 5)
        desloc_px = float(np.hypot(W[0, 2], W[1, 2]))
    except cv2.error:
        cc, desloc_px = 0.0, float("nan")

    desloc_cm = desloc_px / (px_por_metro / 100.0)

    if cc < CORRELACAO_MINIMA:
        return {
            "ok": False, "veredito": "inconclusivo",
            "correlacao": cc, "deslocamento_cm": desloc_cm,
            "mensagem": (f"nao deu para conferir (correlacao {cc:.2f}). Ou ha objetos "
                         "na area, ou a base e de outra posicao/local. Esvazie a area "
                         "e tente de novo; se continuar baixo, recapture a base."),
        }

    if desloc_cm > DESLOCAMENTO_MAXIMO_CM:
        return {
            "ok": False, "veredito": "camera_moveu",
            "correlacao": cc, "deslocamento_cm": desloc_cm,
            "mensagem": (f"a camera saiu {desloc_cm:.1f} cm da posicao da base. "
                         "Reposicione a camera ou recapture a base."),
        }

    return {
        "ok": True, "veredito": "ok",
        "correlacao": cc, "deslocamento_cm": desloc_cm,
        "mensagem": f"base confere (correlacao {cc:.2f}, desvio {desloc_cm:.2f} cm).",
    }
