# Mapa 2D de Ocupação e Risco de Colisão

Projeto acadêmico de visão computacional para detectar objetos em uma área monitorada
por uma câmera fixa e representá-los em um mapa 2D de ocupação. O projeto também explora
o cálculo de risco de colisão entre objetos em movimento.

> **Estado atual:** a versão 1 é a referência estável para detecção de ocupação. A versão
> 2 contém um protótipo de análise de risco, mas essa análise ainda não está conectada ao
> aplicativo principal. Executar `mapa2d.py` na versão 2 mostra o mapa de ocupação, sem
> os alertas de colisão.

## Visão geral

O sistema compara os quadros de uma câmera com uma imagem de referência da área vazia.
Após retificar a perspectiva da área calibrada, a diferença entre a imagem ao vivo e a
referência é processada para separar objetos de sombras e ruído. O resultado é apresentado
como contornos e células ocupadas em uma grade 2D.

A configuração e os dados incluídos foram preparados para a câmera e o local de teste da
equipe. Uma câmera ou posição diferente exige nova calibração e captura de uma imagem base.

## Funcionalidades

- Visualização da câmera e da área de interesse em tempo real.
- Calibração de uma área retangular por seus quatro cantos e correção da perspectiva.
- Captura de uma imagem base do chão vazio.
- Detecção de ocupação com tratamento de sombras, variações de iluminação e ruído.
- Representação da área como grade de células de 10 cm.
- Salvamento do painel e da matriz de ocupação para análise.
- Na versão 2, protótipo de rastreamento de objetos e cálculo de folga, aproximação e
  tempo estimado até o contato.

## Versões

| Pasta | Estado | Conteúdo |
|---|---|---|
| [`v1_mapa_ocupacao/`](v1_mapa_ocupacao/) | Estável/congelada | Mapa 2D de ocupação em tempo real. |
| [`v2_risco_colisao/`](v2_risco_colisao/) | Em desenvolvimento | Código da versão 1 e protótipo de risco em `core/colisao.py`; integração com a interface ainda pendente. |

Cada versão possui seus próprios arquivos de dependências (`requirements.txt`), código,
configuração e dados de calibração. Os detalhes técnicos existentes estão nos
[documentos da versão 1](v1_mapa_ocupacao/README.md) e da
[versão 2](v2_risco_colisao/README.md).

## Estrutura do repositório

```text
mapa2d-colisao-projeto/
├── README.md
├── .gitignore
├── v1_mapa_ocupacao/
│   ├── core/                 # Câmera, detecção de ocupação, renderização e ROI
│   ├── dados/                # Calibração e imagens de referência do teste
│   ├── mapa2d.py             # Aplicativo principal
│   ├── config.yaml           # Parâmetros da versão
│   └── requirements.txt
└── v2_risco_colisao/
    ├── core/                 # Código da versão 1 e protótipo de colisão
    ├── dados/                # Calibração e imagens de referência do teste
    ├── mapa2d.py             # Aplicativo principal (ocupação)
    ├── config.yaml           # Parâmetros da versão
    └── requirements.txt
```

## Requisitos

- Python 3.11 ou superior.
- Câmera compatível com OpenCV.
- Acesso à interface gráfica para as janelas de calibração e visualização.

As dependências Python estão listadas separadamente em cada pasta de versão.

## Instalação e execução

Escolha a versão que deseja executar. O exemplo abaixo usa a versão estável; para testar
a versão em desenvolvimento, substitua `v1_mapa_ocupacao` por `v2_risco_colisao`.

No PowerShell:

```powershell
cd .\v1_mapa_ocupacao
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Descubra o índice da câmera e, se necessário, atualize `camera.indice` no `config.yaml`:

```powershell
python -m core.camera
```

### Usar a calibração incluída

Os arquivos de calibração e imagem base incluídos correspondem à câmera e à posição usadas
pela equipe. Se o equipamento e a montagem forem os mesmos, confira o índice da câmera e
inicie o aplicativo:

```powershell
python mapa2d.py
```

### Calibrar uma câmera ou posição diferente

1. Execute `python calibrar_area.py` e selecione os quatro cantos da área, em sentido
   horário a partir do canto superior esquerdo.
2. Deixe a área completamente vazia e execute `python capturar_base.py`. Pressione
   **Espaço** para capturar a imagem de referência.
3. Execute `python mapa2d.py`.

Como alternativa, `base_da_imagem.py` permite gerar a calibração e a base a partir de uma
foto preparada. Consulte o README da versão escolhida para as instruções detalhadas.

## Controles do aplicativo

| Tecla | Ação |
|---|---|
| `Q` ou `Esc` | Sair |
| `B` | Capturar novamente a imagem base (área vazia) |
| `V` | Conferir o alinhamento da base com a câmera |
| `G` | Mostrar ou ocultar as linhas da grade |
| `M` | Alternar a visualização da máscara de detecção |
| `+` / `-` | Ajustar o limiar de cor |
| `S` | Salvar o painel e a matriz de ocupação |

## Configuração e arquivos gerados

Os parâmetros de câmera, grade, detecção, estabilidade e visualização ficam em
`config.yaml` dentro da pasta de cada versão. As saídas geradas durante a execução ficam
em `dados/saidas/` e não são incluídas no Git.

Os dados de calibração e as imagens base atuais são mantidos no repositório para facilitar
a reprodução do teste original. Eles são específicos do ambiente da equipe; quem usar
outra câmera ou montagem deve gerar os próprios arquivos.

## Desenvolvimento em equipe

- Crie uma branch para cada alteração e abra um Pull Request para revisão antes de integrar
  mudanças à branch principal.
- A versão 1 é uma referência congelada; faça o desenvolvimento funcional na versão 2,
  salvo quando a equipe decidir explicitamente o contrário.
- Descreva no Pull Request como validar a mudança e inclua imagens ou dados de teste
  somente quando forem necessários.
- Não versione ambientes virtuais, caches ou arquivos gerados em `dados/saidas/`; essas
  exclusões já estão no `.gitignore`.

## Próximo passo técnico

Conectar `MonitorColisao` do módulo `v2_risco_colisao/core/colisao.py` ao processamento
em `mapa2d.py` e apresentar os riscos com as funções de renderização já existentes.
Até essa integração ser implementada e validada, a versão 2 não deve ser descrita como um
detector de colisões operacional.

## Licença

Ainda não há um arquivo de licença neste repositório. Como o projeto é desenvolvido em
equipe, a licença deve ser escolhida pelos integrantes antes de reutilização ou
redistribuição por terceiros.
