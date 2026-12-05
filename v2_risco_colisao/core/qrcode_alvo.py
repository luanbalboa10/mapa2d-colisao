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


class LocalizadorQR:
    def __init__(self, area, tipo="qrcode", texto="", aruco_id=-1, aruco_dicionario="4X4_50",
                 busca_local=2.5, varredura_s=0.2, perda_s=1.0):
        self.area = area
        self.tipo = str(tipo).lower()
        self.texto = str(texto or "")
        self.aruco_id = int(aruco_id)
        self.busca_local = float(busca_local)
        self.varredura_s = float(varredura_s)
        self.perda_s = float(perda_s)

        if self.tipo == "aruco":
            dic = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, f"DICT_{aruco_dicionario}"))
            self._aruco = cv2.aruco.ArucoDetector(dic, cv2.aruco.DetectorParameters())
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
        if pose is not None:
            self._ultima, self._t_ultima = pose, t
        self.ms = (time.perf_counter() - t0) * 1000
        return pose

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
