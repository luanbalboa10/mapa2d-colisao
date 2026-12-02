"""
Captura de video da camera USB fixa.

A thread dedicada descarta frames antigos e mantem apenas o mais recente: sem isso,
o buffer interno do OpenCV acumula atraso e o mapa 2D passa a mostrar o passado.

ATENCAO, medido nesta camera: pedir uma resolucao que ela aceita NAO garante taxa
de quadros usavel. A 1920x1080 o cap.read() levou 340 ms -- 3 FPS -- enquanto todo
o resto do pipeline rodava em 38 ms. Pior: o loop principal continuava girando a 26
FPS sobre o MESMO frame repetido, entao a tela parecia viva e atrasada ao mesmo
tempo. Num detector de colisao isso e grave: a 3 FPS uma empilhadeira a 5 km/h anda
46 cm entre quadros. Por isso a taxa real e MEDIDA na abertura, nunca presumida.
"""

import logging
import sys
import threading
import time

import cv2

log = logging.getLogger(__name__)


def na_bateria():
    """
    True se o notebook esta FORA da tomada (Windows). None se nao der para saber.

    Medido nesta maquina (i7-11800H, plano Equilibrado): fora da tomada o mesmo
    processamento ficou 2,5x mais lento (37 -> 95 ms por quadro) e ate a
    decodificacao do MJPG 1080p caiu de 30 para 15 FPS. Sem saber disso, o aviso
    de camera lenta mandava trocar porta USB e cabo -- conselho errado.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        class _Status(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                        ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]

        st = _Status()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
            return None
        return {0: True, 1: False}.get(st.ACLineStatus)   # 255 = desconhecido
    except Exception:
        return None


class Camera:
    def __init__(self, indice=0, largura=1920, altura=1080, fps=30,
                 fps_minimo=0.0, fourcc="MJPG"):
        self.indice = indice
        self.largura_pedida = largura
        self.altura_pedida = altura
        self.fps_pedido = fps
        self.fps_minimo = float(fps_minimo)
        self.fourcc_pedido = fourcc

        self.cap = None
        self.largura = None   # resolucao realmente negociada com o hardware
        self.altura = None
        self.fps_real = None  # taxa MEDIDA na abertura, nao a prometida
        self.fourcc_real = None

        self._frame = None
        self._contador = 0   # incrementa a cada frame novo da thread
        self._lock = threading.Lock()
        self._rodando = False
        self._thread = None

    # -- ciclo de vida ------------------------------------------------------

    FOURCC_LEGIVEL = staticmethod(
        lambda v: "".join(chr((int(v) >> (8 * i)) & 0xFF) for i in range(4)))

    def _aplicar_modo(self, fourcc_por_ultimo):
        """
        Configura o modo de captura. A ordem importa muito mais do que parece.

        Medido nesta 5MP a 1920x1080 (fourcc negociado -> FPS entregues):

            W,H,FOURCC .............. MJPG -> 30     <- o que funciona
            FPS,BUF,W,H,FOURCC ...... MJPG -> 30
            W,H,FOURCC,BUF .......... MJPG -> 30
            W,H,FOURCC,FPS .......... YUY2 ->  3     <- FPS depois estraga
            FOURCC,W,H .............. YUY2 ->  3     <- fourcc antes estraga

        Duas regras saem dai: o fourcc precisa ser a ULTIMA propriedade definida,
        e mexer em CAP_PROP_FPS depois dele faz o driver renegociar e cair para
        YUY2 nao comprimido -- que a 1080p nao cabe na banda do USB. Em outras
        cameras a ordem oposta e que funciona, entao as duas sao medidas.
        """
        codigo = cv2.VideoWriter_fourcc(*self.fourcc_pedido) if self.fourcc_pedido else None

        if not fourcc_por_ultimo and codigo:
            self.cap.set(cv2.CAP_PROP_FOURCC, codigo)

        # CAP_PROP_FPS vem cedo de proposito: depois do fourcc ele o desfaz
        self.cap.set(cv2.CAP_PROP_FPS, self.fps_pedido)
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)  # o DSHOW costuma ignorar; nao custa
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.largura_pedida)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.altura_pedida)

        if fourcc_por_ultimo and codigo:
            self.cap.set(cv2.CAP_PROP_FOURCC, codigo)

    def _medir_fps(self, duracao=1.2):
        """
        Taxa REALMENTE entregue. Nunca confie em CAP_PROP_FPS: nesta camera ele
        devolve 0.0 enquanto o hardware entregava 3 quadros por segundo.
        """
        for _ in range(4):
            self.cap.read()  # aquecimento, descarta o custo do primeiro quadro
        t0 = time.perf_counter()
        n = 0
        while time.perf_counter() - t0 < duracao:
            if self.cap.read()[0]:
                n += 1
        return n / (time.perf_counter() - t0)

    def abrir(self):
        """
        Abre o dispositivo e escolhe o modo pela taxa de quadros MEDIDA.

        A ordem de configuracao muda o modo que a camera entrega (ver
        _aplicar_modo), e qual ordem funciona depende do modelo. Por isso aqui
        nao se escolhe no palpite: as duas sao medidas e fica a melhor.
        """
        log.info("Abrindo camera no indice %s...", self.indice)
        self.cap = cv2.VideoCapture(self.indice, cv2.CAP_DSHOW)

        if not self.cap.isOpened():
            log.error("Nao foi possivel abrir a camera no indice %s.", self.indice)
            return False

        melhor = None  # (fps, fourcc_por_ultimo, largura, altura, fourcc)
        for fourcc_por_ultimo in (True, False):
            self._aplicar_modo(fourcc_por_ultimo)
            ok, frame = self.cap.read()
            if not ok or frame is None:
                continue

            fps = self._medir_fps()
            h, w = frame.shape[:2]
            cc = self.FOURCC_LEGIVEL(self.cap.get(cv2.CAP_PROP_FOURCC))
            log.debug("  ordem %s: %dx%d %s -> %.1f FPS",
                      "fourcc por ultimo" if fourcc_por_ultimo else "fourcc primeiro",
                      w, h, cc, fps)

            if melhor is None or fps > melhor[0] + 1.0:
                melhor = (fps, fourcc_por_ultimo, w, h, cc)

            # Ja esta bom: nao custa tempo de boot testando a outra ordem. O corte e
            # 40% do pedido, nao 80%: a medicao de 1 s oscila (na bateria ja deu 15
            # com a camera entregando 30 logo depois), e testar a outra ordem custa
            # ~7 s de abertura -- so vale quando a primeira e MUITO pior, como os
            # 3 FPS do YUY2.
            if fps >= self.fps_pedido * 0.4:
                break

        if melhor is None:
            log.error("Camera aberta, mas nenhum modo entregou frames.")
            self.cap.release()
            return False

        # Reaplica a ordem vencedora (a ultima testada pode nao ter sido ela)
        self.fps_real, vencedora, self.largura, self.altura, self.fourcc_real = melhor
        self._aplicar_modo(vencedora)
        ok, frame = self.cap.read()
        if not ok or frame is None:
            log.error("Falha ao reaplicar o modo escolhido.")
            self.cap.release()
            return False
        self.altura, self.largura = frame.shape[:2]
        self._frame = frame

        log.info("Camera em %dx%d %s, %.0f FPS medidos.",
                 self.largura, self.altura, self.fourcc_real, self.fps_real)

        if (self.largura, self.altura) != (self.largura_pedida, self.altura_pedida):
            log.warning("Resolucao negociada %dx%d difere da pedida %dx%d.",
                        self.largura, self.altura, self.largura_pedida, self.altura_pedida)

        if self.fps_minimo and self.fps_real < self.fps_minimo:
            log.warning("=" * 58)
            log.warning("TAXA DE QUADROS BAIXA: %.1f FPS (minimo esperado %.0f).",
                        self.fps_real, self.fps_minimo)
            log.warning("O mapa vai mostrar o MESMO quadro repetido e atrasado.")
            log.warning("A %.1f FPS, um veiculo a 5 km/h anda %.0f cm entre quadros.",
                        self.fps_real, 500 / 3.6 / max(self.fps_real, 0.1))
            if na_bateria():
                log.warning("O NOTEBOOK ESTA NA BATERIA: a CPU fica limitada e ate a")
                log.warning("decodificacao da camera cai. Ligue na tomada (e, se puder,")
                log.warning("modo de energia 'Melhor desempenho').")
            else:
                log.warning("Tente outra resolucao em config.yaml, outra porta USB")
                log.warning("(de preferencia USB 3.0), ou um cabo mais curto.")
            log.warning("=" * 58)

        return True

    def iniciar(self):
        """Abre a camera (se preciso) e dispara a thread de leitura continua."""
        if self.cap is None or not self.cap.isOpened():
            if not self.abrir():
                return False

        self._rodando = True
        self._thread = threading.Thread(target=self._loop, name="CameraThread", daemon=True)
        self._thread.start()
        return True

    def _loop(self):
        while self._rodando:
            ok, frame = self.cap.read()
            if not ok or frame is None:
                time.sleep(0.005)
                continue
            with self._lock:
                self._frame = frame
                self._contador += 1
            time.sleep(0.001)  # evita ocupar 100% de um nucleo se a camera for lenta

    def ler(self):
        """Devolve uma copia do frame mais recente, ou None."""
        with self._lock:
            return self._frame.copy() if self._frame is not None else None

    def ler_novo(self, visto, timeout=1.0):
        """
        Espera um quadro DIFERENTE do de numero `visto` e devolve (frame, numero).

        Antes o loop comparava o quadro 1080p inteiro com o anterior (absdiff) so
        para saber se era novo -- 9 ms por volta -- e, quando nao era, processava
        o mesmo quadro de novo a toa. O contador da thread responde de graca.
        Devolve (None, visto) se estourar o timeout.
        """
        limite = time.time() + timeout
        while time.time() < limite:
            with self._lock:
                if self._contador != visto and self._frame is not None:
                    return self._frame.copy(), self._contador
            time.sleep(0.001)
        return None, visto

    def ler_varios(self, n, intervalo=0.05, timeout=15.0):
        """
        Coleta n frames DISTINTOS (usado para a mediana da base).

        Esperar pelo contador, e nao por um sleep fixo, e o que torna a mediana
        honesta: com a camera a 3 FPS, amostrar de 50 em 50 ms devolvia o mesmo
        quadro varias vezes e a "mediana de 40 frames" era na verdade a mediana
        de uns 4 -- sem o poder de rejeitar ruido que se espera dela.
        """
        frames = []
        with self._lock:
            visto = self._contador
        limite = time.time() + timeout

        while len(frames) < n and time.time() < limite:
            with self._lock:
                atual = self._contador
                frame = self._frame
            if atual != visto and frame is not None:
                frames.append(frame.copy())
                visto = atual
            else:
                time.sleep(0.002)

        if len(frames) < n:
            log.warning("Pedidos %d frames distintos, obtidos %d em %.0f s "
                        "(camera lenta demais).", n, len(frames), timeout)
        return frames

    def parar(self):
        self._rodando = False
        if self.cap:
            self.cap.release()  # libera o hardware antes do join, destravando leituras pendentes
        if self._thread:
            self._thread.join(timeout=1.0)
        log.info("Camera liberada.")

    # -- suporte a "with" ---------------------------------------------------

    def __enter__(self):
        if not self.iniciar():
            raise RuntimeError(f"Falha ao iniciar a camera no indice {self.indice}.")
        return self

    def __exit__(self, *_):
        self.parar()
        return False


def listar_cameras(max_indice=5):
    """Varre os indices de camera disponiveis e reporta a resolucao de cada um."""
    encontradas = []
    for i in range(max_indice):
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
            ok, frame = cap.read()
            if ok and frame is not None:
                h, w = frame.shape[:2]
                encontradas.append((i, w, h))
        cap.release()
    return encontradas


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    print("\nProcurando cameras disponiveis...\n")
    achadas = listar_cameras()
    if not achadas:
        print("Nenhuma camera encontrada. Conecte a camera USB e tente de novo.")
        raise SystemExit(1)

    for i, w, h in achadas:
        print(f"  indice {i}: {w}x{h}")
    print("\nAjuste 'camera.indice' no config.yaml conforme a lista acima.")
    print("Abrindo preview do primeiro indice. Tecle Q para sair.\n")

    with Camera(indice=achadas[0][0]) as cam:
        while True:
            frame = cam.ler()
            if frame is not None:
                preview = cv2.resize(frame, None, fx=0.5, fy=0.5)
                cv2.imshow("Teste de camera - Q para sair", preview)
            if cv2.waitKey(1) & 0xFF in (ord("q"), ord("Q"), 27):
                break
    cv2.destroyAllWindows()
