// Diagnostico do buzzer (GPIO5 -> 2N7000 -> buzzer em +5V).
// Repete em ciclo:
//   Fase 1 (8 s): GPIO5 fixo em HIGH -> MOSFET deve conduzir. LED aceso.
//   Fase 2 (8 s): GPIO5 fixo em LOW  -> MOSFET desligado.     LED apagado.
//   Fase 3 (~8 s): varredura de 1 kHz a 5 kHz no buzzer.       LED piscando.
// Use o multimetro nas fases 1 e 2 (ver tabela no chat).

const int PINO_BUZZER = 5;
const int PINO_LED    = 14;

void fase(const char *nome) {
  Serial.println();
  Serial.println(nome);
}

void setup() {
  Serial.begin(115200);
  pinMode(PINO_LED, OUTPUT);
}

void loop() {
  // Fase 1: gate em nivel alto, estatico
  ledcDetach(PINO_BUZZER);
  pinMode(PINO_BUZZER, OUTPUT);
  digitalWrite(PINO_BUZZER, HIGH);
  digitalWrite(PINO_LED, HIGH);
  fase("FASE 1: GPIO5 = HIGH (MOSFET ligado) - meca agora");
  delay(8000);

  // Fase 2: gate em nivel baixo, estatico
  digitalWrite(PINO_BUZZER, LOW);
  digitalWrite(PINO_LED, LOW);
  fase("FASE 2: GPIO5 = LOW (MOSFET desligado) - meca agora");
  delay(8000);

  // Fase 3: varredura de frequencia
  fase("FASE 3: varredura 1000 a 5000 Hz");
  ledcAttach(PINO_BUZZER, 1000, 8);
  for (uint32_t f = 1000; f <= 5000; f += 250) {
    ledcWriteTone(PINO_BUZZER, f);
    digitalWrite(PINO_LED, !digitalRead(PINO_LED));
    Serial.printf("%u Hz\n", f);
    delay(500);
  }
  ledcWriteTone(PINO_BUZZER, 0);
}
