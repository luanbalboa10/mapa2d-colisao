#!/usr/bin/env python3
"""
Gera o marcador do objeto vigiado, pronto para imprimir em tamanho real.

    python gerar_qrcode.py                      # QR "ALVO" de 15 cm (o padrao do config.yaml)
    python gerar_qrcode.py --texto CARRO1 --lado 18
    python gerar_qrcode.py --aruco 7 --lado 12  # marcador ArUco (marcador.tipo: aruco)

Imprima em 100% / "tamanho real" (sem "ajustar a pagina") e confira o lado com
uma regua: o painel mostra o lado medido pela camera no HUD ("QR ok .. 15cm").

TAMANHO. Com a camera a 2,47 m a imagem tem ~5 px/cm. O QR mais simples
(versao 1: texto curto, ate ~17 caracteres) tem 21 modulos de lado: com 15 cm
cada modulo fica com ~3,5 px, o minimo que se le com seguranca. Menor que
12 cm praticamente nao e lido; texto mais longo aumenta a versao (mais modulos)
e exige um QR maior. O ArUco 4x4 tem so 6 modulos: 10 cm ja bastam.
"""

import argparse
import os
import struct
import zlib

import cv2
import numpy as np

DPI = 300


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--texto", default="ALVO", help="conteudo do QR (igual a marcador.texto no config)")
    ap.add_argument("--lado", type=float, default=15.0, help="lado do codigo impresso, em cm (sem a borda branca)")
    ap.add_argument("--aruco", type=int, default=None, help="gera um ArUco com este id em vez de QR")
    ap.add_argument("--dicionario", default="4X4_50")
    ap.add_argument("--saida", default=None)
    a = ap.parse_args()

    if a.aruco is not None:
        dic = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, f"DICT_{a.dicionario}"))
        n = int(a.dicionario.split("X")[0]) + 2          # modulos com a borda preta
        cod = cv2.aruco.generateImageMarker(dic, a.aruco, n)
        borda_modulos = 1
        nome = f"aruco_{a.dicionario}_id{a.aruco}"
        legenda = f"ArUco {a.dicionario} id {a.aruco} - {a.lado:g} cm"
    else:
        cod = cv2.QRCodeEncoder.create().encode(a.texto)
        # o encoder ja devolve com 1 modulo de borda; tira e recoloca a quiet zone padrao (4)
        ys, xs = np.nonzero(cod == 0)
        cod = cod[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
        n = cod.shape[0]
        borda_modulos = 4
        nome = f"qrcode_{a.texto}"
        legenda = f"QR '{a.texto}' - {a.lado:g} cm ({n} modulos)"
        if a.lado / n * 5 < 3.0:
            print(f"AVISO: {n} modulos em {a.lado:g} cm da ~{a.lado / n * 5:.1f} px por modulo na camera;"
                  " abaixo de 3 a leitura fica instavel. Aumente --lado ou encurte o texto.")

    px_por_cm = DPI / 2.54
    modulo_px = a.lado * px_por_cm / n
    lado_px = int(round(a.lado * px_por_cm))
    img = cv2.resize(cod, (lado_px, lado_px), interpolation=cv2.INTER_NEAREST)
    q = int(round(borda_modulos * modulo_px))
    img = cv2.copyMakeBorder(img, q, q + 60, q, q, cv2.BORDER_CONSTANT, value=255)
    cv2.putText(img, legenda, (q, img.shape[0] - 25), cv2.FONT_HERSHEY_SIMPLEX, 1.0, 0, 2, cv2.LINE_AA)

    saida = a.saida or os.path.join("dados", f"{nome}_{a.lado:g}cm.png")
    os.makedirs(os.path.dirname(os.path.abspath(saida)), exist_ok=True)
    # grava o DPI no PNG (chunk pHYs) para o visualizador imprimir em tamanho real
    ok, buf = cv2.imencode(".png", img)
    dados = bytearray(buf.tobytes())
    ppm = int(round(DPI / 0.0254))
    corpo = b"pHYs" + struct.pack(">IIB", ppm, ppm, 1)
    chunk = struct.pack(">I", 9) + corpo + struct.pack(">I", zlib.crc32(corpo) & 0xFFFFFFFF)
    fim_ihdr = 8 + 25                                    # assinatura + chunk IHDR
    dados[fim_ihdr:fim_ihdr] = chunk
    with open(saida, "wb") as f:
        f.write(dados)
    print(f"Salvo: {saida}  ({legenda}, {DPI} dpi -- imprima em tamanho real)")


if __name__ == "__main__":
    main()
