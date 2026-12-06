#!/usr/bin/env python3
"""
PASSO 3 - Mapa 2D de ocupacao e risco de colisao em tempo real.

Ciclo: captura -> retificacao top-down -> diferenca contra a base -> grade de celulas
       -> risco de colisao -> alarme na ESP32.

Risco de colisao (colisao.modo no config.yaml):
  qrcode  so o objeto com o QR code em cima e vigiado, contra todas as outras
          formas detectadas (core/colisao_qr.py). Padrao.
  todos   cada par de objetos detectados (core/colisao.py, metodo anterior).

Teclas:
  Q / ESC  sair
  B        recapturar a base ao vivo (area precisa estar vazia)
  V        conferir se a base ainda corresponde ao que a camera ve
  G        liga/desliga as linhas da grade
  M        alterna entre mascara limpa e mascara crua (diagnostico de limiar)
  A        silencia/reativa o alarme da ESP32 (o painel continua mostrando o risco)
  R        reaprende a forma do objeto do QR (modo qrcode)
  + / -    ajusta o limiar de cor (menos/mais sensivel)
  S        salva screenshot do painel e a matriz de ocupacao em CSV
"""

import copy
import inspect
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
from core.alerta_esp32 import criar_alerta
from core.camera import Camera, na_bateria
from core.colisao import MonitorColisao, celulas_em_risco
from core.colisao_qr import MonitorAlvoQR
from core.ocupacao import DetectorOcupacao, conferir_base
from core.qrcode_alvo import LocalizadorQR
from core.render import (desenhar_alvo, desenhar_formas, desenhar_mapa, desenhar_marcador_camera,
                         desenhar_riscos, montar_painel)
from core.roi import AlinhadorBase, AreaReferencia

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


def so_parametros_de(cls, d):
    """Do dicionario do config, so as chaves que o construtor de `cls` aceita."""
    aceitos = inspect.signature(cls).parameters
    return {k: v for k, v in d.items() if k in aceitos}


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

    So esta thread mexe no detector e no monitor de colisao (inclusive a
    recaptura de base pela tecla B), para nao haver duas threads alterando o
    mesmo estado. O alarme da ESP32 tambem sai daqui, logo apos a deteccao: nao
    depende da tela e tem a menor latencia possivel.
    """

    def __init__(self, cam, area, detector, caminho_base, monitor=None, alerta=None,
                 localizador=None, alinhador=None):
        super().__init__(name="Deteccao", daemon=True)
        self.cam, self.area, self.detector = cam, area, detector
        self.alinhador = alinhador          # compensa a camera que escorrega
        self.monitor, self.alerta = monitor, alerta
        self.localizador = localizador      # modo qrcode: acha o marcador no frame
        self.caminho_base = caminho_base
        self._lock = threading.Lock()
        self._pronto = None
        self._seq = 0
        self.rodando = True
        self.pedir_base = False
        self.pedir_molde = False
        self.erro = None

    def run(self):
        numero = -1
        try:
            while self.rodando:
                if self.pedir_base:
                    self.pedir_base = False
                    agora = self.cam.ler()
                    if (self.localizador is not None and agora is not None
                            and self.localizador.marcador_na_area(agora)):
                        print("BASE NAO RECAPTURADA: o marcador do objeto vigiado esta na area. "
                              "Tire o objeto (e tudo mais) da area e tecle B de novo.")
                        continue
                    print("Recapturando a base (deixe a area vazia)...")
                    self.detector.atualizar_base(capturar_base(self.cam, self.area, verbose=False))
                    if self.alinhador is not None:
                        self.alinhador.definir_base(self.detector.base)
                    cv2.imwrite(self.caminho_base, self.detector.base)
                    print(f"Base atualizada e salva em {self.caminho_base}.")
                    if self.monitor is not None:
                        self.monitor.limpar()   # rastros da base antiga nao valem mais
                if self.pedir_molde:
                    self.pedir_molde = False
                    if isinstance(self.monitor, MonitorAlvoQR):
                        self.monitor.reaprender()
                        print("Forma do objeto do QR sera reaprendida (deixe-o sozinho, sem encostar em nada).")

                # So quadro NOVO: a deteccao anda no ritmo da camera
                frame, novo = self.cam.ler_novo(numero, timeout=0.5)
                if frame is None:
                    continue
                numero = novo
                t_quadro = time.monotonic()

                t0 = time.perf_counter()
                topdown = self.area.aplicar(frame)
                if self.alinhador is not None and self.alinhador.atualizar(topdown, t_quadro,
                                                                           frame=frame):
                    topdown = self.area.aplicar(frame)   # ja com a correcao nova
                resultado = self.detector.detectar(topdown)

                rastros, riscos, destaque, pose = [], [], None, None
                if self.localizador is not None:
                    pose = self.localizador.localizar(frame, t_quadro)
                    rastros, riscos = self.monitor.atualizar(resultado, pose, t_quadro)
                elif self.monitor is not None:
                    rastros, riscos = self.monitor.atualizar(resultado, t_quadro)
                if self.monitor is not None:
                    # Copias rasas: a tela desenha enquanto esta thread ja altera os
                    # originais no quadro seguinte.
                    rastros = [copy.copy(r) for r in rastros]
                    riscos = [copy.copy(k) for k in riscos]
                    if riscos:
                        destaque = celulas_em_risco(rastros, riscos, self.detector.celula_px)
                ms = (time.perf_counter() - t0) * 1000

                if self.alerta is not None:
                    self.alerta.enviar(riscos[0].nivel if riscos else None)

                with self._lock:
                    self._seq += 1
                    self._pronto = (self._seq, numero, frame, topdown, resultado, ms,
                                    rastros, riscos, destaque, pose)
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
        tolerancia_alinhamento_px=d.get("tolerancia_alinhamento_px", 2),
    )

    # 3. Camera ------------------------------------------------------------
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
    alinhador = None
    if d.get("alinhar_camera", True):
        caminho_cal = cfg["arquivos"]["calibracao"]

        def _recalibrador(frame_cam):
            # Camera escorregou demais: cantos de novo pelas linhas do rejunte.
            # So aceita um ajuste bom da grade; salva para a proxima abertura.
            from recalibrar_pelo_rejunte import cantos_pelo_rejunte
            cantos, erro, _ = cantos_pelo_rejunte(frame_cam, area)
            if erro > 10.0:
                raise RuntimeError(f"ajuste da grade ruim ({erro:.1f} px)")
            nova = AreaReferencia(cantos.tolist(), area.largura_m, area.altura_m,
                                  area.px_por_metro, resolucao_frame=area.resolucao_frame)
            nova.salvar(caminho_cal)
            return cantos

        alinhador = AlinhadorBase(area, base, recalibrador=_recalibrador,
                                  recalibrar_cm=float(d.get("recalibrar_camera_cm", 4.0)))
        if _frame0 is not None:
            for _ in range(3):   # converge ja na abertura
                alinhador.atualizar(area.aplicar(_frame0), 0.0, forcar=True, frame=_frame0)
            if np.hypot(*area.deslocamento_px) >= 1.0:
                log.info("Camera fora da posicao da base em %.1f cm: compensado.",
                         np.hypot(*area.deslocamento_px) / area.px_por_metro * 100)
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

    # 4. Risco de colisao e alarme fisico ----------------------------------
    c = cfg.get("colisao", {})
    modo = str(c.get("modo", "qrcode")).lower()
    monitor, localizador = None, None
    if c.get("habilitado", True):
        if modo == "qrcode":
            mk = cfg.get("marcador", {})
            localizador = LocalizadorQR(area, perda_s=max(1.0, float(c.get("perda_rastro_s", 0.5))),
                                        **so_parametros_de(LocalizadorQR, mk))
            monitor = MonitorAlvoQR(px_por_metro=area.px_por_metro,
                                    **so_parametros_de(MonitorAlvoQR, c))
        elif modo == "todos":
            monitor = MonitorColisao(px_por_metro=area.px_por_metro,
                                     **so_parametros_de(MonitorColisao, c))
        else:
            print(f"\nERRO: colisao.modo invalido: {modo!r} (use qrcode ou todos)")
            cam.parar()
            return 1
    v_min_cm_s = float(c.get("velocidade_minima_cm_s", 5.0))

    alerta = criar_alerta(cfg.get("esp32"))
    if alerta is not None:
        alerta.conectar()   # se falhar, tenta de novo sozinho durante a execucao

    n_lin = area.altura_px // detector.celula_px
    n_col = area.largura_px // detector.celula_px
    area_celula_m2 = (cfg["grade"]["celula_cm"] / 100.0) ** 2

    print("\n" + "=" * 62)
    print("MAPA 2D DE OCUPACAO E RISCO DE COLISAO - EM EXECUCAO")
    print(f"  Area ...: {area.largura_m:.2f} m x {area.altura_m:.2f} m")
    print(f"  Grade ..: {n_lin} x {n_col} celulas de {cfg['grade']['celula_cm']:.0f} cm")
    if localizador is not None:
        alvo_txt = (f"ArUco id {localizador.aruco_id if localizador.aruco_id >= 0 else 'qualquer'}"
                    if localizador.tipo == "aruco"
                    else f"QR '{localizador.texto}'" if localizador.texto else "qualquer QR code")
        print(f"  Colisao : objeto do marcador ({alvo_txt}) contra as outras formas")
    else:
        print(f"  Colisao : {'todos os pares de objetos' if monitor else 'desligada'}")
    print(f"  ESP32 ..: {alerta.porta if alerta and alerta.conectado else 'nao conectada'}")
    print("  Teclas .: Q sair | B nova base | V conferir base | G grade | M mascara"
          " | A silenciar | R reaprender forma | +/- | S")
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

    proc = Processador(cam, area, detector, caminho_base, monitor=monitor, alerta=alerta,
                       localizador=localizador, alinhador=alinhador)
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
        elif tecla in (ord("r"), ord("R")) and localizador is not None:
            proc.pedir_molde = True
        elif tecla in (ord("g"), ord("G")):
            estado["grade"] = not estado["grade"]
        elif tecla in (ord("m"), ord("M")):
            estado["mascara"] = not estado["mascara"]
        elif tecla in (ord("a"), ord("A")) and alerta is not None:
            alerta.silenciado = not alerta.silenciado
            print("Alarme da ESP32 " + ("SILENCIADO" if alerta.silenciado else "reativado"))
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

            seq, numero, frame, topdown, resultado, ms, rastros, riscos, destaque, pose = pronto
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
            if localizador is not None:
                desenhar_alvo(vista_topdown, rastros[0] if rastros else None, pose)
            if monitor is not None:
                desenhar_riscos(vista_topdown, rastros, riscos, area.px_por_metro, v_min_cm_s)
            mapa = desenhar_mapa(resultado, largura_m=area.largura_m, altura_m=area.altura_m,
                                 lado_celula_px=40, mostrar_grade=estado["grade"],
                                 destaque=destaque)

            # Faixa de alerta sempre presente (cinza sem risco): se ela so
            # aparecesse no alerta, o painel cresceria e sairia da tela.
            faixa_alerta = None
            if monitor is not None:
                if riscos:
                    pior = riscos[0]
                    faixa_alerta = (pior.descrever()
                                    + (f"  (+{len(riscos) - 1} outro(s))" if len(riscos) > 1 else ""),
                                    pior.nivel)
                elif localizador is not None and not rastros:
                    faixa_alerta = ("Objeto do QR nao encontrado: deixe-o PARADO e visivel para a camera "
                                    "travar nele", None)
                elif getattr(monitor, "coletando", False):
                    faixa_alerta = ("COLETA DE CARGA: encostou devagar pelo lado de coleta, nao e colisao", None)
                elif localizador is not None and hasattr(monitor, "texto_carga"):
                    faixa_alerta = (f"Sem risco de colisao | {monitor.texto_carga()}  "
                                    f"({monitor.estado})", None)
                elif localizador is not None:
                    faixa_alerta = (f"Sem risco de colisao  (objeto do QR: {monitor.estado})", None)
                else:
                    faixa_alerta = ("Sem risco de colisao", None)

            if alerta is None:
                esp = ""
            elif not alerta.conectado:
                esp = " | ESP32 desconectada"
            else:
                esp = f" | ESP32 {alerta.porta}" + (" SILENCIADA" if alerta.silenciado else "")

            aviso = "  << CAMERA LENTA" if fps["cam"] < cam.fps_minimo else ""
            if bateria and (fps["det"] < 15 or aviso):
                aviso += "  << NA BATERIA: ligue na tomada"
            qr = ""
            if localizador is not None:
                qr = (f" | QR {'ok' if pose is not None else '--'} {localizador.ms:.0f}ms"
                      + (f" {pose.lado_cm:.0f}cm" if pose is not None else ""))
            hud = (f"cam {fps['cam']:4.1f}{aviso} | deteccao {fps['det']:4.1f} | tela {fps['tela']:4.1f} FPS{qr}"
                   f" | celulas {ocupadas}/{resultado.total_celulas}"
                   f" | area {area_ocupada:.2f} m2 | objetos {len(resultado.caixas_orientadas)}"
                   f" | limiar_cor {detector.limiar_cor:.1f}"
                   f"{' | MASCARA CRUA' if estado['mascara'] else ''}"
                   f"{f' | base corrigida {detector.curas}x' if detector.curas else ''}"
                   f"{esp}")

            if altura_render is None:
                # 1a vez: monta no tamanho nominal so para medir e achar a escala
                teste = montar_painel(desenhar_marcador_camera(area.desenhar_contorno(frame, altura=altura_painel), pose, frame.shape[0]),
                                      vista_topdown, mapa, altura=altura_painel, hud=hud,
                                      alerta=faixa_alerta)
                escala = escala_para_caber(teste, escala_cfg, tela)
                altura_render = max(120, int(altura_painel * escala))
                log.info("Painel %dx%d, tela util %s -> escala %.2f (vistas com %d px).",
                         teste.shape[1], teste.shape[0], tela, escala, altura_render)

            # Monta JA no tamanho da tela: reduzir o painel pronto custava 4 ms
            painel = montar_painel(desenhar_marcador_camera(area.desenhar_contorno(frame, altura=altura_render), pose, frame.shape[0]),
                                   vista_topdown, mapa, altura=altura_render, hud=hud,
                                   alerta=faixa_alerta)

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
        if alerta is not None:
            alerta.fechar()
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
