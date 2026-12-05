// Alarme fisico do detector de risco de colisao (v2_risco_colisao).
//
// O computador roda a visao computacional e manda, pela serial USB (porta COM),
// o nivel de risco mais grave do momento. Esta placa so traduz o nivel em som
// e luz.
//
// Placa: ESP32-S3 N16R8 (core Arduino ESP32 3.x), porta COM (CH343)
// Ligacoes:
//   GPIO5  -> R1 100R -> gate do 2N7000 -> buzzer passivo em +5V (5Vin)
//   GPIO14 -> R3 150R -> LED -> GND
//   GPIO48 -> LED RGB da placa (WS2812)
//
// Protocolo (115200 baud, uma linha por mensagem):
//   PC -> ESP   "N0"  sem risco
//               "N1"  risco medio
//               "N2"  risco alto
//               "N3"  contato
//               "P"   ping (so pede resposta)
//   ESP -> PC   "OK N<n>" a cada nivel recebido; "ALERTA_COLISAO v1" no boot e no ping
//
// Seguranca: o PC reenvia o nivel algumas vezes por segundo. Se nada chegar por
// TIMEOUT_LINK_MS, o alarme e silenciado e o LED RGB pisca em azul: o sistema
// NAO esta monitorando (programa fechado, cabo solto, deteccao travada).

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
String linha;

void tocar(uint32_t freq) {
  if (freq == freqAtual) return;   // evita reiniciar o PWM a cada volta do loop
  ledcWriteTone(PINO_BUZZER, freq);
  freqAtual = freq;
}

void rgb(uint8_t r, uint8_t g, uint8_t b) {
  rgbLedWrite(PINO_RGB, r * BRILHO_RGB / 255, g * BRILHO_RGB / 255, b * BRILHO_RGB / 255);
}

void aplicarNivel(Nivel novo) {
  nivel = novo;
  const Padrao &p = PADROES[nivel];
  rgb(p.r, p.g, p.b);
}

void tratarLinha(const String &cmd) {
  if (cmd == "P") {
    Serial.println("ALERTA_COLISAO v1");
    ultimoContato = millis();
    return;
  }
  if (cmd.length() == 2 && cmd[0] == 'N' && cmd[1] >= '0' && cmd[1] <= '3') {
    Nivel novo = (Nivel)(cmd[1] - '0');
    ultimoContato = millis();
    if (!linkAtivo || novo != nivel) {
      linkAtivo = true;
      aplicarNivel(novo);
    }
    Serial.printf("OK N%d\n", nivel);
  }
}

void lerSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      linha.trim();
      if (linha.length()) tratarLinha(linha);
      linha = "";
    } else if (linha.length() < 16) {
      linha += c;
    }
  }
}

void atualizarSaidas(uint32_t agora) {
  if (!linkAtivo) {
    // Sem PC: silencio, LED externo apagado, RGB piscando azul (1 em 2 s)
    tocar(0);
    digitalWrite(PINO_LED, LOW);
    bool aceso = (agora % 2000) < 150;
    rgb(0, 0, aceso ? 255 : 0);
    return;
  }

  const Padrao &p = PADROES[nivel];
  bool ligado;
  uint32_t freq = FREQ_BUZZER_HZ;

  if (nivel == CONTATO) {
    ligado = true;
    freq = ((agora / 250) % 2) ? FREQ_BUZZER_HZ : FREQ_CONTATO_HZ;  // sirene de 2 tons
  } else if (p.ligado_ms == 0) {
    ligado = false;
  } else {
    ligado = (agora % p.periodo_ms) < p.ligado_ms;
  }

  tocar(ligado ? freq : 0);
  digitalWrite(PINO_LED, (nivel != NENHUM && ligado) ? HIGH : LOW);
}

void setup() {
  Serial.begin(115200);
  pinMode(PINO_LED, OUTPUT);
  ledcAttach(PINO_BUZZER, FREQ_BUZZER_HZ, 8);
  tocar(0);
  rgb(0, 0, 0);

  // Bipe curto de "liguei": confirma que buzzer e LED estao vivos
  tocar(FREQ_BUZZER_HZ);
  digitalWrite(PINO_LED, HIGH);
  delay(80);
  tocar(0);
  digitalWrite(PINO_LED, LOW);

  Serial.println("ALERTA_COLISAO v1");
}

void loop() {
  uint32_t agora = millis();
  lerSerial();

  if (linkAtivo && agora - ultimoContato > TIMEOUT_LINK_MS) {
    linkAtivo = false;           // PC sumiu: deixa de alarmar e sinaliza
    nivel = NENHUM;
  }

  atualizarSaidas(agora);
  delay(5);
}
