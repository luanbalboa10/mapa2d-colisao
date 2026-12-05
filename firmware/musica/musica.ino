// Toca a "Ode a Alegria" (Beethoven, dominio publico) no buzzer passivo.
// O LED acende a cada nota.
//
// Ligacoes: GPIO5 -> 2N7000 -> buzzer (5V) ; GPIO14 -> 150R -> LED

const int PINO_BUZZER = 5;
const int PINO_LED    = 14;

// Frequencias (Hz). Oitava 6: mais perto da ressonancia do buzzer (~2,4 kHz),
// entao soa mais alto.
const uint16_t G5 = 784;
const uint16_t C6 = 1047;
const uint16_t D6 = 1175;
const uint16_t E6 = 1319;
const uint16_t F6 = 1397;
const uint16_t G6 = 1568;

const uint16_t TEMPO_MS = 400;  // duracao de 1 tempo (seminima)

struct Nota {
  uint16_t freq;
  float tempos;  // duracao em tempos
};

const Nota MUSICA[] = {
  // Frase 1
  {E6,1},{E6,1},{F6,1},{G6,1}, {G6,1},{F6,1},{E6,1},{D6,1},
  {C6,1},{C6,1},{D6,1},{E6,1}, {E6,1.5},{D6,0.5},{D6,2},
  // Frase 2
  {E6,1},{E6,1},{F6,1},{G6,1}, {G6,1},{F6,1},{E6,1},{D6,1},
  {C6,1},{C6,1},{D6,1},{E6,1}, {D6,1.5},{C6,0.5},{C6,2},
  // Frase 3
  {D6,1},{D6,1},{E6,1},{C6,1},
  {D6,1},{E6,0.5},{F6,0.5},{E6,1},{C6,1},
  {D6,1},{E6,0.5},{F6,0.5},{E6,1},{D6,1},
  {C6,1},{D6,1},{G5,2},
  // Frase 4
  {E6,1},{E6,1},{F6,1},{G6,1}, {G6,1},{F6,1},{E6,1},{D6,1},
  {C6,1},{C6,1},{D6,1},{E6,1}, {D6,1.5},{C6,0.5},{C6,2},
};

void tocar(const Nota &n) {
  uint32_t duracao = n.tempos * TEMPO_MS;
  uint32_t som = duracao * 9 / 10;  // pequena pausa separa notas repetidas

  ledcWriteTone(PINO_BUZZER, n.freq);
  digitalWrite(PINO_LED, HIGH);
  delay(som);

  ledcWriteTone(PINO_BUZZER, 0);
  digitalWrite(PINO_LED, LOW);
  delay(duracao - som);
}

void setup() {
  Serial.begin(115200);
  rgbLedWrite(48, 0, 0, 0);  // mantem o LED RGB da placa apagado

  pinMode(PINO_LED, OUTPUT);
  ledcAttach(PINO_BUZZER, 1000, 8);
  ledcWriteTone(PINO_BUZZER, 0);
}

void loop() {
  Serial.println("Tocando: Ode a Alegria");
  for (const Nota &n : MUSICA) {
    tocar(n);
  }
  delay(2000);  // pausa antes de repetir
}
