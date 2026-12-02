#!/usr/bin/env python3
"""
PASSO 3 - Mapa 2D de ocupacao em tempo real.

Ciclo: captura -> retificacao top-down -> diferenca contra a base -> grade de celulas.

Teclas:
  Q / ESC  sair
  B        recapturar a base ao vivo (area precisa estar vazia)
  G        liga/desliga as linhas da grade
  M        alterna entre mascara limpa e mascara crua (diagnostico de limiar)
  + / -    ajusta o limiar de cor (menos/mais sensivel)
  S        salva screenshot do painel e a matriz de ocupacao em CSV
"""

import logging
import os
import sys
import threading
import time
from datetime import datetime

import cv2
import numpy as np
import yaml

from capturar_base import capturar_base
from core.camera import Camera, na_bateria
from core.ocupacao import DetectorOcupacao, conferir_base
from core.render import desenhar_formas, desenhar_mapa, montar_painel
from core.roi import AreaReferencia

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("mapa2d")


def ativar_dpi():
    """
    Janela em pixels REAIS. Sem isto, num Windows com escala de 125% o OpenCV
    desenha num espaco de 1536 px e o painel de 1964 px saia da tela: o mapa 2D
    (painel 3) ficava inteiro do lado de fora.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # por monitor
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def area_util_da_tela():
    """(largura, altura) livres na tela, sem a barra de tarefas. None se nao der."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)  # SPI_GETWORKAREA
        return r.right - r.left, r.bottom - r.top
    except Exception:
        return None


def escala_para_caber(painel, escala_cfg, tela):
    """Escala fixa do config, ou (0 / auto) a maior que faz o painel caber na tela."""
    if escala_cfg and escala_cfg > 0:
        return float(escala_cfg)
    if tela is None:
        return 1.0
    largura, altura = tela
    # folga para a borda e a barra de titulo da janela
    return min(1.0, (largura - 20) / painel.shape[1], (altura - 50) / painel.shape[0])


def salvar_saida(pasta, painel, resultado):
    os.makedirs(pasta, exist_ok=True)
    carimbo = datetime.now().strftime("%Y%m%d_%H%M%S")

    caminho_png = os.path.join(pasta, f"painel_{carimbo}.png")
    caminho_csv = os.path.join(pasta, f"ocupacao_{carimbo}.csv")

    cv2.imwrite(caminho_png, painel)
    np.savetxt(caminho_csv, resultado.matriz, fmt="%d", delimiter=",")
    return caminho_png, caminho_csv


class Processador(threading.Thread):
    """
    Deteccao numa thread propria; a tela desenha o ultimo resultado pronto.

    Em serie, desenhar (~15 ms) somava com detectar (~35 ms) e o mapa andava a
    ~18 quadros por segundo com a camera entregando 30. Em paralelo vale o mais
    lento dos dois. Da para paralelizar de verdade em Python aqui porque o numpy e
    o OpenCV soltam o GIL nas operacoes pesadas.

    So esta thread mexe no detector (inclusive a recaptura de base pela tecla B),
    para nao haver duas threads alterando o mesmo estado.
    """

    def __init__(self, cam, area, detector, caminho_base):
        super().__init__(name="Deteccao", daemon=True)
        self.cam, self.area, self.detector = cam, area, detector
        self.caminho_base = caminho_base
        self._lock = threading.Lock()
        self._pronto = None
        self._seq = 0
        self.rodando = True
        self.pedir_base = False
        self.erro = None

    def run(self):
        numero = -1
        try:
            while self.rodando:
                if self.pedir_base:
                    self.pedir_base = False
                    print("Recapturando a base (deixe a area vazia)...")
                    self.detector.atualizar_base(capturar_base(self.cam, self.area, verbose=False))
                    cv2.imwrite(self.caminho_base, self.detector.base)
                    print(f"Base atualizada e salva em {self.caminho_base}.")

                # So quadro NOVO: a deteccao anda no ritmo da camera
                frame, novo = self.cam.ler_novo(numero, timeout=0.5)
                if frame is None:
                    continue
                numero = novo

                t0 = time.perf_counter()
                topdown = self.area.aplicar(frame)
                resultado = self.detector.detectar(topdown)
                ms = (time.perf_counter() - t0) * 1000

                with self._lock:
                    self._seq += 1
                    self._pronto = (self._seq, numero, frame, topdown, resultado, ms)
        except Exception as e:  # nao deixa a thread morrer calada
            self.erro = e
            log.exception("Falha na thread de deteccao")
            self.rodando = False

    def ultimo(self):
        with self._lock:
            return self._pronto


def main():
    # Medido: nas imagens 480x480 do detector, as 16 threads padrao do OpenCV
    # custam mais coordenando do que ganham (52 ms por quadro contra 36-37 com 1-4
    # threads) e ainda disputam CPU com a decodificacao do MJPG 1080p.
    cv2.setNumThreads(2)

    with open("config.yaml", "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    # 1. Calibracao e base -------------------------------------------------
    try:
        area = AreaReferencia.carregar(cfg["arquivos"]["calibracao"])
    except FileNotFoundError as e:
        print(f"\nERRO: {e}")
        return 1

    caminho_base = cfg["arquivos"]["base"]
    base = cv2.imread(caminho_base)
    if base is None:
        print(f"\nERRO: base nao encontrada em '{caminho_base}'.")
        print("Rode primeiro: python capturar_base.py  (ou python base_da_imagem.py)")
        return 1

    if base.shape[:2] != (area.altura_px, area.largura_px):
        print("\nERRO: a base foi capturada com outra calibracao "
              f"(base {base.shape[1]}x{base.shape[0]} vs area "
              f"{area.largura_px}x{area.altura_px}).")
        print("Recapture a base: python capturar_base.py")
        return 1

    # 2. Detector ----------------------------------------------------------
    d = cfg["deteccao"]
    detector = DetectorOcupacao(
        base_topdown=base,
        px_por_metro=area.px_por_metro,
        celula_cm=cfg["grade"]["celula_cm"],
        fracao_minima=cfg["grade"]["fracao_minima"],
        limiar_cor=d["limiar_cor"],
        limiar_lum=d["limiar_lum"],
        razao_sombra_min=d["razao_sombra_min"],
        razao_sombra_max=d["razao_sombra_max"],
        peso_gradiente=d["peso_gradiente"],
        limiar_gradiente=d["limiar_gradiente"],
        area_minima_cm2=d["area_minima_cm2"],
        desfoque=d["desfoque"],
        margem_seguranca_cm=d["margem_seguranca_cm"],
        histerese=cfg["estabilidade"]["histerese"],
        persistencia_frames=cfg["estabilidade"].get("persistencia_frames", 3),
        movimento_max_cm=cfg["estabilidade"].get("movimento_max_cm", 6.0),
        compensacao_local_cm=d.get("compensacao_local_cm", 30.0),
        limiar_fraco=d.get("limiar_fraco", 0.5),
        sombra_simetrica=d.get("sombra_simetrica", True),
        detectar_fantasmas=d.get("detectar_fantasmas", True),
    )

    # 3. Camera ------------------------------------------------------------
    cam = Camera(
        indice=cfg["camera"]["indice"],
        largura=cfg["camera"]["largura"],
        altura=cfg["camera"]["altura"],
        fps=cfg["camera"]["fps"],
        fps_minimo=cfg["camera"].get("fps_minimo", 0),
    )
    if not cam.iniciar():
        print("")
        print("ERRO: nao foi possivel abrir a camera.")
        print("Verifique se outro programa (app Camera do Windows, Teams, Zoom)")
        print("esta usando a camera, e rode 'python -m core.camera' para listar.")
        return 1

    # 3b. A camera voltou no mesmo modo da calibracao? ---------------------
    # Camera USB nem sempre entrega a resolucao pedida. Se os cantos foram medidos
    # num frame de outro tamanho, o warp recorta a regiao errada e o mapa fica
    # silenciosamente errado -- entao isso e verificado, nao assumido.
    serve, motivo = area.compativel_com(cam.largura, cam.altura)
    if not serve:
        print("")
        print("ERRO: a calibracao nao vale para esta camera.")
        print("  " + motivo)
        print("")
        print("Refaca a calibracao nesta resolucao:")
        print("  python calibrar_area.py      (ou python base_da_imagem.py)")
        cam.parar()
        return 1

    if area.resolucao_frame is None:
        log.warning("Calibracao sem resolucao registrada; assumindo %dx%d. "
                    "Se o mapa sair deslocado, refaca a calibracao.",
                    cam.largura, cam.altura)
    elif area.resolucao_frame != (cam.largura, cam.altura):
        log.warning("Camera em %dx%d, calibrada em %dx%d -- cantos reescalados.",
                    cam.largura, cam.altura, *area.resolucao_frame)
        area = area.redimensionar_para(cam.largura, cam.altura)

    # 3c. A base ainda corresponde ao que a camera ve? --------------------
    time.sleep(1.0)  # deixa a auto-exposicao assentar antes de medir
    _frame0 = cam.ler()
    if _frame0 is not None:
        _conf = conferir_base(base, area.aplicar(_frame0), area.px_por_metro)
        if _conf["ok"]:
            log.info("Base conferida: %s", _conf["mensagem"])
        else:
            print("")
            print("!" * 62)
            print("ATENCAO - " + _conf["mensagem"])
            print("Rode  python capturar_base.py  (area vazia) ou tecle B aqui.")
            print("!" * 62)
            print("")

    detector.retencao_frames = int(round(
        float(cfg["estabilidade"].get("retencao_s", 0.2)) * max(cam.fps_real or 0.0, 1.0)))
    detector.curar_fantasmas_frames = int(round(
        float(d.get("curar_fantasmas_s", 2.0)) * max(cam.fps_real or 0.0, 1.0)))

    n_lin = area.altura_px // detector.celula_px
    n_col = area.largura_px // detector.celula_px
    area_celula_m2 = (cfg["grade"]["celula_cm"] / 100.0) ** 2

    print("\n" + "=" * 62)
    print("MAPA 2D DE OCUPACAO - EM EXECUCAO")
    print(f"  Area ...: {area.largura_m:.2f} m x {area.altura_m:.2f} m")
    print(f"  Grade ..: {n_lin} x {n_col} celulas de {cfg['grade']['celula_cm']:.0f} cm")
    print("  Teclas .: Q sair | B nova base | V conferir base | G grade | M mascara | +/- | S")
    print("=" * 62 + "\n")

    estado = {"grade": True, "mascara": False}
    nome_janela = cfg["exibicao"]["nome_janela"]
    altura_painel = int(cfg["exibicao"]["altura_painel"])
    escala_cfg = cfg["exibicao"].get("escala_painel", 0)
    escala_cfg = 0.0 if str(escala_cfg).lower() == "auto" else float(escala_cfg)
    ativar_dpi()
    tela = area_util_da_tela()
    altura_render = None  # altura de cada vista ja na escala da tela (sem resize no fim)

    bateria = na_bateria()
    if bateria:
        log.warning("Notebook na BATERIA: o processamento fica ~2,5x mais lento. "
                    "Para tempo real, ligue na tomada.")

    proc = Processador(cam, area, detector, caminho_base)
    proc.start()

    # Tres taxas, nao uma. Ja escondeu, por horas, uma camera presa em 3 FPS atras
    # de um HUD que anunciava 26: o loop girava sobre o mesmo quadro repetido.
    fps = {"cam": float(cam.fps_real or 0.0), "det": 0.0, "tela": 0.0}
    visto, ultimo_num, t_ant = 0, None, time.time()
    t_relatorio, ms_det, ms_tela = time.time(), [], []
    painel, resultado, topdown = None, None, None

    def tratar_tecla(tecla):
        """Devolve False para sair."""
        if tecla in (ord("q"), ord("Q"), 27):
            return False
        if tecla in (ord("v"), ord("V")) and topdown is not None:
            c = conferir_base(detector.base, topdown, area.px_por_metro)
            print(("OK: " if c["ok"] else "ATENCAO: ") + c["mensagem"])
        elif tecla in (ord("b"), ord("B")):
            proc.pedir_base = True
        elif tecla in (ord("g"), ord("G")):
            estado["grade"] = not estado["grade"]
        elif tecla in (ord("m"), ord("M")):
            estado["mascara"] = not estado["mascara"]
        elif tecla in (ord("+"), ord("=")):
            detector.limiar_cor += 1.0
            print(f"limiar_cor = {detector.limiar_cor:.1f} (menos sensivel)")
        elif tecla in (ord("-"), ord("_")):
            detector.limiar_cor = max(1.0, detector.limiar_cor - 1.0)
            print(f"limiar_cor = {detector.limiar_cor:.1f} (mais sensivel)")
        elif tecla in (ord("s"), ord("S")) and painel is not None:
            png, csv_ = salvar_saida(cfg["arquivos"]["saidas"], painel, resultado)
            print(f"Salvo: {png}\n       {csv_}")
        return True

    try:
        while True:
            if proc.erro is not None:
                print(f"\nERRO na deteccao: {proc.erro}")
                break

            pronto = proc.ultimo()
            if pronto is None or pronto[0] == visto:
                # nada novo: so atende o teclado e a janela
                if not tratar_tecla(cv2.waitKey(2) & 0xFF):
                    break
                continue

            seq, numero, frame, topdown, resultado, ms = pronto
            agora = time.time()
            dt = max(agora - t_ant, 1e-3)
            if ultimo_num is not None:
                fps["cam"] = 0.9 * fps["cam"] + 0.1 * ((numero - ultimo_num) / dt)
                fps["det"] = 0.9 * fps["det"] + 0.1 * ((seq - visto) / dt)
                fps["tela"] = 0.9 * fps["tela"] + 0.1 * (1.0 / dt)
            visto, ultimo_num, t_ant = seq, numero, agora
            ms_det.append(ms)
            t_tela = time.perf_counter()

            ocupadas = resultado.celulas_ocupadas
            area_ocupada = ocupadas * area_celula_m2

            vista_topdown = (
                cv2.cvtColor(resultado.mascara_crua, cv2.COLOR_GRAY2BGR)
                if estado["mascara"]
                else desenhar_formas(resultado, area.px_por_metro,
                                     cfg["grade"]["celula_cm"], estado["grade"])
            )
            mapa = desenhar_mapa(resultado, largura_m=area.largura_m, altura_m=area.altura_m,
                                 lado_celula_px=40, mostrar_grade=estado["grade"])

            aviso = "  << CAMERA LENTA" if fps["cam"] < cam.fps_minimo else ""
            if bateria and (fps["det"] < 15 or aviso):
                aviso += "  << NA BATERIA: ligue na tomada"
            hud = (f"cam {fps['cam']:4.1f}{aviso} | deteccao {fps['det']:4.1f} | tela {fps['tela']:4.1f} FPS"
                   f" | celulas {ocupadas}/{resultado.total_celulas}"
                   f" | area {area_ocupada:.2f} m2 | objetos {len(resultado.caixas_orientadas)}"
                   f" | limiar_cor {detector.limiar_cor:.1f}"
                   f"{' | MASCARA CRUA' if estado['mascara'] else ''}"
                   f"{f' | base corrigida {detector.curas}x' if detector.curas else ''}")

            if altura_render is None:
                # 1a vez: monta no tamanho nominal so para medir e achar a escala
                teste = montar_painel(area.desenhar_contorno(frame, altura=altura_painel),
                                      vista_topdown, mapa, altura=altura_painel, hud=hud)
                escala = escala_para_caber(teste, escala_cfg, tela)
                altura_render = max(120, int(altura_painel * escala))
                log.info("Painel %dx%d, tela util %s -> escala %.2f (vistas com %d px).",
                         teste.shape[1], teste.shape[0], tela, escala, altura_render)

            # Monta JA no tamanho da tela: reduzir o painel pronto custava 4 ms
            painel = montar_painel(area.desenhar_contorno(frame, altura=altura_render),
                                   vista_topdown, mapa, altura=altura_render, hud=hud)

            primeira_vez = cv2.getWindowProperty(nome_janela, cv2.WND_PROP_VISIBLE) < 1
            cv2.imshow(nome_janela, painel)
            if primeira_vez:
                cv2.moveWindow(nome_janela, 0, 0)
            ms_tela.append((time.perf_counter() - t_tela) * 1000)

            if time.time() - t_relatorio >= 5.0:
                log.info("cam %.1f FPS | deteccao %.1f FPS (%.0f ms) | tela %.1f FPS (desenho %.0f ms) | %d celulas",
                         fps["cam"], fps["det"], np.mean(ms_det), fps["tela"], np.mean(ms_tela), ocupadas)
                t_relatorio, ms_det, ms_tela = time.time(), [], []

            if not tratar_tecla(cv2.waitKey(1) & 0xFF):
                break

    except KeyboardInterrupt:
        print("\nInterrompido pelo teclado.")
    finally:
        proc.rodando = False
        proc.join(timeout=2.0)
        cam.parar()
        cv2.destroyAllWindows()
        if detector.curas:
            # Sem isto a correcao so vivia em memoria: a cada vez que o app abria,
            # o fantasma voltava e era curado de novo -- e o rejunte que o objeto
            # escondia ficava piscando como "aresta nova" na borda da cura.
            anterior = os.path.join(os.path.dirname(caminho_base), "base_topdown_anterior.png")
            try:
                if os.path.exists(caminho_base):
                    os.replace(caminho_base, anterior)
                cv2.imwrite(caminho_base, detector.base)
                print(f"Base corrigida {detector.curas}x nesta sessao: salva em {caminho_base}")
                print(f"(a anterior ficou em {anterior})")
            except OSError as e:
                print(f"Nao consegui salvar a base corrigida: {e}")
        print("Encerrado.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
