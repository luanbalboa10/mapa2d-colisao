"""
Localizacao do objeto vigiado pelo marcador colado em cima dele (QR code, ou
opcionalmente um marcador ArUco).

O marcador e procurado no frame BRUTO da camera, nao na vista top-down: a
2,47 m a camera ve ~5 px/cm, e a vista top-down tem 4 px/cm. Os 4 cantos
achados sao levados para a vista top-down pela homografia da calibracao, o que
da posicao E orientacao do objeto em metros.

LOCALIZAR x DECODIFICAR. Medido numa cena sintetica com a homografia real
(QR de 15 cm, 30 posicoes/angulos):

                              nitido   borrao 3 px   borrao 5 px
    localizar (recorte)       32/32       31/32         32/32     ~4 ms
    decodificar (recorte)     27/32       16/32          0/32    ~11 ms

O que o movimento estraga e a LEITURA do conteudo, nao a localizacao. Entao:
  - perdido: procura na area inteira (no maximo a cada `varredura_s`) e so
    trava num QR cujo conteudo foi LIDO e confere com `texto` -- tipicamente
    com o objeto parado, nitido;
  - travado: so LOCALIZA, numa janela em volta da ultima posicao. A identidade
    vem da continuidade: e o mesmo QR porque esta onde o anterior estava.

Para comparacao, um ArUco 4x4 de 15 cm: 32/32 ate com 8 px de borrao, ~2 ms.
Se o QR se perder demais em movimento, use `marcador.tipo: aruco`.

ArUco NA CAMERA REAL (carrinho de controle remoto, marcador de 8,8 cm, imagem
suave pelo ganho alto, 752 quadros gravados): com os parametros padrao do
OpenCV o marcador era achado em so 27% dos quadros -- inclusive parado, de um
quadro para o outro. Metade das falhas era a LEITURA dos bits (imagem suave) e
metade o CONTORNO (marcador girado ~30-45 graus, borda serrilhada). Com a
leitura e os limiares ajustados (_PARAMETROS_ARUCO): 74%. Nos quadros que ainda
falham, o quadrado preto do marcador ja visto e RASTREADO pela forma, sem ler
os bits (_rastrear_quadrado): 88%, com erro mediano de 3,7 px no frame contra a
leitura real.
"""

import logging
import time
from dataclasses import dataclass

import cv2
import numpy as np

log = logging.getLogger(__name__)


@dataclass
class PoseQR:
    """Onde o marcador esta, na vista top-down."""

    cantos_px: np.ndarray        # (4, 2) float, vista top-down, ordem do marcador (TL, TR, BR, BL)
    cantos_frame: np.ndarray     # (4, 2) float, no frame da camera
    centro_m: np.ndarray         # (x, y) em metros
    angulo: float                # rad: direcao TL -> TR do marcador na vista top-down
    lado_cm: float               # lado medido (conferencia do tamanho impresso)
    texto: str                   # conteudo do QR / id do ArUco com que o rastro travou
    lido: bool = True            # False: achado so pela forma (rastreio), sem ler os bits


# Ajustados na camera real (ver docstring do modulo): leitura tolerante dos bits
# (o 4x4_50 tem distancia de Hamming grande; medido 1 id errado em 752 quadros)
# e mais janelas de limiar adaptativo para achar o contorno do marcador girado.
_PARAMETROS_ARUCO = dict(
    errorCorrectionRate=1.0,
    perspectiveRemovePixelPerCell=8,
    perspectiveRemoveIgnoredMarginPerCell=0.3,
    adaptiveThreshWinSizeMin=5,
    adaptiveThreshWinSizeMax=45,
    adaptiveThreshWinSizeStep=4,
    adaptiveThreshConstant=5,
)


class LocalizadorQR:
    def __init__(self, area, tipo="qrcode", texto="", aruco_id=-1, aruco_dicionario="4X4_50",
                 busca_local=2.5, varredura_s=0.2, perda_s=1.0, rastreio_s=2.0):
        self.area = area
        self.tipo = str(tipo).lower()
        self.texto = str(texto or "")
        self.aruco_id = int(aruco_id)
        self.busca_local = float(busca_local)
        self.varredura_s = float(varredura_s)
        self.perda_s = float(perda_s)
        self.rastreio_s = float(rastreio_s)   # rastreio pela forma vale ate isso apos uma leitura
        self._t_leitura = -1e9

        if self.tipo == "aruco":
            dic = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, f"DICT_{aruco_dicionario}"))
            parametros = cv2.aruco.DetectorParameters()
            for nome, valor in _PARAMETROS_ARUCO.items():
                setattr(parametros, nome, valor)
            self._aruco = cv2.aruco.ArucoDetector(dic, parametros)
        elif self.tipo == "qrcode":
            # O detector baseado em ArUco (OpenCV >= 4.8) localiza QR menor e mais
            # borrado, e ~3x mais rapido que o classico.
            self._qr = cv2.QRCodeDetectorAruco() if hasattr(cv2, "QRCodeDetectorAruco") \
                else cv2.QRCodeDetector()
        else:
            raise ValueError(f"marcador.tipo invalido: {tipo!r} (use qrcode ou aruco)")

        # retangulo do frame que contem a area de referencia (+ folga de 5%)
        c = area.cantos_px
        x0, y0 = c.min(axis=0)
        x1, y1 = c.max(axis=0)
        fx, fy = 0.05 * (x1 - x0), 0.05 * (y1 - y0)
        self._roi_area = (int(x0 - fx), int(y0 - fy), int(np.ceil(x1 + fx)), int(np.ceil(y1 + fy)))

        self._ultima = None          # PoseQR
        self._t_ultima = -1e9
        self._t_varredura = -1e9
        self.ms = 0.0                # tempo gasto na ultima busca (diagnostico)

    @property
    def travado(self):
        return self._ultima is not None

    def esquecer(self):
        self._ultima, self._t_ultima = None, -1e9

    def localizar(self, frame, t):
        """Devolve PoseQR ou None (marcador nao visto neste quadro)."""
        t0 = time.perf_counter()
        if self._ultima is not None and t - self._t_ultima > self.perda_s:
            log.warning("marcador perdido ha mais de %.1f s: procurando na area inteira", self.perda_s)
            self._ultima = None
        pose = None
        if self._ultima is not None:
            cf = self._ultima.cantos_frame
            lado = max(np.ptp(cf[:, 0]), np.ptp(cf[:, 1]), 20.0)
            folga = self.busca_local * lado
            x0, y0 = cf.min(axis=0) - folga
            x1, y1 = cf.max(axis=0) + folga
            cinza, (ox, oy) = self._recorte(frame, (x0, y0, x1, y1))
            if cinza is not None:
                cands = self._candidatos(cinza, ler=False)
                if self.tipo == "aruco":
                    # o ArUco ja vem decodificado: confere o id tambem aqui. Sem
                    # isto a grade do ralo, lida como outro id, puxava a pose
                    cands = [c for c in cands if self._confere(c[1])]
                if cands:
                    ref = cf.mean(axis=0) - (ox, oy)
                    cands.sort(key=lambda c: float(np.hypot(*(c[0].mean(axis=0) - ref))))
                    pose = self._para_topdown(cands[0][0] + (ox, oy), self._ultima.texto)
        # ArUco e barato (~2 ms no recorte): procura na area inteira a cada quadro,
        # inclusive quando a busca local falhou. O QR (~30-50 ms) so quando perdido.
        if (pose is None and (self._ultima is None or self.tipo == "aruco")
                and (self.tipo == "aruco" or t - self._t_varredura >= self.varredura_s)):
            self._t_varredura = t
            cinza, (ox, oy) = self._recorte(frame, self._roi_area)
            if cinza is not None:
                for pts, texto in self._candidatos(cinza, ler=True):
                    if not self._confere(texto):
                        continue
                    pose = self._para_topdown(pts + (ox, oy), texto)
                    if pose is not None:
                        if self._ultima is None:
                            log.info("marcador '%s' encontrado (lado %.1f cm)", texto, pose.lado_cm)
                        break
        # Leitura falhou: rastreia o quadrado preto ja visto, pela forma
        if (pose is None and self.tipo == "aruco" and self._ultima is not None
                and t - self._t_leitura <= self.rastreio_s):
            cinza = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            cantos = self._rastrear_quadrado(cinza, self._ultima.cantos_frame)
            if cantos is not None:
                pose = self._para_topdown(cantos, self._ultima.texto)
                if pose is not None:
                    pose.lido = False
        if pose is not None:
            self._ultima, self._t_ultima = pose, t
            if pose.lido:
                self._t_leitura = t
        self.ms = (time.perf_counter() - t0) * 1000
        return pose

    @staticmethod
    def _rastrear_quadrado(cinza, cantos_ant, folga=1.5):
        """
        Acha o quadrado preto do marcador perto de onde ele estava, sem ler os
        bits: componente escuro (Otsu) com a area do anterior (+-30%), quase
        quadrado e cheio. Devolve os cantos na MESMA ordem dos anteriores (o giro
        entre quadros e pequeno), ou None. Recusa giro > 25 graus e salto maior
        que o lado: ai e outra coisa escura (roda, carro), nao o marcador.
        """
        c = cantos_ant.mean(axis=0)
        lado = float(np.mean(np.linalg.norm(cantos_ant - np.roll(cantos_ant, -1, axis=0), axis=1)))
        r = lado * folga + lado / 2
        h, w = cinza.shape[:2]
        x0, y0 = int(max(c[0] - r, 0)), int(max(c[1] - r, 0))
        x1, y1 = int(min(c[0] + r, w)), int(min(c[1] + r, h))
        if x1 - x0 < 16 or y1 - y0 < 16:
            return None
        rec = cv2.GaussianBlur(cinza[y0:y1, x0:x1], (3, 3), 0)
        _, b = cv2.threshold(rec, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        conts, _ = cv2.findContours(b, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        melhor = None
        for ct in conts:
            a = cv2.contourArea(ct)
            if not 0.7 * lado ** 2 < a < 1.35 * lado ** 2:
                continue
            (cx, cy), (rw, rh), _ = cv2.minAreaRect(ct)
            if min(rw, rh) / max(rw, rh) < 0.8 or a / (rw * rh) < 0.85:
                continue
            # 4 vertices e convexo: o ralo redondo (escuro, do mesmo tamanho)
            # passava nos testes acima e o rastreio "pulava" para ele
            poli = cv2.approxPolyDP(ct, 0.04 * cv2.arcLength(ct, True), True)
            if len(poli) != 4 or not cv2.isContourConvex(poli):
                continue
            d = float(np.hypot(cx + x0 - c[0], cy + y0 - c[1]))
            if d <= lado and (melhor is None or d < melhor[0]):
                melhor = (d, ct)
        if melhor is None:
            return None
        caixa = cv2.boxPoints(cv2.minAreaRect(melhor[1])) + (x0, y0)
        desl = caixa.mean(axis=0) - c
        cantos = min((np.roll(caixa, k, axis=0) for k in range(4)),
                     key=lambda cx: float(np.linalg.norm(cx - desl - cantos_ant, axis=1).sum()))
        giro = lambda q: np.arctan2(*(q[1] - q[0])[::-1])
        dgiro = abs((giro(cantos) - giro(cantos_ant) + np.pi) % (2 * np.pi) - np.pi)
        if np.degrees(dgiro) > 25:
            return None
        return cantos.astype(np.float32)

    def marcador_na_area(self, frame):
        """
        O marcador do objeto vigiado aparece na area neste quadro? Busca na area
        inteira, sem mexer no rastreamento. Usado para recusar a captura da base
        com o objeto dentro: ele ficaria gravado como "chao" e deixaria de ser
        detectado justamente no lugar onde estava.
        """
        cinza, (ox, oy) = self._recorte(frame, self._roi_area)
        if cinza is None:
            return False
        for pts, texto in self._candidatos(cinza, ler=True):
            if self._confere(texto) and self._para_topdown(pts + (ox, oy), texto) is not None:
                return True
        return False

    # -- interno ------------------------------------------------------------

    def _confere(self, texto):
        if texto is None or texto == "":
            return False                  # nao leu: nao da para saber se e o marcador certo
        if self.tipo == "aruco":
            return self.aruco_id < 0 or texto == str(self.aruco_id)
        return not self.texto or texto == self.texto

    @staticmethod
    def _recorte(frame, roi):
        h, w = frame.shape[:2]
        x0, y0 = max(0, int(roi[0])), max(0, int(roi[1]))
        x1, y1 = min(w, int(np.ceil(roi[2]))), min(h, int(np.ceil(roi[3])))
        if x1 - x0 < 16 or y1 - y0 < 16:
            return None, (0, 0)
        r = frame[y0:y1, x0:x1]
        if r.ndim == 3:
            r = cv2.cvtColor(r, cv2.COLOR_BGR2GRAY)
        return r, (x0, y0)

    def _candidatos(self, cinza, ler):
        """[(cantos (4,2) no recorte, texto ou None)]"""
        if self.tipo == "aruco":
            cantos, ids, _ = self._aruco.detectMarkers(cinza)
            if ids is None:
                return []
            return [(np.asarray(c, np.float32).reshape(4, 2), str(int(i)))
                    for c, i in zip(cantos, ids.ravel())]
        try:
            ok, pontos = self._qr.detectMulti(cinza)
        except cv2.error:
            return []
        if not ok or pontos is None:
            return []
        saida = []
        for pts in pontos:
            pts = np.asarray(pts, np.float32).reshape(4, 2)
            texto = self._ler(cinza, pts) if ler else None
            saida.append((pts, texto))
        return saida

    def _ler(self, cinza, pts):
        """Decodifica so um recorte em volta do QR: a imagem inteira custava 4x mais."""
        lado = max(np.ptp(pts[:, 0]), np.ptp(pts[:, 1]))
        (x0, y0), (x1, y1) = pts.min(axis=0) - 0.5 * lado, pts.max(axis=0) + 0.5 * lado
        r, (ox, oy) = self._recorte(cinza, (x0, y0, x1, y1))
        if r is None:
            return ""
        try:
            texto, _, _ = self._qr.detectAndDecode(r)
        except cv2.error:
            return ""
        return texto or ""

    def _para_topdown(self, cantos_frame, texto):
        cantos_frame = np.asarray(cantos_frame, np.float32)
        td = cv2.perspectiveTransform(cantos_frame.reshape(-1, 1, 2), self.area.M).reshape(4, 2)
        centro = td.mean(axis=0)
        if not (0 <= centro[0] < self.area.largura_px and 0 <= centro[1] < self.area.altura_px):
            return None          # marcador fora da area de referencia
        ppm = self.area.px_por_metro
        lados = np.linalg.norm(td - np.roll(td, -1, axis=0), axis=1)
        # direcao TL->TR: media das duas arestas paralelas (TL->TR e BL->BR), menos ruido
        direcao = (td[1] - td[0]) + (td[2] - td[3])
        angulo = float(np.arctan2(direcao[1], direcao[0]))
        return PoseQR(cantos_px=td, cantos_frame=cantos_frame, centro_m=centro / ppm,
                      angulo=angulo, lado_cm=float(lados.mean()) / ppm * 100.0, texto=texto)
