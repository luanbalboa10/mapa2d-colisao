"""
Renderizacao: a vista top-down anotada, o mapa 2D de quadradinhos e o painel final.
"""

import cv2
import numpy as np

FONTE = cv2.FONT_HERSHEY_SIMPLEX

# Tema claro: fundo branco, so os formatos detectados aparecem
COR_FUNDO = (255, 255, 255)
COR_LIVRE = (255, 255, 255)
COR_LINHA = (225, 225, 225)
COR_BORDA = (60, 60, 60)
COR_ROTULO = (70, 70, 70)       # texto sobre o fundo branco
COR_TEXTO = (235, 235, 235)     # texto sobre as faixas pretas do painel
COR_OBJETO = (160, 90, 30)      # preenchimento dos formatos (azul)
COR_CONTORNO = (90, 40, 10)
COR_CAIXA = (0, 120, 255)
COR_FANTASMA = (210, 160, 220)   # lilas: base desatualizada ali (nao conta como ocupado)

# Risco de colisao (BGR): laranja, vermelho, magenta
COR_RISCO = {"medio": (0, 150, 255), "alto": (0, 0, 230), "contato": (200, 0, 200)}
NOME_RISCO = {"medio": "RISCO MEDIO", "alto": "RISCO ALTO", "contato": "CONTATO"}
_PESO = {None: 0, "medio": 1, "alto": 2, "contato": 3}


def cor_ocupacao(fracao):
    """
    Amarelo para celula parcialmente ocupada, vermelho para totalmente ocupada.

    A gradacao importa: a celula de borda, meio ocupada, e exatamente onde a carga
    excede a margem do veiculo -- ela precisa se distinguir do miolo do objeto.
    """
    t = float(np.clip((fracao - 0.0) / 1.0, 0.0, 1.0))
    b = int(40 * (1 - t))
    g = int(210 * (1 - t) + 40 * t)
    r = 255
    return (b, g, r)


def desenhar_mapa(resultado, largura_m, altura_m, lado_celula_px=40, mostrar_grade=True,
                  destaque=None):
    """Desenha o mapa 2D: uma celula = um quadradinho."""
    n_lin, n_col = resultado.matriz.shape
    margem = 34  # espaco para os rotulos em metros

    largura = n_col * lado_celula_px + margem * 2
    altura = n_lin * lado_celula_px + margem * 2
    canvas = np.full((altura, largura, 3), COR_FUNDO, dtype=np.uint8)

    for i in range(n_lin):
        for j in range(n_col):
            x0 = margem + j * lado_celula_px
            y0 = margem + i * lado_celula_px
            x1 = x0 + lado_celula_px
            y1 = y0 + lado_celula_px

            ocupada = resultado.matriz[i, j] > 0
            cor = cor_ocupacao(resultado.fracoes[i, j]) if ocupada else COR_LIVRE
            cv2.rectangle(canvas, (x0, y0), (x1, y1), cor, -1)

            if mostrar_grade:
                cv2.rectangle(canvas, (x0, y0), (x1, y1), COR_LINHA, 1)

    # Celulas ocupadas por objetos em risco de colisao: borda grossa na cor do nivel
    if destaque:
        for (i, j), nivel in destaque.items():
            x0 = margem + j * lado_celula_px
            y0 = margem + i * lado_celula_px
            cv2.rectangle(canvas, (x0 + 2, y0 + 2), (x0 + lado_celula_px - 2, y0 + lado_celula_px - 2),
                          COR_RISCO[nivel], 3)

    # Moldura da area de referencia
    cv2.rectangle(
        canvas,
        (margem, margem),
        (margem + n_col * lado_celula_px, margem + n_lin * lado_celula_px),
        COR_BORDA, 2,
    )

    # Rotulos em metros nos eixos
    passo = max(1, n_col // 6)
    for j in range(0, n_col + 1, passo):
        x = margem + j * lado_celula_px
        metros = j * largura_m / n_col
        cv2.putText(canvas, f"{metros:.1f}", (x - 10, margem - 10), FONTE, 0.38, COR_ROTULO, 1)

    passo = max(1, n_lin // 6)
    for i in range(0, n_lin + 1, passo):
        y = margem + i * lado_celula_px
        metros = i * altura_m / n_lin
        cv2.putText(canvas, f"{metros:.1f}", (4, y + 4), FONTE, 0.38, COR_ROTULO, 1)

    cv2.putText(canvas, "metros", (largura - 62, altura - 10), FONTE, 0.4, COR_ROTULO, 1)
    return canvas


def desenhar_formas(resultado, px_por_metro, celula_cm=10, mostrar_grade=True,
                    mostrar_caixas=False):
    """
    Vista top-down SEM a imagem real: fundo branco com o formato de cada objeto
    detectado, na escala e posicao exatas da area de referencia. So as formas;
    a caixa orientada fica desligada por padrao.
    """
    h, w = resultado.mascara.shape[:2]
    saida = np.full((h, w, 3), COR_FUNDO, dtype=np.uint8)

    if mostrar_grade:
        passo = max(1, int(round(px_por_metro * celula_cm / 100.0)))
        for x in range(0, w, passo):
            cv2.line(saida, (x, 0), (x, h - 1), COR_LINHA, 1)
        for y in range(0, h, passo):
            cv2.line(saida, (0, y), (w - 1, y), COR_LINHA, 1)

    # Fantasma: chao livre que difere da base porque algo saiu dali depois da
    # captura. Desenhado em lilas, hachurado e sem contar no mapa de ocupacao.
    if resultado.fantasma is not None and resultado.fantasma.any():
        f = resultado.fantasma > 0
        camada = saida.copy()
        camada[f] = COR_FANTASMA
        for k in range(-h, w, 12):
            cv2.line(camada, (k, 0), (k + h, h), (255, 255, 255), 2)
        saida[f] = camada[f]
        ys, xs = np.nonzero(f)
        cv2.putText(saida, "base desatualizada", (int(xs.min()), max(14, int(ys.min()) + 14)),
                    FONTE, 0.45, (120, 60, 140), 1, cv2.LINE_AA)

    # O poligono suavizado de cada objeto, cheio e com contorno escuro: a forma
    # fica nitida, sem a serrilha pixel a pixel da mascara
    if resultado.contornos:
        cv2.drawContours(saida, resultado.contornos, -1, COR_OBJETO, cv2.FILLED,
                         lineType=cv2.LINE_AA)
        cv2.drawContours(saida, resultado.contornos, -1, COR_CONTORNO, 2,
                         lineType=cv2.LINE_AA)

    if mostrar_caixas:
        for caixa in resultado.caixas_orientadas:
            cv2.drawContours(saida, [caixa["pontos"]], 0, COR_CAIXA, 2)
            cm = [d * 100 for d in caixa["dimensoes_m"]]
            texto = f"{cm[0]:.0f}x{cm[1]:.0f}cm"
            x, y = np.min(caixa["pontos"], axis=0)
            y = max(14, y - 6)
            (tw, th), _ = cv2.getTextSize(texto, FONTE, 0.5, 1)
            cv2.rectangle(saida, (x - 2, y - th - 4), (x + tw + 2, y + 4), COR_FUNDO, -1)
            cv2.putText(saida, texto, (x, y), FONTE, 0.5, COR_CAIXA, 1)

    cv2.rectangle(saida, (0, 0), (w - 1, h - 1), COR_BORDA, 2)
    return saida


def desenhar_riscos(img, rastros, riscos, px_por_metro, v_min_cm_s=5.0):
    """
    Sobre a vista de formas (painel 2), no mesmo espaco de pixels da vista top-down:
      - contorno de cada objeto na cor do pior risco em que ele esta;
      - #id e rapidez, e uma seta ate onde ele estara em 1 s se mantiver a velocidade;
      - para cada risco, uma linha entre os dois pontos mais proximos dos objetos,
        com o tempo ate o contato e a folga.
    """
    saida = img
    pior = {}
    for k in riscos:
        for i in (k.a, k.b):
            if _PESO[k.nivel] > _PESO[pior.get(i)]:
                pior[i] = k.nivel

    for r in rastros:
        nivel = pior.get(r.id)
        if nivel:
            cv2.drawContours(saida, r.contornos, -1, COR_RISCO[nivel], 4, lineType=cv2.LINE_AA)
        c = tuple(int(v) for v in np.round(r.centro_m * px_por_metro))
        andando = r.rapidez_cm_s >= v_min_cm_s
        if andando:
            fim = tuple(int(v) for v in np.round((r.centro_m + r.velocidade * 1.0) * px_por_metro))
            cv2.arrowedLine(saida, c, fim, (40, 40, 40), 2, cv2.LINE_AA, tipLength=0.2)
        rotulo = getattr(r, "rotulo", f"#{r.id}")
        if rotulo is None:          # obstaculo do modo qrcode: so o contorno
            continue
        texto = rotulo + (f" {r.rapidez_cm_s:.0f}cm/s" if andando else "")
        (tw, th), _ = cv2.getTextSize(texto, FONTE, 0.5, 1)
        cv2.rectangle(saida, (c[0] - 2, c[1] - th - 4), (c[0] + tw + 2, c[1] + 4), (255, 255, 255), -1)
        cv2.putText(saida, texto, c, FONTE, 0.5, (20, 20, 20), 1, cv2.LINE_AA)

    for k in riscos:
        cor = COR_RISCO[k.nivel]
        cv2.line(saida, k.ponto_a, k.ponto_b, cor, 3, cv2.LINE_AA)
        meio = ((k.ponto_a[0] + k.ponto_b[0]) // 2, (k.ponto_a[1] + k.ponto_b[1]) // 2)
        if k.nivel == "contato":
            texto = "CONTATO"
        elif np.isfinite(k.tempo_s):
            texto = f"{k.tempo_s:.1f}s | {k.folga_cm:.0f}cm"
        else:
            texto = f"{k.folga_cm:.0f}cm"
        (tw, th), _ = cv2.getTextSize(texto, FONTE, 0.55, 2)
        x = int(np.clip(meio[0] - tw // 2, 2, saida.shape[1] - tw - 2))
        y = int(np.clip(meio[1] - 8, th + 2, saida.shape[0] - 4))
        cv2.rectangle(saida, (x - 3, y - th - 4), (x + tw + 3, y + 5), cor, -1)
        cv2.putText(saida, texto, (x, y), FONTE, 0.55, (255, 255, 255), 2, cv2.LINE_AA)
    return saida


COR_ALVO = (40, 160, 40)          # verde: o objeto vigiado (o do QR code)


def desenhar_alvo(img, alvo, pose):
    """
    Modo qrcode, no painel 2: o objeto vigiado pintado de verde (a forma usada
    no calculo -- a mancha, ou o molde quando ele esta encostado em algo) e o
    quadrado do QR com uma marca no lado de cima do codigo.
    """
    if alvo is not None and alvo.contornos:
        camada = img.copy()
        cv2.drawContours(camada, alvo.contornos, -1, COR_ALVO, cv2.FILLED, lineType=cv2.LINE_AA)
        cv2.addWeighted(camada, 0.45, img, 0.55, 0, dst=img)
        cv2.drawContours(img, alvo.contornos, -1, COR_ALVO, 2, lineType=cv2.LINE_AA)
    if pose is not None:
        q = np.round(pose.cantos_px).astype(np.int32)
        cv2.polylines(img, [q.reshape(-1, 1, 2)], True, (0, 90, 0), 2, cv2.LINE_AA)
        cv2.line(img, tuple(int(v) for v in q[0]), tuple(int(v) for v in q[1]), (0, 220, 255), 3, cv2.LINE_AA)
    return img


def desenhar_marcador_camera(img, pose, altura_frame):
    """No painel 1 (camera, ja reduzida): o contorno do QR achado."""
    if pose is None:
        return img
    k = img.shape[0] / float(altura_frame)
    q = np.round(pose.cantos_frame * k).astype(np.int32).reshape(-1, 1, 2)
    cv2.polylines(img, [q], True, (0, 255, 0), 2, cv2.LINE_AA)
    return img


def desenhar_topdown(topdown, resultado, mostrar_contornos=True, mostrar_caixas=True):
    """Vista retificada com o contorno preciso e a caixa orientada de cada objeto."""
    saida = topdown.copy()

    if mostrar_contornos and resultado.contornos:
        cv2.drawContours(saida, resultado.contornos, -1, COR_CONTORNO, 2)

    if mostrar_caixas:
        for caixa in resultado.caixas_orientadas:
            cv2.drawContours(saida, [caixa["pontos"]], 0, COR_CAIXA, 2)
            w, h = caixa["dimensoes_m"]
            centro_px = tuple(np.mean(caixa["pontos"], axis=0).astype(int))
            cv2.putText(saida, f"{w*100:.0f}x{h*100:.0f}cm",
                        (centro_px[0] - 42, centro_px[1]), FONTE, 0.42, COR_CAIXA, 1)

    return saida


def _rotular(img, texto):
    """
    Faixa com o nome da vista ACIMA da imagem.

    Antes a faixa era pintada por cima das primeiras 26 linhas: no painel de
    formas isso escondia os 6 cm do topo da area -- onde estava, justamente, um
    pe entrando -- e no mapa cobria a regua de metros do eixo X.
    """
    faixa = np.zeros((26, img.shape[1], 3), dtype=np.uint8)
    cv2.putText(faixa, texto, (8, 18), FONTE, 0.5, COR_TEXTO, 1)
    return np.vstack([faixa, img])


def _ajustar_altura(img, altura):
    escala = altura / img.shape[0]
    return cv2.resize(img, (max(1, int(img.shape[1] * escala)), altura),
                      interpolation=cv2.INTER_AREA)


def montar_painel(frame_cam, topdown, mapa, altura=520, hud=None, alerta=None):
    """
    Junta as tres vistas lado a lado, com o HUD na faixa inferior. `alerta` e
    (texto, nivel): vira uma faixa colorida acima do HUD.
    """
    vistas = [
        _rotular(_ajustar_altura(frame_cam, altura), "1. CAMERA (area de referencia)"),
        _rotular(_ajustar_altura(topdown, altura), "2. OBJETOS DETECTADOS (vista de cima)"),
        _rotular(_ajustar_altura(mapa, altura), "3. MAPA 2D de ocupacao"),
    ]
    painel = np.hstack(vistas)

    if alerta:
        texto, nivel = alerta
        faixa = np.full((34, painel.shape[1], 3), COR_RISCO.get(nivel, (55, 55, 55)), dtype=np.uint8)
        cv2.putText(faixa, texto, (10, 24), FONTE, 0.7, (255, 255, 255), 2, cv2.LINE_AA)
        painel = np.vstack([painel, faixa])

    if hud:
        faixa = np.full((30, painel.shape[1], 3), (0, 0, 0), dtype=np.uint8)
        cv2.putText(faixa, hud, (8, 21), FONTE, 0.5, (120, 255, 160), 1)
        painel = np.vstack([painel, faixa])

    return painel
