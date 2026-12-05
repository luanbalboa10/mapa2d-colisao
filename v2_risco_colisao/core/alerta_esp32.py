"""
Alarme fisico: manda o nivel de risco para a ESP32 pelo Wi-Fi (UDP) ou pela
serial USB.

A ESP32 (firmware/alerta_colisao) so traduz o nivel em som e luz; toda a visao
computacional fica no PC. Protocolo (UDP na porta 4210, um pacote por mensagem;
ou serial a 115200 baud, uma linha por mensagem):

    "N0" sem risco | "N1" medio | "N2" alto | "N3" contato | "P" ping

O nivel e enviado na hora em que muda e reenviado a cada `reenvio_s` mesmo sem
mudar. Esse reenvio e o "estou vivo": se a ESP32 passa 2 s sem ouvir nada, ela
silencia e pisca azul -- o sistema NAO esta monitorando, e isso precisa ficar
visivel em vez de parecer "sem risco".

Falha de comunicacao nunca derruba a deteccao: a porta (ou a busca da placa na
rede) e tentada de novo sozinha a cada `tentar_reconectar_s`.

Teste sem camera:  python -m core.alerta_esp32 wifi [ip]     (Wi-Fi)
                   python -m core.alerta_esp32 [porta]       (serial)
"""

import logging
import socket
import threading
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
        self._avisou_sem_porta = False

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
            if not self._avisou_sem_porta:   # avisa uma vez; segue tentando calado
                log.warning("ESP32 nao encontrada em nenhuma porta serial. Alarme fisico "
                            "desligado; conecte a placa que ele liga sozinho.")
                self._avisou_sem_porta = True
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
        self._avisou_sem_porta = False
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


class AlertaESP32WiFi:
    """
    Mesmo papel e mesma interface de AlertaESP32, mas por UDP na rede Wi-Fi.

    `host`: IP fixo da placa, ou "auto" para acha-la sozinho: o PC manda um ping
    ("P") em broadcast na rede local, para o IP da rede propria da placa
    (192.168.4.1) e para alerta-colisao.local (mDNS), e adota quem responder
    "ALERTA_COLISAO".

    UDP nao tem conexao: a placa responde "OK N<n>" a cada nivel, e `conectado`
    so fica verdadeiro enquanto essas respostas chegam (ate `timeout_resposta_s`).
    Nada aqui bloqueia o laco da deteccao, a nao ser `conectar()` no inicio.
    """

    NOME_MDNS = "alerta-colisao.local"
    IP_AP = "192.168.4.1"          # IP da placa quando ela cria a propria rede

    def __init__(self, host="auto", porta_udp=4210, reenvio_s=0.3,
                 tentar_reconectar_s=3.0, timeout_resposta_s=2.0):
        self.host_cfg = str(host)
        self.porta_udp = int(porta_udp)
        self.reenvio_s = float(reenvio_s)
        self.tentar_reconectar_s = float(tentar_reconectar_s)
        self.timeout_resposta_s = float(timeout_resposta_s)

        self.auto = self.host_cfg.lower() == "auto"
        self.host = None if self.auto else self.host_cfg
        self.silenciado = False
        self._nivel_enviado = None
        self._t_envio = 0.0
        self._t_resposta = -1e9
        self._t_busca = -1e9
        self._ip_mdns = None
        self._thread_mdns = None

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.bind(("", 0))
        self.sock.setblocking(False)

    @property
    def porta(self):
        """Para o painel: onde a placa esta."""
        return f"Wi-Fi {self.host}" if self.host else "Wi-Fi"

    @property
    def conectado(self):
        return (self.host is not None
                and time.monotonic() - self._t_resposta < self.timeout_resposta_s)

    # -- busca da placa ------------------------------------------------------

    @staticmethod
    def _enderecos_broadcast():
        """255.255.255.255 e o broadcast /24 de cada IPv4 local (o Windows manda o
        255.255.255.255 por uma interface so)."""
        alvos = {"255.255.255.255"}
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if not ip.startswith("127."):
                    alvos.add(ip.rsplit(".", 1)[0] + ".255")
        except OSError:
            pass
        return alvos

    def _resolver_mdns(self):
        try:
            self._ip_mdns = socket.gethostbyname(self.NOME_MDNS)
        except OSError:
            pass

    def _mandar(self, texto, destino):
        try:
            self.sock.sendto(texto.encode("ascii"), (destino, self.porta_udp))
            return True
        except OSError:
            return False

    def _buscar(self):
        """Manda pings de descoberta; quem responder e adotado em _ler_respostas()."""
        self._t_busca = time.monotonic()
        alvos = set()
        if self.host:
            alvos.add(self.host)            # o IP antigo continua valendo
        if self.auto:
            alvos |= self._enderecos_broadcast()
            alvos.add(self.IP_AP)
            if self._ip_mdns:
                alvos.add(self._ip_mdns)
            elif self._thread_mdns is None or not self._thread_mdns.is_alive():
                # A resolucao .local pode levar segundos: fora do laco principal
                self._thread_mdns = threading.Thread(target=self._resolver_mdns, daemon=True)
                self._thread_mdns.start()
        for destino in alvos:
            self._mandar("P", destino)

    def _ler_respostas(self):
        while True:
            try:
                dados, (ip, _) = self.sock.recvfrom(64)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                # No Windows um "porta inalcancavel" de um envio anterior aparece aqui
                continue
            texto = dados.decode("ascii", "replace").strip()
            if texto.startswith("ALERTA_COLISAO") or texto.startswith("OK N"):
                if self.host != ip and (self.auto or ip == self.host):
                    log.info("ESP32 encontrada na rede em %s: alarme fisico ativo.", ip)
                    self.host = ip
                    self._nivel_enviado = None      # forca o reenvio imediato
                if ip == self.host:
                    self._t_resposta = time.monotonic()

    def conectar(self, espera_s=1.5):
        """Procura a placa por ate `espera_s`. Devolve True se ela respondeu."""
        fim = time.monotonic() + espera_s
        self._buscar()
        while time.monotonic() < fim:
            self._ler_respostas()
            if self.conectado:
                return True
            if time.monotonic() - self._t_busca > 0.5:
                self._buscar()      # repete (a 1a tentativa pode cair no ARP)
            time.sleep(0.05)
        log.warning("ESP32 nao respondeu pelo Wi-Fi (%s, porta UDP %d). Confira se ela e o "
                    "PC estao na mesma rede. Tentando de novo a cada %.0f s.",
                    self.host_cfg, self.porta_udp, self.tentar_reconectar_s)
        return False

    # -- envio ---------------------------------------------------------------

    def enviar(self, nivel):
        """Mesmo contrato de AlertaESP32.enviar: chamar a cada quadro."""
        n = nivel if isinstance(nivel, int) else NIVEL[nivel]
        if self.silenciado:
            n = 0
        agora = time.monotonic()
        self._ler_respostas()

        if not self.conectado and agora - self._t_busca >= self.tentar_reconectar_s:
            self._buscar()
        if self.host is None:
            return
        if n == self._nivel_enviado and agora - self._t_envio < self.reenvio_s:
            return
        if self._mandar(f"N{n}", self.host):
            self._nivel_enviado, self._t_envio = n, agora

    def fechar(self, avisar=True):
        if avisar and self.host:
            self._mandar("N0", self.host)
        try:
            self.sock.close()
        except OSError:
            pass


def criar_alerta(cfg_esp32):
    """Cria o alarme a partir da secao `esp32` do config.yaml (None se desabilitado)."""
    e = cfg_esp32 or {}
    if not e.get("habilitado", True):
        return None
    transporte = str(e.get("transporte", "serial")).lower()
    if transporte == "wifi":
        return AlertaESP32WiFi(host=e.get("host", "auto"), porta_udp=e.get("porta_udp", 4210),
                               reenvio_s=e.get("reenvio_s", 0.3))
    if transporte != "serial":
        raise ValueError(f"esp32.transporte invalido: {transporte!r} (use wifi ou serial)")
    return AlertaESP32(porta=e.get("porta", "auto"), baud=e.get("baud", 115200),
                       reenvio_s=e.get("reenvio_s", 0.3))


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = sys.argv[1:]
    if args and args[0].lower() == "wifi":
        alerta = AlertaESP32WiFi(host=args[1] if len(args) > 1 else "auto")
    else:
        alerta = AlertaESP32(porta=args[0] if args else "auto")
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
            if not alerta.conectado:
                print("    (sem resposta da placa)")
        print("\nFechando: em ~2 s a placa deve piscar azul (sem PC).")
    except KeyboardInterrupt:
        pass
    finally:
        alerta.fechar()
