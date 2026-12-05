# Firmware da ESP32-S3: alarme físico

A ESP32 não faz visão computacional: o computador detecta os objetos e calcula o risco
(`v2_risco_colisao`), e a placa recebe o nível de risco pelo **Wi-Fi** (UDP) ou pela USB e o
traduz em som e luz.

| Sketch | Para que serve |
|---|---|
| [`alerta_colisao/`](alerta_colisao/) | **Firmware do sistema.** Recebe o nível de risco do `mapa2d.py` e aciona buzzer, LED e LED RGB. |
| [`teste_buzzer_led/`](teste_buzzer_led/) | Teste de bancada: um bipe e uma piscada por segundo. |
| [`diagnostico_buzzer/`](diagnostico_buzzer/) | Deixa o gate do MOSFET fixo em alto e em baixo para medir com multímetro e varre a frequência do buzzer. |
| [`musica/`](musica/) | Toca a "Ode à Alegria" (Beethoven, domínio público): teste do buzzer com notas. |

## Hardware

Placa ESP32-S3 N16R8 compatível com a DevKitC-1 (conversor USB-serial CH343, LED RGB
WS2812 no GPIO48).

| Sinal | Ligação |
|---|---|
| GPIO5 | R1 100 Ω → gate do 2N7000 (pull-down de 10 kΩ para GND). Dreno no buzzer, fonte no GND |
| Buzzer | Passivo (sem oscilador interno), entre **5Vin** e o dreno, com 1N4148 em antiparalelo (faixa no +5 V) |
| GPIO14 | R3 150 Ω → LED → GND |
| GPIO48 | LED RGB da própria placa |

**O pino 5Vin vem desligado de fábrica nessa placa.** Ele só fornece o 5 V do USB depois de
unir com solda os dois pontos marcados **IN-OUT**, na frente da placa, ao lado dos pinos
10 e 11. Com a ponte feita, não ligue fonte externa no 5Vin com o USB conectado.

## Wi-Fi

Por padrão a placa **cria a própria rede**: `ALERTA_COLISAO`, senha `colisao123`, IP
`192.168.4.1`. Conecte o PC nessa rede: a ligação é direta, sem roteador, e o PC fica sem
internet por esse Wi-Fi (use cabo ou um segundo adaptador se precisar dela).

- Antes de gravar, copie
  [`alerta_colisao/wifi_config.exemplo.h`](alerta_colisao/wifi_config.exemplo.h) para
  `alerta_colisao/wifi_config.h` (fica fora do git). Sem ele o sketch não compila.
- Para usar um roteador, preencha `WIFI_SSID`/`WIFI_SENHA` nesse arquivo (só 2,4 GHz
  WPA2-Personal). Se não entrar na rede em 20 s, a placa volta a criar a própria.
- A placa escuta UDP na porta **4210**. No `config.yaml`: `esp32.transporte: wifi` e
  `host: auto` (o PC tenta 192.168.4.1, broadcast e `alerta-colisao.local`).
- O protocolo pela serial continua funcionando ao mesmo tempo (`transporte: serial`).

## Como gravar

Arduino IDE 2 com o core **esp32 by Espressif 3.x**, placa **ESP32S3 Dev Module**:

- Flash Size: **16MB**
- PSRAM: **OPI PSRAM**
- USB CDC On Boot: **Disabled** (a serial sai pela porta COM)

Use o conector **COM** da placa. Se o upload falhar com "Failed to connect", segure **BOOT**,
aperte e solte **RST**, solte **BOOT** e tente de novo. Feche o Monitor Serial antes de
rodar o `mapa2d.py`: os dois não podem usar a porta ao mesmo tempo.

Pela linha de comando, com o `arduino-cli` que vem no Arduino IDE:

```powershell
arduino-cli compile --upload -p COM18 `
  --fqbn "esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,CDCOnBoot=default" `
  firmware\alerta_colisao
```

## Comportamento do `alerta_colisao`

| Nível recebido | Buzzer | LED (GPIO14) | LED RGB |
|---|---|---|---|
| `N0` sem risco | silêncio | apagado | verde |
| `N1` médio | 1 bipe por segundo | pisca junto | laranja |
| `N2` alto | bipe rápido (4 por segundo) | pisca junto | vermelho |
| `N3` contato | sirene contínua de dois tons | aceso | magenta |
| nada por 2 s | silêncio | apagado | pisca azul (sem PC) |

O padrão de bipes começa no instante em que o nível muda (o 1º bipe sai em ~2 ms). O
comando `S` devolve o estado real das saídas (`ST N<nível> L<link> F<Hz no buzzer> D<LED>`),
para verificar o firmware sem precisar ouvir o buzzer.

Ao ligar, a placa dá um bipe curto para confirmar que buzzer e LED funcionam. Enquanto o
PC não fala com ela (Wi-Fi ainda conectando, `mapa2d.py` fechado), o LED RGB pisca azul.
