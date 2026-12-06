#!/usr/bin/env python3
"""
Refaz a calibracao da area sozinho, pelas linhas do rejunte do piso.

Para quando a camera saiu um pouco do lugar (o mapa2d avisa "a camera saiu X cm
da posicao da base"). Em vez de clicar os cantos de novo, o script:

  1. acha as linhas do rejunte na imagem (realce de linha escura + Hough);
  2. usa a calibracao ATUAL para prever onde cada linha conhecida deveria estar
     e fica com a linha detectada mais proxima (a camera pode ter andado ate
     ~meio piso);
  3. calcula os cruzamentos e a homografia do piso, e dela os 4 cantos da area.

Funciona com objetos na area (eles so escondem trechos das linhas). A base
(dados/base_topdown.png) NAO e refeita: depois rode capturar_base.py com a area
vazia, ou tecle B no mapa2d.

Geometria do piso (cm), medida no local: area de 133,5 x 83 cm, da parede da
varanda ate a 2a linha horizontal do rejunte, 3 pisos de 44,5 cm de largura; a
fileira junto a parede e de pisos cortados (38,5 cm).

Uso:  python recalibrar_pelo_rejunte.py          (mostra o resultado e pede ENTER)
      python recalibrar_pelo_rejunte.py --sim    (salva sem perguntar)
"""

import logging
import sys

import cv2
import numpy as np
import yaml

from core.camera import Camera
from core.roi import AreaReferencia

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

LARGURA_CM, ALTURA_CM = 133.5, 83.0
REJUNTE_X_CM = (0.0, 44.5, 89.0, 133.5)   # linhas verticais do rejunte (a partir da esquerda)
REJUNTE_Y_CM = (38.5, 83.0)               # linhas horizontais (a partir da parede)
DIST_MAX_PX = 140                         # (nao usado na busca em familia; mantido por compatibilidade)
DESLOC_MAX_PX = 220                       # deslocamento COMUM aceito das linhas (piso ~300 px)
DIST_MAX_FAMILIA_PX = 35                  # cada linha, depois de tirar o deslocamento comum


def detectar_linhas(frame):
    """Linhas retas do rejunte: [(ponto, direcao), ...] verticais e horizontais."""
    cinza = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    # Contraste local antes do realce: sob a luz amarela da lampada o rejunte fica
    # tao apagado que sem isto saiam 2 linhas verticais e 4 horizontais (precisa
    # de 4 e 2 inteiras); com o CLAHE, 24 e 36 segmentos. De dia tambem melhora.
    cinza = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(cinza)
    realce = cv2.morphologyEx(cinza, cv2.MORPH_BLACKHAT,
                              cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15)))
    _, mascara = cv2.threshold(realce, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    segs = cv2.HoughLinesP(mascara, 1, np.pi / 720, 200, minLineLength=250, maxLineGap=25)
    if segs is None:
        return [], []
    segs = segs.reshape(-1, 4).astype(float)

    def angulo(s):
        return np.degrees(np.arctan2(s[3] - s[1], s[2] - s[0])) % 180

    def agrupar(lista, posicao, tol=40):
        lista = sorted(lista, key=posicao)
        grupos = []
        for s in lista:
            if grupos and abs(posicao(s) - np.mean([posicao(g) for g in grupos[-1]])) < tol:
                grupos[-1].append(s)
            else:
                grupos.append([s])
        linhas = []
        for g in grupos:
            pts = [(x1 + t * (x2 - x1), y1 + t * (y2 - y1))
                   for x1, y1, x2, y2 in g for t in np.linspace(0, 1, 30)]
            vx, vy, x0, y0 = cv2.fitLine(np.float32(pts), cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
            linhas.append((np.array([x0, y0]), np.array([vx, vy])))
        return linhas

    h, w = cinza.shape
    pos_v = lambda s: s[0] + (h / 2 - s[1]) * (s[2] - s[0]) / (s[3] - s[1])
    pos_h = lambda s: s[1] + (w / 2 - s[0]) * (s[3] - s[1]) / (s[2] - s[0])
    verticais = agrupar([s for s in segs if 70 < angulo(s) < 110], pos_v)
    horizontais = agrupar([s for s in segs if angulo(s) < 20 or angulo(s) > 160], pos_h)
    return verticais, horizontais


def distancia(linha, ponto):
    p, d = linha
    v = np.asarray(ponto) - p
    return abs(v[0] * d[1] - v[1] * d[0]) / np.hypot(*d)


def cruzamento(a, b):
    (p, d), (q, e) = a, b
    t = np.linalg.solve(np.array([d, -e]).T, q - p)
    return p + t[0] * d


def cantos_pelo_rejunte(frame, antiga, verbose=False):
    """
    Cantos da area (px do frame) medidos pelas linhas do rejunte em `frame`.
    `antiga` (AreaReferencia, de preferencia ja com a correcao do alinhador)
    preve onde cada linha deve estar. Devolve (cantos (4,2) float32, erro max px,
    cruzamentos). Levanta RuntimeError se nao achar as linhas. Usado tambem pelo
    mapa2d, que recalibra sozinho quando a camera escorrega demais.
    """
    ppm = antiga.px_por_metro / 100.0   # px da vista top-down por cm

    def prever(x_cm, y_cm):
        """Onde o ponto (cm) caia na imagem pela calibracao antiga."""
        p = np.float32([[[x_cm * ppm * antiga.largura_px / (LARGURA_CM * ppm),
                          y_cm * ppm * antiga.altura_px / (ALTURA_CM * ppm)]]])
        return cv2.perspectiveTransform(p, antiga.M_inversa)[0, 0]

    verticais, horizontais = detectar_linhas(frame)
    if verbose:
        print(f"\nLinhas detectadas: {len(verticais)} verticais, {len(horizontais)} horizontais")

    def escolher(candidatas, pontos_previstos, nome):
        melhor = min(candidatas, key=lambda l: sum(distancia(l, p) for p in pontos_previstos),
                     default=None)
        if melhor is None:
            raise RuntimeError(f"nenhuma linha candidata para {nome}")
        d = max(distancia(melhor, p) for p in pontos_previstos)
        if d > DIST_MAX_PX:
            raise RuntimeError(f"{nome}: a linha mais proxima esta a {d:.0f} px do previsto "
                               f"(camera andou demais? use calibrar_area.py)")
        if verbose:
            print(f"  {nome}: deslocou {d:.0f} px")
        return melhor

    def escolher_familia(candidatas, previstas, nomes):
        """
        Escolhe as linhas da familia (todas verticais ou todas horizontais) JUNTAS:
        o conjunto de candidatas com o espacamento certo dos pisos, admitindo um
        deslocamento comum grande (a camera escorregou). Cada linha prevista k e
        resumida pela posicao com sinal, ao longo da normal, no meio dela; cada
        candidata, pela posicao onde cruza essa mesma normal. Testa cada par
        (prevista, candidata) como ancora do deslocamento e fica com o menor erro
        total. Escolher linha a linha so funcionava ate ~90-140 px de deslocamento.
        """
        if not candidatas:
            raise RuntimeError(f"nenhuma linha candidata para {nomes[0]}")
        meios, normais = [], []
        for pts in previstas:
            a, b = np.asarray(pts[0], float), np.asarray(pts[-1], float)
            d = (b - a) / np.linalg.norm(b - a)
            meios.append((a + b) / 2)
            normais.append(np.array([-d[1], d[0]]))

        def posicao(linha, k):
            # onde a candidata cruza a normal da prevista k (com sinal, a partir do meio)
            p, d = linha
            n, m = normais[k], meios[k]
            den = d[0] * n[1] - d[1] * n[0]
            if abs(den) < 1e-6:
                return np.inf
            t = ((m[0] - p[0]) * n[1] - (m[1] - p[1]) * n[0]) / den
            return float(np.dot(p + t * d - m, n))

        pos = np.array([[posicao(c, k) for c in candidatas] for k in range(len(previstas))])
        melhor = None
        for k0 in range(len(previstas)):
            for j0 in range(len(candidatas)):
                delta = pos[k0, j0]
                if not np.isfinite(delta) or abs(delta) > DESLOC_MAX_PX:
                    continue
                resid = np.abs(pos - delta)                 # (linhas previstas, candidatas)
                escolha = resid.argmin(axis=1)
                erro = resid[np.arange(len(previstas)), escolha]
                if erro.max() > DIST_MAX_FAMILIA_PX or len(set(escolha)) < len(previstas):
                    continue
                if melhor is None or erro.sum() < melhor[0]:
                    melhor = (erro.sum(), delta, escolha, erro)
        if melhor is None:
            raise RuntimeError(f"{nomes[0]}...: nenhum conjunto de linhas com o espacamento dos "
                               f"pisos a menos de {DESLOC_MAX_PX} px do previsto "
                               f"(camera andou demais? use calibrar_area.py)")
        _, delta, escolha, erro = melhor
        if verbose:
            for nome, j, e in zip(nomes, escolha, erro):
                print(f"  {nome}: deslocou {delta:.0f} px (+-{e:.0f})")
        return [candidatas[j] for j in escolha]

    vs = escolher_familia(verticais, [[prever(x, y) for y in REJUNTE_Y_CM] for x in REJUNTE_X_CM],
                          [f"vertical {x:g} cm" for x in REJUNTE_X_CM])
    hs = escolher_familia(horizontais, [[prever(x, y) for x in REJUNTE_X_CM] for y in REJUNTE_Y_CM],
                          [f"horizontal {y:g} cm" for y in REJUNTE_Y_CM])
    metrico, imagem = [], []
    for x, v in zip(REJUNTE_X_CM, vs):
        for y, h in zip(REJUNTE_Y_CM, hs):
            metrico.append((x, y))
            imagem.append(cruzamento(v, h))
    H, _ = cv2.findHomography(np.float32(metrico), np.float32(imagem))
    if H is None:
        raise RuntimeError("homografia do rejunte falhou")
    erro = float(np.abs(cv2.perspectiveTransform(np.float32(metrico)[None], H)[0]
                        - np.float32(imagem)).max())
    cantos = cv2.perspectiveTransform(
        np.float32([[0, 0], [LARGURA_CM, 0], [LARGURA_CM, ALTURA_CM], [0, ALTURA_CM]])[None], H)[0]
    return cantos.astype(np.float32), erro, imagem


def main():
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    caminho = cfg["arquivos"]["calibracao"]
    antiga = AreaReferencia.carregar(caminho)
    ppm = antiga.px_por_metro / 100.0   # px da vista top-down por cm

    cam = Camera(indice=cfg["camera"]["indice"], largura=cfg["camera"]["largura"],
                 altura=cfg["camera"]["altura"], fps=cfg["camera"]["fps"],
                 travar_imagem=cfg["camera"].get("travar_imagem", False),
        arquivo_ajustes=cfg["arquivos"].get("ajustes_camera"))
    if not cam.iniciar():
        print("ERRO: nao foi possivel abrir a camera.")
        return 1
    try:
        quadros = cam.ler_varios(15)
        resolucao = (cam.largura, cam.altura)
    finally:
        cam.parar()
    frame = np.median(np.stack(quadros), axis=0).astype(np.uint8)

    try:
        cantos, erro, imagem = cantos_pelo_rejunte(frame, antiga, verbose=True)
    except RuntimeError as e:
        print(f"\nERRO: {e}")
        return 1
    desloc = np.linalg.norm(cantos - antiga.cantos_px, axis=1)
    print(f"  ajuste da grade: erro max {erro:.1f} px")
    print(f"  cantos andaram {desloc.min():.0f} a {desloc.max():.0f} px na imagem")

    nova = AreaReferencia(cantos.tolist(), LARGURA_CM / 100, ALTURA_CM / 100,
                          cfg["grade"]["px_por_metro"], resolucao_frame=resolucao)

    vista = frame.copy()
    for p in imagem:
        cv2.circle(vista, tuple(np.int32(p)), 9, (0, 255, 255), -1)
    cv2.polylines(vista, [np.int32(cantos)], True, (0, 255, 0), 4)
    topdown = nova.aplicar(frame)
    for x in REJUNTE_X_CM[1:-1]:
        cv2.line(topdown, (int(x * ppm), 0), (int(x * ppm), topdown.shape[0]), (0, 0, 255), 1)
    for y in REJUNTE_Y_CM[:-1]:
        cv2.line(topdown, (0, int(y * ppm)), (topdown.shape[1], int(y * ppm)), (0, 0, 255), 1)
    cv2.imwrite("dados/recalibracao_preview.png", cv2.resize(vista, None, fx=0.5, fy=0.5))
    cv2.imwrite("dados/recalibracao_topdown.png", topdown)
    print("  conferencia: dados/recalibracao_preview.png e dados/recalibracao_topdown.png "
          "(rejunte sobre as guias vermelhas)")

    if "--sim" not in sys.argv:
        cv2.imshow("Nova area (verde) - ENTER salva, Q cancela",
                   cv2.resize(vista, None, fx=0.5, fy=0.5))
        cv2.imshow("Vista de cima: rejunte sobre as guias vermelhas", topdown)
        while True:
            k = cv2.waitKey(0) & 0xFF
            if k in (13, 10):
                break
            if k in (ord("q"), ord("Q"), 27):
                print("Cancelado: calibracao antiga mantida.")
                return 0
        cv2.destroyAllWindows()

    nova.salvar(caminho)
    print(f"\nCalibracao salva em {caminho}.")
    print("Proximo passo: area VAZIA e  python capturar_base.py  (ou tecle B no mapa2d).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
