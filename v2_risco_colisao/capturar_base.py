#!/usr/bin/env python3
"""
PASSO 2 - Captura da imagem base (chao vazio).

Deixe a area de referencia COMPLETAMENTE VAZIA e rode este script. Ele coleta
varios frames e guarda a MEDIANA por pixel da vista top-down.

A mediana (e nao a media) e o que torna a referencia confiavel: ela ignora o ruido
do sensor e descarta qualquer objeto que atravesse a cena durante a captura, desde
que nao fique parado na maior parte dos frames.

Salva em dados/base_topdown.png.
"""

import logging
import os
import sys

import cv2
import numpy as np
import yaml

from core.camera import Camera
from core.roi import AreaReferencia

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("capturar_base")

N_FRAMES = 30
INTERVALO = 0.06  # s entre capturas: espalha a coleta por ~2 s


# Movimento durante a captura, medido nesta camera sobre 45 frames:
#   piso parado ............. desvio da mediana de no maximo 5 niveis de cinza
#   pe apoiado na borda ..... ate 99 niveis; 196 px fora em mais de 20% dos frames
#   alguem so atravessando .. no maximo 11% dos frames em cada pixel
#   alguem parado 1/3 do tempo  5326 px acima de 20%
# Quem so atravessa nao suja a base (a mediana descarta), entao nao deve alarmar.
LIMIAR_MOVIMENTO = 10.0
FRACAO_FRAMES_MOVIMENTO = 0.20
AREA_MINIMA_MOVIMENTO_CM2 = 4.0


def avaliar_captura(amostras, mediana, px_por_metro):
    """
    Algo se mexeu dentro da area enquanto a base era capturada?

    A mediana descarta quem so passa pela cena, mas NAO quem fica quase parado --
    um pe apoiado na borda, uma pessoa em pe conversando. Esse objeto entra na base
    e vira um fantasma: quando ele sai, o chao "aparece" e acende celulas, e
    enquanto ele se mexe um pouco, so o contorno dele pisca no mapa. Foi o que
    aconteceu com a base capturada com alguem sentado com o pe dentro da area.

    Nao pega objeto totalmente imovel (para a camera ele e chao); pega o que se
    mexe, que na pratica e quase sempre gente.
    """
    cinza = np.stack([cv2.GaussianBlur(cv2.cvtColor(a, cv2.COLOR_BGR2GRAY), (3, 3), 0)
                      for a in amostras]).astype(np.float32)
    ref = cv2.GaussianBlur(cv2.cvtColor(mediana, cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32)
    fora = (np.abs(cinza - ref) > LIMIAR_MOVIMENTO).mean(axis=0) > FRACAO_FRAMES_MOVIMENTO

    mascara = fora.astype(np.uint8) * 255
    px_por_cm = px_por_metro / 100.0
    # Dilatar, NAO abrir: um pe quase parado so treme pelo contorno, e os
    # pixels instaveis formam um anel fino que uma abertura apagaria. Abrir
    # tambem e desnecessario -- no piso parado nenhum pixel passou do limiar.
    raio = max(1, int(round(1.0 * px_por_cm)))
    mascara = cv2.dilate(mascara, cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (2 * raio + 1, 2 * raio + 1)))
    area_min_px = AREA_MINIMA_MOVIMENTO_CM2 * px_por_cm ** 2

    n, rot, st, _ = cv2.connectedComponentsWithStats(mascara, connectivity=8)
    regioes = []
    limpa = np.zeros_like(mascara)
    for i in range(1, n):
        if st[i, cv2.CC_STAT_AREA] < area_min_px:
            continue
        limpa[rot == i] = 255
        x, y, w, h, a = st[i]
        regioes.append({"x_cm": x / px_por_cm, "y_cm": y / px_por_cm,
                        "largura_cm": w / px_por_cm, "altura_cm": h / px_por_cm,
                        "area_cm2": a / px_por_cm ** 2})

    return {"ok": not regioes, "regioes": regioes, "mascara": limpa,
            "frames": len(amostras)}


def descrever_movimento(rel):
    linhas = [f"Algo se mexeu DENTRO da area durante a captura ({len(rel['regioes'])} regiao(oes)):"]
    for r in sorted(rel["regioes"], key=lambda r: -r["area_cm2"])[:5]:
        linhas.append(f"  - {r['area_cm2']:.0f} cm2 perto de x={r['x_cm']:.0f} cm, y={r['y_cm']:.0f} cm "
                      f"(origem no canto 1 da area)")
    linhas.append("Alguem ficou parado ou apoiado ali (um pe, uma perna, uma pessoa")
    linhas.append("conversando). A base provavelmente guardou isso, e vai aparecer como")
    linhas.append("fantasma quando sair. Tire as pessoas da area e recapture.")
    return "\n".join(linhas)


def capturar_base_com_relatorio(cam, area, n_frames=N_FRAMES, intervalo=INTERVALO, verbose=True):
    """Coleta n_frames DISTINTOS e devolve (mediana por pixel, relatorio de movimento)."""
    amostras = []
    for i, frame in enumerate(cam.ler_varios(n_frames, intervalo), start=1):
        amostras.append(area.aplicar(frame))
        if verbose:
            print(f"  frame {i}/{n_frames}", end="\r", flush=True)
    if verbose:
        print()
    base = np.median(np.stack(amostras, axis=0), axis=0).astype(np.uint8)
    return base, avaliar_captura(amostras, base, area.px_por_metro)


def capturar_base(cam, area, n_frames=N_FRAMES, intervalo=INTERVALO, verbose=True):
    """Como capturar_base_com_relatorio, mas so devolve a base (avisa no log)."""
    base, rel = capturar_base_com_relatorio(cam, area, n_frames, intervalo, verbose)
    if not rel["ok"]:
        log.warning(descrever_movimento(rel))
    return base


def main():
    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    try:
        area = AreaReferencia.carregar(cfg["arquivos"]["calibracao"])
    except FileNotFoundError as e:
        print(f"\nERRO: {e}")
        return 1

    cam = Camera(
        indice=cfg["camera"]["indice"],
        largura=cfg["camera"]["largura"],
        altura=cfg["camera"]["altura"],
        fps=cfg["camera"]["fps"],
        fps_minimo=cfg["camera"].get("fps_minimo", 0),
        travar_imagem=cfg["camera"].get("travar_imagem", False),
        arquivo_ajustes=cfg["arquivos"].get("ajustes_camera"), novo_travamento=True,
    )
    if not cam.iniciar():
        print("\nERRO: nao foi possivel abrir a camera.")
        return 1

    # O objeto vigiado na area viraria "chao" na base: recusa a captura se o
    # marcador estiver a vista (so no modo qrcode, que e quando ha marcador).
    localizador = None
    if str(cfg.get("colisao", {}).get("modo", "qrcode")).lower() == "qrcode":
        from core.qrcode_alvo import LocalizadorQR
        mk = cfg.get("marcador", {})
        localizador = LocalizadorQR(area, **{k: mk[k] for k in
                                             ("tipo", "texto", "aruco_id", "aruco_dicionario") if k in mk})

    print("\n" + "=" * 62)
    print("CAPTURA DA IMAGEM BASE")
    print("Deixe a area de referencia TOTALMENTE VAZIA.")
    print("Tecle ESPACO para capturar  |  Q para sair")
    print("=" * 62 + "\n")

    base = None
    try:
        while True:
            frame = cam.ler()
            if frame is None:
                continue

            preview = np.hstack([
                cv2.resize(area.desenhar_contorno(frame), (480, 270)),
                cv2.resize(area.aplicar(frame), (270, 270)),
            ])
            cv2.putText(preview, "ESPACO = capturar base | Q = sair", (8, 20),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
            cv2.imshow("Captura da base - area deve estar VAZIA", preview)

            tecla = cv2.waitKey(20) & 0xFF
            if tecla in (ord("q"), ord("Q"), 27):
                print("Saindo sem salvar.")
                return 0
            if tecla == 32 and localizador is not None and localizador.marcador_na_area(frame):
                print("O marcador do objeto vigiado esta na area: tire-o (e tudo mais) "
                      "e tecle ESPACO de novo.")
                continue
            if tecla == 32:  # ESPACO
                # A base tem de nascer na geometria CERTA do piso: se a camera
                # escorregou desde a calibracao, a base sai deslocada e nada
                # depois bate com ela (aconteceu: 11,8 cm). Recalibra antes.
                try:
                    from recalibrar_pelo_rejunte import cantos_pelo_rejunte
                    cantos, erro, _ = cantos_pelo_rejunte(frame, area)
                    if erro > 10.0:
                        raise RuntimeError(f"ajuste da grade ruim ({erro:.1f} px)")
                    desloc = float(np.linalg.norm(cantos - area.cantos_px, axis=1).max())
                    area.recalibrar(cantos)
                    area.salvar(cfg["arquivos"]["calibracao"])
                    print(f"Calibracao conferida pelo rejunte (cantos andaram ate {desloc:.0f} px, "
                          f"erro {erro:.1f} px) e salva.")
                except Exception as e:
                    print(f"AVISO: nao deu para conferir a calibracao pelo rejunte ({e}). "
                          f"Capturando com a calibracao atual.")
                print(f"Coletando {N_FRAMES} frames distintos para a mediana...")
                base, relatorio = capturar_base_com_relatorio(cam, area)
                break
    finally:
        cam.parar()
        cv2.destroyAllWindows()

    if base is None:
        return 0

    caminho = cfg["arquivos"]["base"]
    os.makedirs(os.path.dirname(os.path.abspath(caminho)), exist_ok=True)
    if os.path.exists(caminho):
        # Uma base ruim nao pode apagar a boa sem volta
        anterior = os.path.join(os.path.dirname(caminho), "base_topdown_anterior.png")
        os.replace(caminho, anterior)
        print(f"Base anterior guardada em: {anterior}")
    cv2.imwrite(caminho, base)

    if not relatorio["ok"]:
        print("\n" + "!" * 62)
        print(descrever_movimento(relatorio))
        print("!" * 62)
        destaque = base.copy()
        destaque[relatorio["mascara"] > 0] = (0, 0, 255)
        base = np.hstack([base, destaque])

    print("\n" + "=" * 62)
    print(f"Base salva em: {caminho}  ({base.shape[1]}x{base.shape[0]} px)")
    print("\nProximo passo:  python mapa2d.py")
    print("=" * 62)

    titulo = ("Base capturada - EM VERMELHO o que se mexeu durante a captura"
              if not relatorio["ok"] else "Base capturada (chao vazio) - tecle algo para fechar")
    cv2.imshow(titulo, base)
    cv2.waitKey(0)
    cv2.destroyAllWindows()
    return 0


if __name__ == "__main__":
    sys.exit(main())
