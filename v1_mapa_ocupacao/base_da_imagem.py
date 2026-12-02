#!/usr/bin/env python3
"""
ALTERNATIVA AOS PASSOS 1 e 2 - Calibracao e base a partir de uma foto.

Usa uma foto do chao vazio (frame inteiro da camera) em que a area de referencia
ja esta marcada com uma LINHA VERMELHA. Nao precisa de camera nem de cliques:

  1. a linha vermelha e segmentada em HSV e os 4 lados sao ajustados por retas;
     os cantos sao as intersecoes das retas (funciona mesmo com um canto cortado
     pela borda da foto);
  2. a linha e apagada por inpainting -- senao ela viraria uma moldura vermelha
     na base, que nunca aparece no video ao vivo, e acenderia celulas falsas nas
     bordas do mapa;
  3. a foto limpa e retificada para a vista top-down.

Gera dados/calibracao.json e dados/base_topdown.png (os mesmos arquivos dos
passos 1 e 2), mais dados/base_preview.png para conferencia.

Uso:
  python base_da_imagem.py                       # usa dados/base_camera.png
  python base_da_imagem.py foto.png --largura 1.2 --altura 1.2
"""

import argparse
import logging
import os
import sys

import cv2
import numpy as np
import yaml

from core.roi import AreaReferencia, ordenar_cantos

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("base_da_imagem")

FOTO_DEFAULT = "dados/base_camera.png"


def mascara_vermelha(img):
    """Pixels da linha vermelha desenhada (saturada), em HSV."""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    # O vermelho da a volta no matiz: fica perto de 0 e perto de 180
    m1 = cv2.inRange(hsv, (0, 120, 80), (10, 255, 255))
    m2 = cv2.inRange(hsv, (170, 120, 80), (180, 255, 255))
    return cv2.bitwise_or(m1, m2)


def _intersecao(l1, l2):
    """Intersecao de duas retas no formato (vx, vy, x0, y0) do cv2.fitLine."""
    vx1, vy1, x1, y1 = l1
    vx2, vy2, x2, y2 = l2
    A = np.array([[vx1, -vx2], [vy1, -vy2]], dtype=np.float64)
    b = np.array([x2 - x1, y2 - y1], dtype=np.float64)
    t, _ = np.linalg.solve(A, b)
    return x1 + t * vx1, y1 + t * vy1


def detectar_cantos(mascara):
    """4 cantos do quadrilatero vermelho, ordenados TL, TR, BR, BL."""
    contornos, _ = cv2.findContours(mascara, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not contornos:
        raise ValueError("nenhuma linha vermelha encontrada na foto")
    casco = cv2.convexHull(max(contornos, key=cv2.contourArea))

    # Aproximacao grosseira: aumenta a tolerancia ate sobrarem 4 vertices
    perimetro = cv2.arcLength(casco, True)
    aprox = None
    for fator in np.linspace(0.01, 0.1, 40):
        aprox = cv2.approxPolyDP(casco, fator * perimetro, True)
        if len(aprox) <= 4:
            break
    if aprox is None or len(aprox) != 4:
        raise ValueError("a linha vermelha nao forma um quadrilatero")
    cantos = ordenar_cantos(aprox.reshape(4, 2))

    # Refinamento: cada pixel vermelho vai para o lado mais proximo, cada lado
    # vira uma reta ajustada, e os cantos sao as intersecoes das retas vizinhas
    ys, xs = np.nonzero(mascara)
    pts = np.stack([xs, ys], axis=1).astype(np.float32)
    distancias = []
    for i in range(4):
        a, b = cantos[i], cantos[(i + 1) % 4]
        ab = b - a
        t = np.clip(((pts - a) @ ab) / (ab @ ab), 0.0, 1.0)
        proj = a + t[:, None] * ab
        distancias.append(np.linalg.norm(pts - proj, axis=1))
    distancias = np.stack(distancias, axis=1)
    lado = np.argmin(distancias, axis=1)
    perto = distancias.min(axis=1) < 15.0  # ignora vermelho solto longe da linha

    retas = []
    for i in range(4):
        sel = pts[(lado == i) & perto]
        if len(sel) < 20:
            raise ValueError(f"lado {i + 1} do quadrilatero tem poucos pixels vermelhos")
        retas.append(cv2.fitLine(sel, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel())

    # Canto i fica entre o lado i-1 (que chega nele) e o lado i (que sai dele)
    refinados = [_intersecao(retas[(i - 1) % 4], retas[i]) for i in range(4)]
    return ordenar_cantos(refinados)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("foto", nargs="?", default=FOTO_DEFAULT,
                        help=f"foto do chao vazio com a area em vermelho (default {FOTO_DEFAULT})")
    parser.add_argument("--largura", type=float, default=1.20, help="largura real da area em m")
    parser.add_argument("--altura", type=float, default=1.20, help="altura real da area em m")
    args = parser.parse_args()

    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    foto = cv2.imread(args.foto)
    if foto is None:
        print(f"\nERRO: nao foi possivel abrir '{args.foto}'.")
        return 1

    # Os cantos precisam estar na resolucao em que a camera vai rodar
    res_cam = (int(cfg["camera"]["largura"]), int(cfg["camera"]["altura"]))
    if (foto.shape[1], foto.shape[0]) != res_cam:
        log.info("Foto em %dx%d; redimensionando para %dx%d (resolucao da camera).",
                 foto.shape[1], foto.shape[0], *res_cam)
        foto = cv2.resize(foto, res_cam, interpolation=cv2.INTER_AREA)

    vermelho = mascara_vermelha(foto)
    try:
        cantos = detectar_cantos(vermelho)
    except ValueError as e:
        print(f"\nERRO: {e}.")
        return 1

    # Apaga a linha: dilata a mascara para pegar tambem a borda antisserrilhada
    apagar = cv2.dilate(vermelho, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
    limpa = cv2.inpaint(foto, apagar, 7, cv2.INPAINT_TELEA)

    area = AreaReferencia(cantos, args.largura, args.altura,
                          cfg["grade"]["px_por_metro"], resolucao_frame=res_cam)
    base = area.aplicar(limpa)

    area.salvar(cfg["arquivos"]["calibracao"])
    caminho_base = cfg["arquivos"]["base"]
    os.makedirs(os.path.dirname(os.path.abspath(caminho_base)), exist_ok=True)
    cv2.imwrite(caminho_base, base)

    # Conferencia: cantos detectados sobre a foto limpa + base top-down
    marcada = area.desenhar_contorno(limpa, cor=(0, 255, 0))
    alt = 540
    preview = np.hstack([
        cv2.resize(marcada, (int(marcada.shape[1] * alt / marcada.shape[0]), alt)),
        cv2.resize(base, (alt, alt), interpolation=cv2.INTER_NEAREST),
    ])
    caminho_preview = os.path.join(os.path.dirname(caminho_base), "base_preview.png")
    cv2.imwrite(caminho_preview, preview)

    print("\n" + "=" * 62)
    print("Cantos detectados (TL, TR, BR, BL):")
    for nome, (x, y) in zip(["TL", "TR", "BR", "BL"], cantos):
        print(f"  {nome}: ({x:7.1f}, {y:7.1f})")
    print(f"\nCalibracao salva em: {cfg['arquivos']['calibracao']}")
    print(f"Base salva em .....: {caminho_base}  ({base.shape[1]}x{base.shape[0]} px)")
    print(f"Preview ...........: {caminho_preview}")
    print("\nA camera precisa estar EXATAMENTE na mesma posicao da foto.")
    print("Proximo passo:  python mapa2d.py")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
