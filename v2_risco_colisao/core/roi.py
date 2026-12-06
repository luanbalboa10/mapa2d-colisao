"""
Area de interesse e retificacao top-down.

Os 4 cantos clicados no chao definem uma homografia que endireita a perspectiva e
recorta tudo que esta fora da area. O resultado e uma vista de topo com escala
metrica constante: cada pixel vale sempre 1/px_por_metro metros, em qualquer ponto
da imagem. E isso que permite medir o objeto em centimetros e fatiar o mapa em
celulas de 10 cm iguais.
"""

import json
import logging
import os

import cv2
import numpy as np

log = logging.getLogger(__name__)

# Ordem obrigatoria dos cliques na calibracao
ORDEM_CANTOS = ["Superior Esquerdo (TL)", "Superior Direito (TR)",
                "Inferior Direito (BR)", "Inferior Esquerdo (BL)"]


class AreaReferencia:
    """Transforma o frame da camera na vista top-down da area de referencia."""

    def __init__(self, cantos_px, largura_m, altura_m, px_por_metro,
                 resolucao_frame=None):
        self.cantos_px = np.asarray(cantos_px, dtype=np.float32)
        self.largura_m = float(largura_m)
        self.altura_m = float(altura_m)
        self.px_por_metro = float(px_por_metro)

        # Resolucao do frame em que os cantos foram medidos. Sem isso o sistema
        # nao tem como saber que a camera voltou num modo diferente -- e ai o warp
        # recorta o pedaco errado da imagem CALADO, que e o pior tipo de falha.
        self.resolucao_frame = (
            (int(resolucao_frame[0]), int(resolucao_frame[1]))
            if resolucao_frame is not None else None
        )

        # Dimensoes da vista retificada, em pixels
        self.largura_px = int(round(self.largura_m * self.px_por_metro))
        self.altura_px = int(round(self.altura_m * self.px_por_metro))

        destino = np.array([
            [0, 0],
            [self.largura_px - 1, 0],
            [self.largura_px - 1, self.altura_px - 1],
            [0, self.altura_px - 1],
        ], dtype=np.float32)

        self.M = cv2.getPerspectiveTransform(self.cantos_px, destino)
        self.M_inversa = np.linalg.inv(self.M)
        self._M_calibrada = self.M.copy()
        self._cantos_calibrados = self.cantos_px.copy()
        self.correcao = np.eye(3)            # correcao da camera que escorregou (AlinhadorBase)
        self.deslocamento_px = np.zeros(2)

    def deslocar(self, dx, dy):
        """Correcao so de translacao (dx, dy) px em relacao a calibracao."""
        self.definir_correcao(np.array([[1, 0, dx], [0, 1, dy], [0, 0, 1]], dtype=np.float64))

    def recalibrar(self, cantos_px):
        """Nova calibracao (cantos medidos de novo, ex.: pelo rejunte); zera a correcao."""
        self.cantos_px = np.asarray(cantos_px, dtype=np.float32)
        destino = np.float32([[0, 0], [self.largura_px - 1, 0],
                              [self.largura_px - 1, self.altura_px - 1], [0, self.altura_px - 1]])
        self._M_calibrada = cv2.getPerspectiveTransform(self.cantos_px, destino).astype(np.float64)
        self._cantos_calibrados = self.cantos_px.copy()
        self.definir_correcao(np.eye(3))

    def definir_correcao(self, C):
        """
        Corrige uma camera que andou depois da calibracao: a vista top-down passa
        a ser C @ (vista calibrada). Tudo que usa M (warp, marcador, desenho)
        acompanha.
        """
        self.correcao = np.asarray(C, dtype=np.float64)
        self.M = self.correcao @ self._M_calibrada
        self.M_inversa = np.linalg.inv(self.M)
        centro = np.float32([[[self.largura_px / 2, self.altura_px / 2]]])
        self.deslocamento_px = (cv2.perspectiveTransform(centro, self.correcao)[0, 0]
                                - centro[0, 0]).astype(float)
        destino = np.float32([[0, 0], [self.largura_px - 1, 0],
                              [self.largura_px - 1, self.altura_px - 1], [0, self.altura_px - 1]])
        self.cantos_px = cv2.perspectiveTransform(destino[None], self.M_inversa)[0].astype(np.float32)

    # -- uso ----------------------------------------------------------------

    def compativel_com(self, largura, altura, tolerancia=0.01):
        """
        A calibracao serve para um frame largura x altura?

        Devolve (serve, motivo). Mudar so a amostragem (1920x1080 -> 1280x720) e
        recuperavel por escala, porque o campo de visao e o mesmo. Mudar a PROPORCAO
        significa que a camera recortou ou alargou a cena: os cantos nao tem como
        ser corrigidos e a calibracao precisa ser refeita.
        """
        if self.resolucao_frame is None:
            return True, "calibracao antiga, sem resolucao registrada"

        lc, ac = self.resolucao_frame
        if (largura, altura) == (lc, ac):
            return True, "resolucao identica"

        if abs((largura / altura) - (lc / ac)) > tolerancia:
            return False, (f"proporcao diferente: calibrado em {lc}x{ac} "
                           f"({lc/ac:.3f}), camera em {largura}x{altura} "
                           f"({largura/altura:.3f}) -- o campo de visao mudou")

        return True, f"escala de {lc}x{ac} para {largura}x{altura}"

    def redimensionar_para(self, largura, altura):
        """Nova AreaReferencia com os cantos reescalados para outra resolucao."""
        if self.resolucao_frame is None:
            raise ValueError("calibracao sem resolucao registrada; nao da para reescalar")

        lc, ac = self.resolucao_frame
        cantos = self.cantos_px * np.array([largura / lc, altura / ac], dtype=np.float32)
        return AreaReferencia(cantos, self.largura_m, self.altura_m,
                              self.px_por_metro, (largura, altura))

    def aplicar(self, frame):
        """Frame da camera -> vista top-down recortada na area de referencia."""
        return cv2.warpPerspective(
            frame, self.M, (self.largura_px, self.altura_px), flags=cv2.INTER_LINEAR
        )

    def desenhar_contorno(self, frame, cor=(0, 0, 255), espessura=2, altura=None):
        """
        Marca a area de referencia sobre o frame (copia).

        Com `altura`, o frame e reduzido ANTES de desenhar (INTER_LINEAR, ~1 ms)
        e os cantos sao reescalados. Reduzir o 1080p ja desenhado, com INTER_AREA,
        dentro do painel custava 4-5 ms por quadro so para exibir.
        """
        if altura is not None and altura < frame.shape[0]:
            k = altura / frame.shape[0]
            saida = cv2.resize(frame, (int(round(frame.shape[1] * k)), altura),
                               interpolation=cv2.INTER_LINEAR)
        else:
            k = 1.0
            saida = frame.copy()
        cantos = self.cantos_px * k
        pts = cantos.astype(np.int32).reshape(-1, 1, 2)
        cv2.polylines(saida, [pts], isClosed=True, color=cor, thickness=espessura,
                      lineType=cv2.LINE_AA)
        for i, (x, y) in enumerate(cantos.astype(int)):
            cv2.circle(saida, (x, y), 5, cor, -1)
            cv2.putText(saida, str(i + 1), (x + 8, y - 8),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, cor, 2)
        return saida

    def px_para_metros(self, x_px, y_px):
        """Coordenada da vista top-down -> metros, com origem no canto TL da area."""
        return x_px / self.px_por_metro, y_px / self.px_por_metro

    # -- persistencia -------------------------------------------------------

    def para_dict(self):
        return {
            "cantos_px": self.cantos_px.tolist(),
            "largura_m": self.largura_m,
            "altura_m": self.altura_m,
            "px_por_metro": self.px_por_metro,
            "largura_px": self.largura_px,
            "altura_px": self.altura_px,
            "resolucao_frame": list(self.resolucao_frame) if self.resolucao_frame else None,
            "matriz_homografia": self.M.tolist(),
            "cantos_calibrados_px": self._cantos_calibrados.tolist(),
        }

    def salvar(self, caminho):
        os.makedirs(os.path.dirname(os.path.abspath(caminho)), exist_ok=True)
        with open(caminho, "w", encoding="utf-8") as f:
            json.dump(self.para_dict(), f, indent=2, ensure_ascii=False)
        log.info("Calibracao salva em %s", caminho)

    @classmethod
    def carregar(cls, caminho):
        if not os.path.exists(caminho):
            raise FileNotFoundError(
                f"Calibracao nao encontrada em '{caminho}'. "
                "Rode primeiro: python calibrar_area.py"
            )
        with open(caminho, "r", encoding="utf-8") as f:
            d = json.load(f)
        return cls(d["cantos_px"], d["largura_m"], d["altura_m"], d["px_por_metro"],
                   d.get("resolucao_frame"))


def ordenar_cantos(pontos):
    """
    Reordena 4 pontos quaisquer para TL, TR, BR, BL.

    Rede de seguranca caso os cliques saiam fora de ordem: a soma x+y e minima no
    canto superior esquerdo e maxima no inferior direito; a diferenca y-x separa
    os outros dois.
    """
    pts = np.asarray(pontos, dtype=np.float32)
    soma = pts.sum(axis=1)
    dif = np.diff(pts, axis=1).ravel()  # y - x
    return np.array([
        pts[np.argmin(soma)],  # TL
        pts[np.argmin(dif)],   # TR
        pts[np.argmax(soma)],  # BR
        pts[np.argmax(dif)],   # BL
    ], dtype=np.float32)


class AlinhadorBase:
    """
    Mantem a vista ao vivo alinhada com a base quando a camera escorrega.

    Medido neste suporte: depois de firmada, a camera ainda desceu ~7 px na vista
    top-down (1,8 cm) em poucos minutos. A base fica deslocada da imagem ao vivo e
    toda linha forte vira "diferenca": o pe da parede acendia a fileira de cima
    inteira e o rejunte aparecia na mascara. Recapturar a base resolve so ate o
    proximo escorregao.

    A cada `intervalo_s` mede, por correlacao de fase entre as BORDAS (Sobel) da
    base e do quadro ao vivo, quanto o ao vivo esta deslocado, e corrige a
    homografia da area. As bordas sao o rejunte, que cobre a area toda; um
    carrinho ou uma caixa sao pouca coisa perto dele, e uma medicao fraca
    (resposta baixa, ex.: pessoa sobre a area) e ignorada. Medido: residuo de
    0,1 px na media da area; o que sobra de giro (1-2 px nos cantos) a tolerancia
    de alinhamento do detector absorve. (Uma correcao afim por regioes foi
    testada e saiu pior: cada regiao mede com ~1 px de ruido.)
    """

    def __init__(self, area, base_topdown, intervalo_s=1.0, max_cm=8.0,
                 resposta_min=0.08, minimo_px=0.3, recalibrador=None, recalibrar_cm=4.0,
                 intervalo_recal_s=5.0):
        self.area = area
        # Camera escorregou mais que `recalibrar_cm`: em vez de so empurrar a vista
        # (que nao corrige giro/inclinacao e tem limite em max_cm), mede os cantos
        # de novo pelas linhas do rejunte -- recalibrador(frame) -> cantos ou erro.
        # A base continua valendo: ela e a vista de cima do chao, e com a
        # calibracao certa o chao ao vivo volta a cair em cima dela.
        self.recalibrador = recalibrador
        self.recalibrar_px = float(recalibrar_cm) * area.px_por_metro / 100.0
        self.intervalo_recal_s = float(intervalo_recal_s)
        self._t_recal = -1e9
        self.recalibracoes = 0
        self.intervalo_s = float(intervalo_s)
        self.max_px = float(max_cm) * area.px_por_metro / 100.0
        self.resposta_min = float(resposta_min)
        self.minimo_px = float(minimo_px)
        self._t = -1e9
        self.ultima_resposta = 0.0
        self.definir_base(base_topdown)

    @staticmethod
    def _bordas(img):
        cinza = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        cinza = cv2.GaussianBlur(cinza, (3, 3), 0).astype(np.float32)
        gx = cv2.Sobel(cinza, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(cinza, cv2.CV_32F, 0, 1, ksize=3)
        return cv2.magnitude(gx, gy)

    def definir_base(self, base_topdown):
        """Chamar quando a base muda (tecla B)."""
        self._base = self._bordas(base_topdown)
        self._janela = cv2.createHanningWindow(self._base.shape[::-1], cv2.CV_32F)

    def medir(self, topdown):
        """(dx, dy, resposta): o ao vivo esta deslocado (dx, dy) px em relacao a base."""
        (dx, dy), resp = cv2.phaseCorrelate(self._base, self._bordas(topdown), self._janela)
        return dx, dy, resp

    def _tentar_recalibrar(self, frame, t, motivo_cm):
        if self.recalibrador is None or frame is None or t - self._t_recal < self.intervalo_recal_s:
            return False
        self._t_recal = t
        try:
            cantos = self.recalibrador(frame)
        except Exception as e:      # linhas escondidas, pessoa na frente...: tenta depois
            log.info("Recalibracao pelo rejunte nao deu agora (%s); tento de novo em %.0f s.",
                     e, self.intervalo_recal_s)
            return False
        self.area.recalibrar(cantos)
        self.recalibracoes += 1
        log.warning("Camera andou %.1f cm: RECALIBRADA sozinha pelas linhas do piso (n. %d).",
                    motivo_cm, self.recalibracoes)
        return True

    def atualizar(self, topdown, t, forcar=False, frame=None):
        """Chamar a cada quadro (barato fora do intervalo). True se corrigiu.
        Com `frame` (imagem da camera), recalibra pelo rejunte quando a camera
        andou demais."""
        if not forcar and t - self._t < self.intervalo_s:
            return False
        self._t = t
        atual_cm = np.hypot(*self.area.deslocamento_px) / self.area.px_por_metro * 100
        if np.hypot(*self.area.deslocamento_px) > self.recalibrar_px:
            if self._tentar_recalibrar(frame, t, atual_cm):
                return True
        dx, dy, resp = self.medir(topdown)
        self.ultima_resposta = resp
        if resp < self.resposta_min or np.hypot(dx, dy) < self.minimo_px:
            return False
        anterior = self.area.correcao.copy()
        T = np.array([[1, 0, -dx], [0, 1, -dy], [0, 0, 1]], dtype=np.float64)
        self.area.definir_correcao(T @ anterior)
        total_cm = np.hypot(*self.area.deslocamento_px) / self.area.px_por_metro * 100
        if total_cm > self.max_px / self.area.px_por_metro * 100:
            # A recalibracao parte da posicao JA CORRIGIDA pela medicao (preve as
            # linhas do rejunte perto de onde estao); se nao der, desfaz.
            if self._tentar_recalibrar(frame, t, total_cm):
                return True
            self.area.definir_correcao(anterior)
            log.warning("Camera parece ter andado %.1f cm: mais do que o alinhamento automatico "
                        "corrige. Recalibre (python recalibrar_pelo_rejunte.py).", total_cm)
            self.area.definir_correcao(anterior)
            return False
        if np.hypot(dx, dy) >= 1.0:
            log.info("Camera escorregou: alinhamento com a base corrigido em %.1f px "
                     "(correcao total %.1f cm).", np.hypot(dx, dy), total_cm)
        return True
