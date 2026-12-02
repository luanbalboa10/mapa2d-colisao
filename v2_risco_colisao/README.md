# Mapa 2D de Ocupação — Detector de Colisão Logístico

Sistema de visão para portos e ambientes logísticos. Uma câmera USB fixa a **2,47 m do
chão**, filmando a 90° (nadir), observa uma área de referência e produz em tempo real um
**mapa 2D dividido em quadradinhos**, indicando quais células estão ocupadas por veículos,
cargas ou obstáculos.

O princípio é comparativo: uma **imagem base do chão vazio** define o cenário limpo. Cada
frame ao vivo é comparado contra ela, e a diferença vira a grade de ocupação — a fundação
sobre a qual a predição de colisão será construída.

---

## Como usar

Os três passos são executados **nesta ordem**, a partir da pasta do projeto:

```bash
cd C:\Users\Aluno\mapa2d-colisao
```

### 0. Descobrir a câmera (só na primeira vez)

```bash
python -m core.camera
```

Lista os índices disponíveis e a resolução de cada um. Anote o índice da câmera USB 5MP e
ajuste `camera.indice` no `config.yaml`.

> A câmera integrada do notebook costuma ser o índice `0`. Se ela aparecer com resolução
> menor (1280x720), a USB 5MP provavelmente é o índice `1`.

### 1. Calibrar a área de referência

```bash
python calibrar_area.py
```

Clique nos 4 cantos da área no chão, **nesta ordem**: superior esquerdo → superior direito
→ inferior direito → inferior esquerdo. Informe as dimensões reais (default 1,20 x 1,20 m).

Um preview mostra a vista top-down antes de salvar: ela deve sair **reta, sem trapézio**.
Se estiver torta, tecle `R` e refaça.

Gera `dados/calibracao.json`.

### 2. Capturar a imagem base

Com a área **completamente vazia**:

```bash
python capturar_base.py
```

Tecle `ESPAÇO`. O script coleta 30 frames e guarda a **mediana por pixel** — assim o ruído
do sensor some e qualquer objeto que atravesse a cena durante a captura é descartado.

Gera `dados/base_topdown.png`.

### Alternativa aos passos 1 e 2: base a partir de uma foto

Se você já tem uma foto do chão vazio (frame inteiro da câmera) com a área marcada por
uma **linha vermelha**, coloque-a em `dados/base_camera.png` e rode:

```bash
python base_da_imagem.py
```

O script acha os 4 cantos pela linha vermelha, apaga a linha (inpainting) e gera
`dados/calibracao.json` e `dados/base_topdown.png` — sem câmera e sem cliques. Confira o
resultado em `dados/base_preview.png`. A câmera precisa estar **exatamente na mesma
posição** em que a foto foi tirada. Para acertar isso, rode:

```bash
python alinhar_camera.py
```

Ele sobrepõe a foto ao vídeo ao vivo e mede o desalinhamento: mova a câmera até o
quadrilátero amarelo coincidir com o verde e o erro ficar verde (≤ 4 px).

### 3. Rodar o mapa 2D em tempo real

```bash
python mapa2d.py
```

Três vistas lado a lado: a câmera com a área marcada, a vista top-down retificada com os
contornos dos objetos, e o mapa 2D de células.

| Tecla | Ação |
|-------|------|
| `Q` / `ESC` | sair |
| `B` | recapturar a base ao vivo (área precisa estar vazia) |
| `V` | conferir se a base ainda bate com o que a câmera vê |
| `G` | liga/desliga as linhas da grade |
| `M` | alterna entre máscara limpa e máscara crua (diagnóstico de limiar) |
| `+` / `-` | ajusta o limiar de cor (menos / mais sensível) |
| `S` | salva o painel em PNG e a matriz de ocupação em CSV |

---

## Como a detecção funciona

O desafio real não é ver que algo mudou — é **separar objeto de sombra**, senão a sombra da
empilhadeira vira carga fantasma no mapa. Por isso a comparação é feita em **CIELAB**, onde
luminosidade (L) e cromaticidade (a, b) ficam em eixos independentes:

| Evidência | Assinatura | Tratamento |
|-----------|-----------|------------|
| Objeto real | muda a cor (a, b) e/ou escurece muito além da faixa de sombra | detectado |
| Sombra | muda L proporcionalmente (mais escuro **ou mais claro**) e **preserva** a e b | rejeitado |
| Aresta nítida | contorno que a base não tinha (`d_grad` ≥ 80) | é objeto, mesmo com cara de sombra |
| Fantasma | difere da base, mas ao vivo é chão e o contorno está **só na base** | não conta; base corrigida |

Depois vêm a limpeza morfológica (abrir → fechar) e o descarte de componentes menores que
`area_minima_cm2` (6 cm², para uma caneta ainda passar). O miolo de cada objeto é
preenchido — num objeto claro sobre piso claro, muitas vezes só a borda passa no limiar.
Por fim, a máscara é fatiada em blocos de 40x40 px (400 px/m) — cada bloco é uma célula de
10 cm — e a célula entra no mapa se a fração ocupada atingir `fracao_minima` (3%).

Antes da comparação, o frame ao vivo passa por uma **compensação de exposição e balanço de
branco** (ganho em L, deslocamento em a e b, estimados pela mediana do chão). Isso deixa
usar limiares baixos sem que o ajuste automático da câmera acenda o mapa inteiro.

### Histerese espacial: o miolo do objeto claro

Um pixel acima do limiar é **semente**; um pixel acima de `limiar_fraco` × limiar (0,5) só
entra se estiver **ligado** a uma semente — como no detector de bordas de Canny. Antes era
um limiar simples, e uma caixa clara de 40 x 30 cm sobre piso claro era detectada em
**0%**: só a borda fina passava, e a abertura morfológica a apagava antes de o
preenchimento poder usá-la. Agora: **91–100%**. No piso vazio o score tem mediana 0,15 e
p99,9 de 0,45, então a 0,5 passam só pixels soltos, sem semente por perto.

### Sombra nos dois sentidos, e a aresta que separa sombra de objeto

A sombra que estava **na base** e sumiu deixa o chão *mais claro* que a referência, com a
mesma cor — e acendia como objeto (medido: 8 células com a área vazia, porque a base foi
capturada com alguém sentado ao lado). A regra de sombra agora vale nos dois sentidos.

Só que "mais claro, mesma cor" também descreve **caixa ou palete branco** — tratar isso
como sombra derrubou a caixa branca de 91% para 3%. O que separa os dois é físico: **sombra
muda a luz do chão, não cria contorno**. Medido nesta câmera:

| | Nitidez da borda (`d_grad`) |
|---|---|
| Ruído do piso | p99,9 = 11 |
| Penumbra de sombra lançada 30% / 50% | máx 36 / 59 |
| Sombra real que sumiu | máx 34 |
| A4 branco sem aresta | p90 100 |
| Caixa branca / cinza clara | p90 ~300 |

Uma região com assinatura de sombra cuja borda é **majoritariamente** nítida
(`d_grad` ≥ `limiar_gradiente` = 80) é objeto. "Majoritariamente" importa: a sombra de uma
empilhadeira encosta nela de um lado — ali a borda é nítida — mas o resto é penumbra.

O limiar de gradiente antigo (30) ficava **abaixo** da penumbra: a borda da sombra virava
semente, formava um anel, o preenchimento fechava o anel e uma sombra de 50% acendia 15
células. E `razao_sombra_max` passou de 0,92 para 0,945: sobrava uma fatia de penumbra que
não era sombra e já passava em `limiar_lum`. O platô onde todos os testes passam é estreito
(0,94 a 0,95); acima disso um objeto "da cor do piso, 4% mais escuro" vira sombra.

### Fantasmas: quando a base fica desatualizada

Se algo estava no chão quando a base foi capturada e depois saiu (cadeira empurrada, caixa
retirada), ali o chão está livre mas difere da referência. O discriminador é **onde está a
aresta**: um objeto real tem contorno no frame **ao vivo**; um fantasma tem contorno só na
**base** (o do objeto que saiu), e ao vivo ali é chão contínuo. Com uma cadeira arrastada,
a borda da região detectada se dividiu limpa entre as duas coisas.

Candidato a fantasma é o que foi detectado, tem cara de chão ao vivo, não tinha na base e
está longe de aresta ao vivo. Confirma se, na borda dele, aresta só-na-base supera aresta
ao vivo — descontando a borda que encosta em algo que está lá agora (a cadeira na posição
nova, colada na antiga). Isso protege o caso perigoso: uma caixa branca colocada
**exatamente** onde havia um objeto escuro tem cara de chão, mas tem contorno ao vivo, e
continua objeto (testado: 100%).

O fantasma **não conta** no mapa de ocupação e aparece em **lilás hachurado** no painel 2
("base desatualizada"). Depois de `curar_fantasmas_s` (2 s), a base é corrigida sozinha
naquele pedaço. O "chão" para essa decisão vem de um modelo do piso tirado da base: cor
dominante e brilho local, estimado só com pixels confiavelmente piso — uma versão anterior
deixava o assento marrom da cadeira puxar a referência para 153 onde o chão tinha 199.

### Verificações automáticas

Três falhas desta sessão eram **silenciosas** — o mapa parecia funcionar enquanto estava
errado. Cada uma virou uma verificação:

- **Taxa de quadros medida, nunca presumida.** A câmera entregava **3 FPS** a 1080p
  enquanto `CAP_PROP_FPS` dizia 0.0 e o HUD anunciava 26 (o loop girava sobre o mesmo
  quadro repetido). A causa era a ordem das chamadas: o fourcc precisa ser a **última**
  propriedade definida, e `CAP_PROP_FPS` depois dele derruba o MJPG para YUY2. O
  `core/camera.py` agora mede as duas ordens e fica com a melhor (3 → 30 FPS). O HUD
  mostra `cam` e `loop` separados, com aviso `<< CAMERA LENTA` abaixo de `fps_minimo`.
- **Resolução da calibração.** `calibracao.json` grava a resolução em que os cantos foram
  medidos. Se a câmera voltar em outra resolução de mesma proporção, os cantos são
  reescalados; se a proporção mudar, o app para e pede recalibração.
- **Base conferida no boot e com a tecla `V`.** Por alinhamento ECC: se a câmera saiu do
  lugar, diz quantos centímetros; se a correlação é baixa, diz que é inconclusivo (objeto
  na área ou base de outro lugar) em vez de fingir certeza.
- **Movimento durante a captura da base.** A mediana descarta quem só passa, mas não quem
  fica quase parado — um pé apoiado na borda vira fantasma. `capturar_base.py` avisa onde
  algo se mexeu (pixel fora da mediana em mais de 20% dos quadros) e guarda a base
  anterior em `dados/base_topdown_anterior.png`.

### Tela estável e fluida

**Pisca-pisca com a área vazia.** Medido: o mapa trocava ~22 vezes por segundo entre aceso
e apagado sem ninguém na área. Não era aleatório — eram dois objetos reais na beira do
limiar (uma perna de cadeira entrando 2 cm pela borda; a lasca de um fantasma). Três
mecanismos amplificavam isso:

- a célula acende com 3% (48 px) e apagava abaixo de 1,8% (29 px); a borda de um objeto
  fino tremendo 1–2 px em cima da divisa entre células passa pelos dois. Agora a célula
  **acende na hora** e só apaga depois de `retencao_s` (0,2 s) abaixo do limiar — nenhum
  atraso para o que aparece, um rastro curto quando algo sai;
- cada falha de um quadro **zerava a idade** do objeto na confirmação temporal, e a volta
  exigia mais 3 quadros: 13% de falhas viravam 40% de ausência. Agora a idade sobrevive a
  até 2 quadros de falha, e um objeto já confirmado precisa só de metade da área mínima;
- célula acesa sem forma no painel 2: a suavização do contorno apagava componentes
  pequenos que ainda acendiam célula. Agora toda máscara ganha forma.

Resultado: com a base recapturada e a área vazia, **0 trocas em 30 s**.

**O painel 3 saía da tela.** Com o Windows em escala de 125%, o OpenCV desenhava num
espaço de 1536 px e o painel tem 1964 px — o mapa ficava inteiro fora. O app agora roda
com consciência de DPI (pixels reais) e encaixa o painel na área útil da tela
(`escala_painel: auto`), já montado no tamanho final.

**Detecção e desenho em paralelo.** Em série, desenhar (~15 ms) somava com detectar
(~35 ms). A detecção roda numa thread própria e a tela desenha o último resultado pronto;
só quadros **novos** da câmera são processados (antes, um `absdiff` do quadro 1080p inteiro,
9 ms, decidia isso — e quando não era novo, o mesmo quadro era reprocessado). O OpenCV usa
2 threads: com as 16 padrão, em imagens de 480x480, era 52 ms por quadro contra 37.

**Notebook na bateria.** Medido nesta máquina: fora da tomada, o mesmo processamento fica
**2,5x mais lento** (37 → 95 ms por quadro) e até a câmera cai de 30 para 15 FPS, porque a
decodificação do MJPG 1080p também usa CPU. O app detecta e avisa no terminal e no HUD
(`<< NA BATERIA`). Para tempo real: na tomada, modo de energia "Melhor desempenho".

**Base curada vai para o disco.** A cura de fantasma corrigia a base só em memória; a cada
vez que o app abria, o fantasma voltava — e o rejunte que o objeto escondia aparecia como
"aresta nova" na borda da cura, piscando. Ao sair, se houve cura, a base corrigida é salva
(a anterior fica em `dados/base_topdown_anterior.png`). O remendo da cura usa a mediana dos
últimos 9 quadros, não um quadro só.

O HUD mostra **três** taxas: `cam` (quadros entregues pela câmera), `deteccao` e `tela`.
A cada 5 s o terminal registra as três e o tempo de detecção e de desenho.

### Por que não há filtro temporal por pixel

A escolha natural seria exigir que o pixel persista por vários frames para contar como
ocupado. Foi testado e **não funciona aqui**, nos dois sentidos:

- exigir persistência **erode o veículo em movimento** — a cada quadro ele ocupa pixels
  diferentes, então o contorno encolhe justamente enquanto ele se move;
- relaxar para a união deixa um **rastro** do caminho já percorrido (medido: um objeto de
  30 cm aparecia com 49 cm).

Ambos mentem exatamente quando o mapa mais precisa estar certo. E acabou sendo
desnecessário: a abertura morfológica com o filtro de área já segura ruído gaussiano
**até sigma=20 sem uma única célula falsa**.

O que existe é uma **confirmação por objeto** (`persistencia_frames`): uma mancha só entra no
mapa depois de aparecer em 3 quadros seguidos na mesma região (com folga de
`movimento_max_cm` por quadro). O objeto confirmado sai com a forma **inteira** do quadro
atual — sem erosão e sem rastro (medido: caixa de 20 cm a 4,5 m/s, 21 x 21 cm em todos os
quadros). Isso elimina as manchas que piscam um quadro só.

### Luz local: faixas de lâmpada, reflexos, luz de janela

A compensação global de exposição não alcança variações de luz em **parte** do piso — as
faixas que lâmpadas fluorescentes/LED criam em câmeras de obturador rolante, reflexos, sol
entrando pela janela numa hora diferente da foto base. `compensacao_local_cm` estima um
campo de luz suave (mediana larga da razão vivo/base, ignorando pixels que mudaram de cor)
e a diferença de luminosidade passa a ser o **mínimo** entre a comparação global e a local:
a correção local só pode *reduzir* uma diferença, nunca criá-la — senão a borda nítida de
uma sombra viraria um anel falso.

A cintilação real acontece na célula parada em cima do limiar, então é lá que ela se
resolve — por **histerese**: a célula acende em `fracao_minima` e só apaga abaixo de
`fracao_minima × histerese`. O contorno do objeto fica intacto.

### Precisão medida

Com a câmera real a **30 FPS** e a configuração atual, testes da bateria de regressão
(objetos sintéticos colados sobre a base real, mais frames reais gravados):

| Teste | Resultado |
|-------|-----------|
| Área vazia, frames reais | **0** células falsas |
| Sombra real que sumiu (pessoa saiu de perto) | **0** células |
| Sombra lançada 30% e 50%; sombra que sumiu 30% e 50% | **0** células |
| Caixa branca, cinza clara, cinza escura, clara colorida, palete, A4 branco | **100%** cobertos |
| Caixa branca colocada onde havia um objeto escuro na base | **100%** (não vira fantasma) |
| Objeto arrastado 20 cm depois da captura | posição nova 100%, antiga 4% |
| Cadeira real empurrada | pegada antiga corrigida sozinha em 2 s; fica só a cadeira |
| Câmera / processamento | 30 FPS de quadros distintos / ~23 ms por quadro |

Duas medições anteriores **não valiam**: os "60 frames sem falso positivo" foram feitos com a
câmera presa em 3 FPS (eram ~3 quadros repetidos), e as "14 células falsas" seguintes eram
**pessoas em pé dentro da área**. Por isso a bateria agora conta quadros distintos e as
imagens de cada caso foram conferidas.

Limite conhecido: um objeto claro, da cor do piso, que entra numa região que estava
**sombreada na base** e com parte da borda colada em algo escuro da base pode ser lido como
"sombra que sumiu" (caso sintético: 21% detectado).

Simulação anterior (400 px/m), objetos desenhados na foto base:

| Teste | Resultado |
|-------|-----------|
| Caneta escura 14 x 1 cm | detectada, 2 x 14 cm |
| Caneta branca 14 x 1 cm | detectada, 2 x 15 cm |
| Folha A4 branca | detectada, 31 x 22 cm |
| Caixa bege clara 20 x 20 cm | detectada, 21 x 21 cm |
| Sombra escurecendo 30% | 0 células — rejeitada |
| Exposição ±12% / ruído sigma=20 / câmera 4 px desalinhada | 0 células falsas |
| Processamento | ~25 ms/frame |

Medição anterior (200 px/m, antes do ajuste de sensibilidade), validado contra objetos de dimensão conhecida projetados no chão real da câmera:

| Teste | Resultado |
|-------|-----------|
| A4 parado (21,0 x 29,7 cm) | 22,5 x 31,5 cm — desvio +1,5 / +1,8 cm |
| A4 a 35° | 23,1 x 31,9 cm — desvio +2,1 / +2,2 cm |
| Palete (60 x 40 cm) | 62,0 x 41,5 cm — desvio +2,0 / +1,5 cm |
| Veículo a 9 cm/frame | 31 x 51 cm estável em todos os frames (sem erosão, sem rastro) |
| Área vazia, ruído sigma=20 | 0 células falsas de 144 |
| Sombra escurecendo 30% | 0 células — rejeitada |
| Processamento | 1,95 ms/frame (~513 FPS; a câmera é o gargalo) |

O viés é sistemático, de cerca de **1 cm por lado**, e sempre **para mais** — o lado seguro
num detector de colisão. Vem do desfoque de entrada; `deteccao.desfoque: 1` elimina quase
todo ele, ao custo de menos tolerância a ruído com a câmera real.

---

## Ajustes (`config.yaml`)

| Sintoma | O que mexer |
|---------|-------------|
| Células acendem com a área vazia | aumente `limiar_cor` (ou tecle `-`... `+` no modo ao vivo) e `area_minima_cm2` |
| Objeto não é detectado | diminua `limiar_cor`, aumente `peso_gradiente` |
| Sombra está sendo detectada | confira `sombra_simetrica: true`; amplie `razao_sombra_min` (não passe `razao_sombra_max` de 0,95) |
| Objeto claro/neutro some | baixe `limiar_gradiente` (mas fique acima de ~60, a penumbra) |
| Silhueta lilás "base desatualizada" | normal: algo saiu dali. Some sozinha em `curar_fantasmas_s`, ou tecle `B` |
| HUD mostra `<< NA BATERIA` / tudo lento | ligue o notebook na tomada (fora dela fica ~2,5x mais lento) |
| HUD mostra `<< CAMERA LENTA` na tomada | outra porta USB (3.0), cabo mais curto, ou resolução menor |
| Células piscam | aumente `estabilidade.retencao_s` (ex. 0,3); confira se a base está atual (tecla `V`) |
| Painel não cabe / muito pequeno | `exibicao.escala_painel`: `auto` encaixa na tela; um número fixa a escala |
| Contorno muito folgado | reduza `deteccao.desfoque` para `1` |
| Quer margem de segurança | defina `margem_seguranca_cm` (dilata o contorno de propósito) |
| Mapa grosseiro ou fino demais | mude `grade.celula_cm` (10 cm → 12x12 células numa área de 1,20 m) |

Trocar `celula_cm` ou `px_por_metro` exige **recalibrar e recapturar a base**.

---

## Estrutura

```
mapa2d-colisao/
├── config.yaml           # único ponto de ajuste
├── calibrar_area.py      # PASSO 1
├── capturar_base.py      # PASSO 2
├── alinhar_camera.py     # guia para reposicionar a câmera na posição da foto base
├── base_da_imagem.py     # alternativa aos passos 1 e 2: calibra e gera a base a partir de uma foto
├── mapa2d.py             # PASSO 3 — loop em tempo real
├── core/
│   ├── camera.py         # captura USB em thread, sem lag acumulado
│   ├── roi.py            # homografia + warp top-down
│   ├── ocupacao.py       # diferença base × vivo + grade de ocupação
│   └── render.py         # painéis e desenho do mapa 2D
└── dados/
    ├── calibracao.json   # gerado no passo 1
    ├── base_topdown.png  # gerado no passo 2
    └── saidas/           # screenshots e CSVs da tecla S
```

## Saída para a próxima etapa

`DetectorOcupacao.detectar()` devolve um `ResultadoOcupacao` com:

- `.matriz` — grade `(n_lin, n_col)` uint8: 0 livre, 1 ocupada
- `.fracoes` — fração ocupada de cada célula (float)
- `.contornos` — polígonos precisos dos objetos
- `.caixas_orientadas` — centro, dimensões em metros, ângulo e área de cada objeto
- `.fantasma` — máscara das regiões onde a base está desatualizada (já fora da `.matriz`)

A **caixa orientada** é o que vai revelar, na etapa de colisão, a carga que ultrapassa as
margens do veículo: ela acompanha a rotação real, ao contrário de um bounding box alinhado
aos eixos.

## Requisitos

Python 3.11, OpenCV, NumPy, PyYAML — já instalados nesta máquina.
Caso precise em outra: `pip install -r requirements.txt`
