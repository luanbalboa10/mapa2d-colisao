// Alarme fisico do detector de risco de colisao (v2_risco_colisao).
//
// O computador roda a visao computacional e manda, pelo Wi-Fi (UDP) ou pela
// serial USB (porta COM), o nivel de risco mais grave do momento. Esta placa so
// traduz o nivel em som e luz.
//
// Wi-Fi: copie wifi_config.exemplo.h para wifi_config.h e preencha a rede. A placa
// entra na rede, anuncia-se como "alerta-colisao.local" e escuta UDP na PORTA_UDP.
// Sem conseguir entrar na rede, cria a propria (AP_SSID, IP 192.168.4.1).
//
// Placa: ESP32-S3 N16R8 (core Arduino ESP32 3.x), porta COM (CH343)
// Ligacoes:
//   GPIO5  -> R1 100R -> gate do 2N7000 -> buzzer passivo em +5V (5Vin)
//   GPIO14 -> R3 150R -> LED -> GND
//   GPIO48 -> LED RGB da placa (WS2812)
//
// Protocolo (igual no UDP, porta 4210, e na serial a 115200 baud; uma mensagem por
// pacote / por linha):
//   PC -> ESP   "N0"  sem risco
//               "N1"  risco medio
//               "N2"  risco alto
//               "N3"  contato
//               "P"   ping (so pede resposta)
//               "S"   estado das saidas (diagnostico; nao conta como sinal de vida)
//   ESP -> PC   "OK N<n>" a cada nivel recebido; "ALERTA_COLISAO v2" no boot e no ping
//               "ST N<n> L<link> F<freq buzzer Hz> D<led>" ao "S"
//               (no UDP a resposta volta para o IP/porta de quem mandou)
//
// Seguranca: o PC reenvia o nivel algumas vezes por segundo. Se nada chegar por
// TIMEOUT_LINK_MS, o alarme e silenciado e o LED RGB pisca em azul: o sistema
// NAO esta monitorando (programa fechado, cabo solto, deteccao travada).

#include <WiFi.h>
#include <WiFiUdp.h>
#include <ESPmDNS.h>

#if __has_include("wifi_config.h")
#include "wifi_config.h"
#else
#error "Falta wifi_config.h: copie wifi_config.exemplo.h para wifi_config.h e preencha a rede"
#endif

const char *VERSAO = "ALERTA_COLISAO v2";
const char *NOME_MDNS = "alerta-colisao";   // alerta-colisao.local
const uint16_t PORTA_UDP = 4210;

const int PINO_BUZZER = 5;
const int PINO_LED    = 14;
const int PINO_RGB    = 48;

const uint32_t FREQ_BUZZER_HZ  = 2400;   // ressonancia do buzzer passivo
const uint32_t FREQ_CONTATO_HZ = 2000;   // segundo tom da sirene de contato
const uint32_t TIMEOUT_LINK_MS = 2000;
const uint8_t  BRILHO_RGB      = 40;     // 0-255; o LED da placa ofusca no maximo

enum Nivel : uint8_t { NENHUM = 0, MEDIO = 1, ALTO = 2, CONTATO = 3 };

// Padrao de cada nivel: bipe de `ligado_ms` a cada `periodo_ms`.
// periodo 0 = som continuo; ligado 0 = silencio.
struct Padrao {
  uint16_t ligado_ms;
  uint16_t periodo_ms;
  uint8_t r, g, b;
};

const Padrao PADROES[] = {
  /* NENHUM  */ {  0,    0,   0, 255,   0},  // verde: monitorando, sem risco
  /* MEDIO   */ {100, 1000, 255, 120,   0},  // laranja: bipe por segundo
  /* ALTO    */ {100,  250, 255,   0,   0},  // vermelho: bipe rapido
  /* CONTATO */ {  0,    0, 255,   0, 255},  // magenta: sirene continua
};

Nivel nivel = NENHUM;
uint32_t ultimoContato = 0;     // millis() da ultima mensagem valida
bool linkAtivo = false;
bool somLigado = false;
uint32_t freqAtual = 0;
bool ledAtual = false;
uint32_t inicioNivel = 0;       // o padrao de bipes comeca aqui: 1o bipe imediato
String linha;

WiFiUDP udp;
bool udpAtivo = false;
bool modoAP = false;
bool jaConectou = false;        // depois da 1a conexao, nunca troca para a rede propria
uint32_t inicioWiFi = 0;

void tocar(uint32_t freq) {
  if (freq == freqAtual) return;   // evita reiniciar o PWM a cada volta do loop
  ledcWriteTone(PINO_BUZZER, freq);
  freqAtual = freq;
}

void rgb(uint8_t r, uint8_t g, uint8_t b) {
  rgbLedWrite(PINO_RGB, r * BRILHO_RGB / 255, g * BRILHO_RGB / 255, b * BRILHO_RGB / 255);
}

void led(bool aceso) {
  if (aceso == ledAtual) return;
  digitalWrite(PINO_LED, aceso ? HIGH : LOW);
  ledAtual = aceso;
}

void aplicarNivel(Nivel novo) {
  nivel = novo;
  inicioNivel = millis();
  const Padrao &p = PADROES[nivel];
  rgb(p.r, p.g, p.b);
}

// Trata um comando e devolve a resposta ("" = comando invalido, sem resposta).
String tratarLinha(const String &cmd) {
  if (cmd == "P") {
    ultimoContato = millis();
    return VERSAO;
  }
  if (cmd == "S") {
    char buf[40];
    snprintf(buf, sizeof(buf), "ST N%d L%d F%lu D%d", nivel, linkAtivo, (unsigned long)freqAtual, ledAtual);
    return buf;
  }
  if (cmd.length() == 2 && cmd[0] == 'N' && cmd[1] >= '0' && cmd[1] <= '3') {
    Nivel novo = (Nivel)(cmd[1] - '0');
    ultimoContato = millis();
    if (!linkAtivo || novo != nivel) {
      linkAtivo = true;
      aplicarNivel(novo);
    }
    return String("OK N") + (int)nivel;
  }
  return "";
}

void lerSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      linha.trim();
      if (linha.length()) {
        String resp = tratarLinha(linha);
        if (resp.length()) Serial.println(resp);
      }
      linha = "";
    } else if (linha.length() < 16) {
      linha += c;
    }
  }
}

void lerUDP() {
  if (!udpAtivo) return;
  int tam;
  while ((tam = udp.parsePacket()) > 0) {
    char buf[17];
    int n = udp.read(buf, sizeof(buf) - 1);
    if (n <= 0) continue;
    buf[n] = 0;
    String cmd(buf);
    cmd.trim();
    String resp = tratarLinha(cmd);
    if (resp.length()) {
      udp.beginPacket(udp.remoteIP(), udp.remotePort());
      udp.print(resp);
      udp.endPacket();
    }
  }
}

void iniciarServicos(IPAddress ip) {
  udp.begin(PORTA_UDP);
  MDNS.begin(NOME_MDNS);
  MDNS.addService("alerta-colisao", "udp", PORTA_UDP);
  udpAtivo = true;
  Serial.printf("Wi-Fi pronto: %s  IP %s  UDP %u  (%s.local)\n",
                modoAP ? "rede propria " AP_SSID : "rede " WIFI_SSID,
                ip.toString().c_str(), PORTA_UDP, NOME_MDNS);
}

void iniciarAP() {
  WiFi.disconnect(true);
  WiFi.mode(WIFI_AP);
  WiFi.softAP(AP_SSID, AP_SENHA);
  modoAP = true;
  iniciarServicos(WiFi.softAPIP());
}

// Conexao sem bloquear: o alarme pela serial funciona enquanto o Wi-Fi sobe.
void cuidarWiFi(uint32_t agora) {
  if (modoAP) return;
  bool conectado = WiFi.status() == WL_CONNECTED;
  if (conectado && !udpAtivo) {
    jaConectou = true;
    iniciarServicos(WiFi.localIP());
  } else if (!conectado && udpAtivo) {
    // Caiu a rede: o WiFi reconecta sozinho; os servicos sobem de novo depois
    Serial.println("Wi-Fi caiu, reconectando...");
    udp.stop();
    MDNS.end();
    udpAtivo = false;
  } else if (!conectado && !jaConectou && agora - inicioWiFi > WIFI_TIMEOUT_MS) {
    Serial.printf("Nao entrei na rede \"%s\": criando a rede propria\n", WIFI_SSID);
    iniciarAP();
  }
}

void atualizarSaidas(uint32_t agora) {
  if (!linkAtivo) {
    // Sem PC: silencio, LED externo apagado, RGB piscando azul (1 em 2 s)
    tocar(0);
    led(false);
    bool aceso = (agora % 2000) < 150;
    rgb(0, 0, aceso ? 255 : 0);
    return;
  }

  const Padrao &p = PADROES[nivel];
  bool ligado;
  uint32_t freq = FREQ_BUZZER_HZ;

  if (nivel == CONTATO) {
    ligado = true;
    freq = (((agora - inicioNivel) / 250) % 2) ? FREQ_CONTATO_HZ : FREQ_BUZZER_HZ;  // sirene de 2 tons
  } else if (p.ligado_ms == 0) {
    ligado = false;
  } else {
    ligado = ((agora - inicioNivel) % p.periodo_ms) < p.ligado_ms;
  }

  tocar(ligado ? freq : 0);
  led(nivel != NENHUM && ligado);
}

void setup() {
  Serial.begin(115200);
  pinMode(PINO_LED, OUTPUT);
  ledcAttach(PINO_BUZZER, FREQ_BUZZER_HZ, 8);
  tocar(0);
  rgb(0, 0, 0);

  // Bipe curto de "liguei": confirma que buzzer e LED estao vivos
  tocar(FREQ_BUZZER_HZ);
  led(true);
  delay(80);
  tocar(0);
  led(false);

  Serial.println(VERSAO);

  inicioWiFi = millis();
  if (strlen(WIFI_SSID) == 0) {
    iniciarAP();
  } else {
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);          // sem economia de energia: menos atraso no alarme
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_SENHA);
    Serial.printf("Conectando ao Wi-Fi \"%s\"...\n", WIFI_SSID);
  }
}

void loop() {
  uint32_t agora = millis();
  cuidarWiFi(agora);
  lerSerial();
  lerUDP();

  if (linkAtivo && agora - ultimoContato > TIMEOUT_LINK_MS) {
    linkAtivo = false;           // PC sumiu: deixa de alarmar e sinaliza
    aplicarNivel(NENHUM);
  }

  atualizarSaidas(agora);
  delay(1);   // laco curto: o nivel recebido vira som em ~1 ms
}
