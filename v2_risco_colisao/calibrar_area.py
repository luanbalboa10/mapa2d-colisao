#!/usr/bin/env python3
"""
PASSO 1 - Calibracao da area de referencia.

Clique nos 4 cantos da area marcada no chao, NA ORDEM:
    1. Superior Esquerdo  (TL)
    2. Superior Direito   (TR)
    3. Inferior Direito   (BR)
    4. Inferior Esquerdo  (BL)

Depois informe as dimensoes reais da area (default 1,20 m x 1,20 m).
O resultado e salvo em dados/calibracao.json.

Teclas:  R = reiniciar  |  C = calcular e ver preview  |  Q = sair
"""

import logging
import sys

import cv2
import numpy as np
import yaml

from core.camera import Camera
from core.roi import AreaReferencia, ORDEM_CANTOS

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

CORES = [(0, 255, 0), (0, 255, 255), (0, 0, 255), (255, 0, 255)]
JANELA = "Calibracao - clique nos 4 cantos (TL, TR, BR, BL)"

LARGURA_DEFAULT = 1.20
ALTURA_DEFAULT = 1.20

pontos = []       # coordenadas no frame ORIGINAL (nao no preview)
escala_preview = 1.0


def ao_clicar(evento, x, y, flags, param):
    if evento == cv2.EVENT_LBUTTONDOWN and len(pontos) < 4:
        # O preview e reduzido para caber na tela; o clique volta para a escala real
        pontos.append((int(x / escala_preview), int(y / escala_preview)))
        print(f"  Ponto {len(pontos)} ({ORDEM_CANTOS[len(pontos)-1]}): {pontos[-1]}")


def perguntar_dimensao(rotulo, default):
    entrada = input(f"  {rotulo} em metros [{default:.2f}]: ").strip().replace(",", ".")
    if not entrada:
        return default
    try:
        valor = float(entrada)
        if valor <= 0:
            raise ValueError
        return valor
    except ValueError:
        print("    Valor invalido, usando o default.")
        return default


def main():
    global escala_preview

    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    cam = Camera(
        indice=cfg["camera"]["indice"],
        largura=cfg["camera"]["largura"],
        altura=cfg["camera"]["altura"],
        fps=cfg["camera"]["fps"],
        fps_minimo=cfg["camera"].get("fps_minimo", 0),
        travar_imagem=cfg["camera"].get("travar_imagem", False),
        arquivo_ajustes=cfg["arquivos"].get("ajustes_camera"),
    )
    if not cam.iniciar():
        print("\nERRO: nao foi possivel abrir a camera.")
        print("Rode 'python -m core.camera' para listar os indices disponiveis.")
        return 1

    # Reduz o preview ate caber numa tela de ~1280 px de largura
    escala_preview = min(1.0, 1280.0 / cam.largura)

    cv2.namedWindow(JANELA)
    cv2.setMouseCallback(JANELA, ao_clicar)

    print("\n" + "=" * 62)
    print("Clique nos 4 cantos da area de referencia, nesta ordem:")
    for i, nome in enumerate(ORDEM_CANTOS):
        print(f"   {i+1}. {nome}")
    print("Teclas: R = reiniciar | C = calcular | Q = sair")
    print("=" * 62 + "\n")

    area = None
    try:
        while True:
            frame = cam.ler()
            if frame is None:
                continue

            tela = cv2.resize(frame, None, fx=escala_preview, fy=escala_preview)

            instrucao = (ORDEM_CANTOS[len(pontos)] if len(pontos) < 4
                         else "4 cantos prontos - tecle C para calcular")
            cv2.rectangle(tela, (0, 0), (tela.shape[1], 30), (0, 0, 0), -1)
            cv2.putText(tela, instrucao, (10, 21),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)

            for i, (px, py) in enumerate(pontos):
                p = (int(px * escala_preview), int(py * escala_preview))
                cv2.circle(tela, p, 7, CORES[i], -1)
                cv2.putText(tela, str(i + 1), (p[0] + 10, p[1] - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, CORES[i], 2)

            if len(pontos) >= 2:
                pts = (np.array(pontos, dtype=np.float32) * escala_preview).astype(np.int32)
                cv2.polylines(tela, [pts], isClosed=(len(pontos) == 4),
                              color=(0, 255, 0), thickness=2)

            cv2.imshow(JANELA, tela)
            tecla = cv2.waitKey(20) & 0xFF

            if tecla in (ord("r"), ord("R")):
                pontos.clear()
                print("Selecao reiniciada.")

            elif tecla in (ord("q"), ord("Q"), 27):
                print("Saindo sem salvar.")
                return 0

            elif tecla in (ord("c"), ord("C")):
                if len(pontos) < 4:
                    print(f"[AVISO] Faltam {4 - len(pontos)} ponto(s).")
                    continue

                print("\nDimensoes reais da area marcada no chao:")
                largura_m = perguntar_dimensao("Largura (TL -> TR)", LARGURA_DEFAULT)
                altura_m = perguntar_dimensao("Altura  (TL -> BL)", ALTURA_DEFAULT)

                area = AreaReferencia(
                    cantos_px=pontos,
                    largura_m=largura_m,
                    altura_m=altura_m,
                    px_por_metro=cfg["grade"]["px_por_metro"],
                    # a resolucao REAL negociada, nao a pedida no config
                    resolucao_frame=(cam.largura, cam.altura),
                )

                # Preview do warp: se a area sair torta, da para ver agora e repetir
                # em vez de descobrir so no mapa final.
                topdown = area.aplicar(cam.ler())
                cv2.imshow("Preview top-down - ENTER confirma, R refaz", topdown)
                print("\n  Confira a vista top-down: deve ficar reta, sem trapezio.")
                print("  ENTER = confirmar e salvar   |   R = refazer")

                while True:
                    k = cv2.waitKey(0) & 0xFF
                    if k in (13, 10):  # ENTER
                        break
                    if k in (ord("r"), ord("R")):
                        area = None
                        pontos.clear()
                        cv2.destroyWindow("Preview top-down - ENTER confirma, R refaz")
                        print("Refazendo selecao.\n")
                        break

                if area is not None:
                    break
    finally:
        cam.parar()
        cv2.destroyAllWindows()

    if area is None:
        return 0

    caminho = cfg["arquivos"]["calibracao"]
    area.salvar(caminho)

    celula_px = cfg["grade"]["px_por_metro"] * cfg["grade"]["celula_cm"] / 100.0
    n_col = int(area.largura_px // celula_px)
    n_lin = int(area.altura_px // celula_px)

    print("\n" + "=" * 62)
    print(f"Calibracao salva em: {caminho}")
    print(f"  Area real .......: {area.largura_m:.2f} m x {area.altura_m:.2f} m")
    print(f"  Vista top-down ..: {area.largura_px} x {area.altura_px} px "
          f"({area.px_por_metro:.0f} px/m)")
    print(f"  Grade do mapa 2D : {n_lin} x {n_col} celulas de "
          f"{cfg['grade']['celula_cm']:.0f} cm ({celula_px:.0f} px cada)")
    print("\nProximo passo: deixe a area VAZIA e rode  python capturar_base.py")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
