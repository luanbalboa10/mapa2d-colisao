"""
Alarme fisico: manda o nivel de risco para a ESP32 pela serial USB.

A ESP32 (firmware/alerta_colisao) so traduz o nivel em som e luz; toda a visao
computacional fica no PC. Protocolo, uma linha por mensagem a 115200 baud:

    "N0" sem risco | "N1" medio | "N2" alto | "N3" contato | "P" ping

O nivel e enviado na hora em que muda e reenviado a cada `reenvio_s` mesmo sem
mudar. Esse reenvio e o "estou vivo": se a ESP32 passa 2 s sem ouvir nada, ela
silencia e pisca azul -- o sistema NAO esta monitorando, e isso precisa ficar
visivel em vez de parecer "sem risco".

Falha de serial nunca derruba a deteccao: a porta e reaberta sozinha a cada
`tentar_reconectar_s`.

Teste sem camera:  python -m core.alerta_esp32  [porta]
"""

import logging
import time

log = logging.getLogger(__name__)

NIVEL = {None: 0, "medio": 1, "alto": 2, "contato": 3}

# VID USB dos conversores comuns em placas ESP32: WCH (CH340/CH343),
# Silicon Labs (CP210x) e a USB nativa da Espressif.
VIDS_CONHECIDOS = {0x1A86: "WCH CH34x", 0x10C4: "Silicon Labs CP210x", 0x303A: "Espressif USB"}


def encontrar_porta():
    """Primeira porta serial que parece uma placa ESP32, ou None."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    for p in sorted(list_ports.comports(), key=lambda p: p.device):
        if p.vid in VIDS_CONHECIDOS:
            return p.device
    return None


class AlertaESP32:
    def __init__(self, porta="auto", baud=115200, reenvio_s=0.3, tentar_reconectar_s=3.0):
        self.porta_cfg = porta
        self.baud = int(baud)
        self.reenvio_s = float(reenvio_s)
        self.tentar_reconectar_s = float(tentar_reconectar_s)

        self.ser = None
        self.porta = None
        self.silenciado = False     # tecla A no mapa2d: o PC continua avisando que esta vivo
        self._nivel_enviado = None
        self._t_envio = 0.0
        self._t_tentativa = -1e9
        self._avisou_sem_pyserial = False

    @property
    def conectado(self):
        return self.ser is not None

    def conectar(self):
        """Tenta abrir a porta. Devolve True se conectou."""
        self._t_tentativa = time.monotonic()
        try:
            import serial
        except ImportError:
            if not self._avisou_sem_pyserial:
                log.error("pyserial nao instalado: rode  pip install -r requirements.txt")
                self._avisou_sem_pyserial = True
            return False

        porta = encontrar_porta() if str(self.porta_cfg).lower() == "auto" else self.porta_cfg
        if not porta:
            log.warning("ESP32 nao encontrada em nenhuma porta serial. Alarme fisico desligado.")
            return False
        try:
            ser = serial.Serial()
            ser.port, ser.baudrate = porta, self.baud
            ser.timeout, ser.write_timeout = 0, 0.2
            # DTR/RTS ficam BAIXOS: nessas placas eles comandam EN e BOOT. Abrir a
            # porta com eles altos (padrao do pyserial) reinicia a ESP32 ou a deixa
            # presa no modo de gravacao.
            ser.dtr = False
            ser.rts = False
            ser.open()
        except Exception as e:
            log.warning("Nao consegui abrir %s (%s). Feche o Monitor Serial do Arduino IDE.", porta, e)
            return False

        self.ser, self.porta = ser, porta
        self._nivel_enviado = None   # forca o reenvio imediato
        log.info("ESP32 conectada em %s: alarme fisico ativo.", porta)
        return True

    def enviar(self, nivel):
        """
        `nivel`: None/"medio"/"alto"/"contato" (ou 0-3). Barato: so escreve na
        serial quando o nivel muda ou vence o reenvio. Chamar a cada quadro.
        """
        n = nivel if isinstance(nivel, int) else NIVEL[nivel]
        if self.silenciado:
            n = 0
        agora = time.monotonic()

        if self.ser is None:
            if agora - self._t_tentativa >= self.tentar_reconectar_s:
                self.conectar()
            if self.ser is None:
                return

        if n == self._nivel_enviado and agora - self._t_envio < self.reenvio_s:
            return
        try:
            self.ser.write(f"N{n}\n".encode("ascii"))
            self.ser.reset_input_buffer()   # as respostas "OK" nao interessam aqui
            self._nivel_enviado, self._t_envio = n, agora
        except Exception as e:
            log.warning("ESP32 desconectada (%s). Tentando de novo a cada %.0f s.",
                        e, self.tentar_reconectar_s)
            self.fechar(avisar=False)

    def fechar(self, avisar=True):
        if self.ser is not None:
            try:
                if avisar:
                    self.ser.write(b"N0\n")   # sai em silencio; depois do timeout ela pisca azul
                self.ser.close()
            except Exception:
                pass
        self.ser = None


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    alerta = AlertaESP32(porta=sys.argv[1] if len(sys.argv) > 1 else "auto")
    if not alerta.conectar():
        raise SystemExit(1)

    print("\nTeste do alarme: cada nivel por 4 s. Ctrl+C para parar.\n")
    try:
        for nome in (None, "medio", "alto", "contato", None):
            print(f"  nivel: {nome or 'sem risco'}")
            fim = time.monotonic() + 4.0
            while time.monotonic() < fim:
                alerta.enviar(nome)
                time.sleep(0.05)
        print("\nFechando: em ~2 s a placa deve piscar azul (sem PC).")
    except KeyboardInterrupt:
        pass
    finally:
        alerta.fechar()
