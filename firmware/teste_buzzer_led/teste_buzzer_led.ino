// Teste do hardware de alerta: buzzer (via 2N7000) e LED.
// Placa: ESP32-S3-DevKitC-1-N16R8V (core Arduino ESP32 3.x)
//
// Ligacoes (conforme o esquematico):
//   GPIO5  -> R1 100R -> gate do 2N7000 (pull-down de 10k) -> buzzer AT-1224 em +5V
//   GPIO14 -> R3 150R -> LED -> GND
//
// BUZZER_ATIVO:
//   true  -> buzzer ATIVO (tem oscilador interno): basta nivel alto fixo.
//            Com PWM ele so faz chiado.
//   false -> buzzer PASSIVO (ex.: AT-1224-TWT-5V-2-R): precisa de onda
//            quadrada (PWM) perto da ressonancia (~2,4 kHz).
const bool BUZZER_ATIVO = false;

const int PINO_BUZZER = 5;
const int PINO_LED    = 14;

const uint32_t FREQ_BUZZER_HZ = 2400;  // ressonancia do buzzer
const uint8_t  RESOLUCAO_PWM  = 8;     // bits

const uint32_t TEMPO_LIGADO_MS   = 200;  // duracao de cada bipe / LED aceso
const uint32_t TEMPO_DESLIGADO_MS = 800; // pausa entre bipes

bool ligado = false;
uint32_t ultimaTroca = 0;

void ligarAlerta() {
  if (BUZZER_ATIVO) {
    digitalWrite(PINO_BUZZER, HIGH);
  } else {
    ledcWriteTone(PINO_BUZZER, FREQ_BUZZER_HZ);  // onda quadrada, duty 50%
  }
  digitalWrite(PINO_LED, HIGH);
}

void desligarAlerta() {
  if (BUZZER_ATIVO) {
    digitalWrite(PINO_BUZZER, LOW);
  } else {
    ledcWriteTone(PINO_BUZZER, 0);  // frequencia 0 = saida parada em nivel baixo
  }
  digitalWrite(PINO_LED, LOW);
}

void setup() {
  Serial.begin(115200);

  // LED RGB (WS2812) da placa, no GPIO48: pode acender sozinho em branco
  // depois de uma queda de energia. Garante que fique apagado.
  rgbLedWrite(48, 0, 0, 0);

  pinMode(PINO_LED, OUTPUT);
  if (BUZZER_ATIVO) {
    pinMode(PINO_BUZZER, OUTPUT);
  } else {
    ledcAttach(PINO_BUZZER, FREQ_BUZZER_HZ, RESOLUCAO_PWM);
  }
  desligarAlerta();

  Serial.println("Teste buzzer + LED iniciado");
}

void loop() {
  uint32_t agora = millis();
  uint32_t espera = ligado ? TEMPO_LIGADO_MS : TEMPO_DESLIGADO_MS;

  if (agora - ultimaTroca >= espera) {
    ultimaTroca = agora;
    ligado = !ligado;

    if (ligado) {
      ligarAlerta();
      Serial.println("BIP");
    } else {
      desligarAlerta();
    }
  }
}
