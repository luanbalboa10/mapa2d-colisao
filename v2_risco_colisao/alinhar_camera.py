#!/usr/bin/env python3
"""
Ajuda a reposicionar a camera USB exatamente onde a foto base foi tirada.

Mostra o video ao vivo com a foto base sobreposta e mede o desalinhamento
casando pontos do piso (rejuntes, tampas, moveis) entre a foto e o frame:

  - quadrilatero VERDE:   onde a area calibrada deveria estar (da foto)
  - quadrilatero AMARELO: onde essa mesma area esta agora no video

Mova/gire a camera ate os dois coincidirem e o erro ficar verde (OK).
A area deve estar vazia: pessoas e objetos no quadro atrapalham a medicao.

Teclas:  T = alterna sobreposicao (mistura / diferenca / so ao vivo)  |  Q = sair
"""

import logging
import sys
import time

import cv2
import numpy as np
import yaml

from base_da_imagem import FOTO_DEFAULT, mascara_vermelha
from core.camera import Camera
from core.roi import AreaReferencia

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

JANELA = "Alinhar camera - Q para sair | T troca sobreposicao"
ESCALA_MEDIDA = 0.5    # a medicao roda em meia resolucao (rapido e suficiente)
TOLERANCIA_PX = 4.0    # erro medio dos cantos aceito como alinhado (~0,6 cm no chao)
MODOS = ["mistura", "diferenca", "ao vivo"]


class MedidorAlinhamento:
    """Homografia foto base -> frame ao vivo, por ORB + RANSAC."""

    def __init__(self, foto):
        self.orb = cv2.ORB_create(nfeatures=3000, fastThreshold=5)
        self.matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        cinza = self._preparar(foto)
        # A linha vermelha so existe na foto: fora dela para nao casar com nada
        mascara = cv2.bitwise_not(cv2.dilate(
            mascara_vermelha(cv2.resize(foto, (cinza.shape[1], cinza.shape[0]))),
            np.ones((9, 9), np.uint8)))
        self.kp_base, self.desc_base = self.orb.detectAndCompute(cinza, mascara)

    @staticmethod
    def _preparar(img):
        cinza = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        cinza = cv2.resize(cinza, None, fx=ESCALA_MEDIDA, fy=ESCALA_MEDIDA,
                           interpolation=cv2.INTER_AREA)
        # Realca o rejunte, que e sutil num piso claro
        return cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(cinza)

    def medir(self, frame):
        """Devolve a homografia base->ao vivo (em pixels cheios) ou None."""
        if self.desc_base is None:
            return None
        kp, desc = self.orb.detectAndCompute(self._preparar(frame), None)
        if desc is None or len(kp) < 20:
            return None
        pares = self.matcher.knnMatch(self.desc_base, desc, k=2)
        bons = [m for m, n in (p for p in pares if len(p) == 2) if m.distance < 0.8 * n.distance]
        if len(bons) < 15:
            return None
        src = np.float32([self.kp_base[m.queryIdx].pt for m in bons])
        dst = np.float32([kp[m.trainIdx].pt for m in bons])
        H, inliers = cv2.findHomography(src, dst, cv2.RANSAC, 3.0)
        if H is None or inliers.sum() < 12:
            return None
        s = np.diag([ESCALA_MEDIDA, ESCALA_MEDIDA, 1.0])
        return np.linalg.inv(s) @ H @ s


def descrever_erro(cantos_base, cantos_vivo):
    erro = float(np.linalg.norm(cantos_vivo - cantos_base, axis=1).mean())
    dx, dy = (cantos_vivo.mean(axis=0) - cantos_base.mean(axis=0))
    v_base = cantos_base[1] - cantos_base[0]
    v_vivo = cantos_vivo[1] - cantos_vivo[0]
    giro = np.degrees(np.arctan2(v_vivo[1], v_vivo[0]) - np.arctan2(v_base[1], v_base[0]))
    giro = (giro + 180) % 360 - 180
    escala = np.linalg.norm(cantos_vivo[2] - cantos_vivo[0]) / np.linalg.norm(cantos_base[2] - cantos_base[0])

    dicas = []
    if abs(dx) > 2:
        dicas.append(f"imagem {abs(dx):.0f}px p/ {'DIREITA' if dx > 0 else 'ESQUERDA'}")
    if abs(dy) > 2:
        dicas.append(f"{abs(dy):.0f}px p/ {'BAIXO' if dy > 0 else 'CIMA'}")
    if abs(giro) > 0.3:
        dicas.append(f"girada {abs(giro):.1f} graus {'horario' if giro > 0 else 'anti-horario'}")
    if abs(escala - 1) > 0.01:
        dicas.append("camera mais ALTA que na foto" if escala < 1 else "camera mais BAIXA que na foto")
    return erro, dicas


def main():
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    try:
        area = AreaReferencia.carregar(cfg["arquivos"]["calibracao"])
    except FileNotFoundError as e:
        print(f"\nERRO: {e}")
        return 1

    res_cam = (int(cfg["camera"]["largura"]), int(cfg["camera"]["altura"]))
    foto = cv2.imread(FOTO_DEFAULT)
    if foto is None:
        print(f"\nERRO: foto base nao encontrada em '{FOTO_DEFAULT}'.")
        return 1
    foto = cv2.resize(foto, res_cam, interpolation=cv2.INTER_AREA)

    medidor = MedidorAlinhamento(foto)
    cantos_base = area.cantos_px.astype(np.float64)

    cam = Camera(indice=cfg["camera"]["indice"], largura=res_cam[0],
                 altura=res_cam[1], fps=cfg["camera"]["fps"],
                 fps_minimo=cfg["camera"].get("fps_minimo", 0),
                 travar_imagem=cfg["camera"].get("travar_imagem", False),
        arquivo_ajustes=cfg["arquivos"].get("ajustes_camera"))
    if not cam.iniciar():
        print("\nERRO: nao foi possivel abrir a camera.")
        return 1

    print("\nMova a camera ate o quadrilatero AMARELO coincidir com o VERDE.")
    print("Deixe a area vazia. T troca a sobreposicao, Q sai.\n")

    modo = 0
    H = None
    t_medida = 0.0
    try:
        while True:
            frame = cam.ler()
            if frame is None or frame.mean() < 5:  # primeiros frames saem pretos
                cv2.waitKey(20)
                continue
            if frame.shape[:2] != foto.shape[:2]:
                frame = cv2.resize(frame, res_cam)

            if time.time() - t_medida > 0.3:
                H = medidor.medir(frame)
                t_medida = time.time()

            if MODOS[modo] == "mistura":
                vista = cv2.addWeighted(frame, 0.5, foto, 0.5, 0)
            elif MODOS[modo] == "diferenca":
                vista = cv2.absdiff(frame, foto)
                vista = cv2.convertScaleAbs(vista, alpha=3.0)
            else:
                vista = frame.copy()

            cv2.polylines(vista, [cantos_base.astype(np.int32)], True, (0, 255, 0), 3)

            if H is None:
                linhas = ["Sem medicao: area com objetos/pessoas ou camera muito deslocada"]
                cor = (0, 0, 255)
            else:
                cantos_vivo = cv2.perspectiveTransform(
                    cantos_base.reshape(-1, 1, 2), H).reshape(-1, 2)
                cv2.polylines(vista, [cantos_vivo.astype(np.int32)], True, (0, 255, 255), 3)
                erro, dicas = descrever_erro(cantos_base, cantos_vivo)
                ok = erro <= TOLERANCIA_PX
                cor = (0, 200, 0) if ok else (0, 0, 255)
                linhas = [f"Erro medio: {erro:.1f} px  {'-> ALINHADO, pode rodar o mapa2d.py' if ok else ''}"]
                if not ok:
                    linhas.append("Conteudo ao vivo esta: " + (", ".join(dicas) or "quase la"))

            preview = cv2.resize(vista, None, fx=0.6, fy=0.6)
            cv2.rectangle(preview, (0, 0), (preview.shape[1], 30 + 28 * len(linhas)), (0, 0, 0), -1)
            cv2.putText(preview, f"Sobreposicao: {MODOS[modo]}  (T troca)", (10, 22),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
            for i, texto in enumerate(linhas):
                cv2.putText(preview, texto, (10, 50 + 28 * i),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.7, cor, 2)
            cv2.imshow(JANELA, preview)

            tecla = cv2.waitKey(1) & 0xFF
            if tecla in (ord("q"), ord("Q"), 27):
                break
            if tecla in (ord("t"), ord("T")):
                modo = (modo + 1) % len(MODOS)
    finally:
        cam.parar()
        cv2.destroyAllWindows()
    return 0


if __name__ == "__main__":
    sys.exit(main())
