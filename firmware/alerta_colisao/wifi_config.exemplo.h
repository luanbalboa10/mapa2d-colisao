// Configuracao do Wi-Fi da placa. Copie este arquivo para "wifi_config.h" (na mesma
// pasta); o wifi_config.h fica fora do git.
//
// Padrao: a placa cria a propria rede (AP_SSID / AP_SENHA, IP 192.168.4.1) e o PC se
// conecta nela. Ligacao direta, sem roteador; o PC fica sem internet por esse Wi-Fi.
//
// Para usar um roteador, preencha WIFI_SSID/WIFI_SENHA (so redes de 2,4 GHz
// WPA2-Personal; eduroam e redes com login por pagina nao servem). Se a placa nao
// entrar nessa rede em WIFI_TIMEOUT_MS, ela volta a criar a propria rede.

#pragma once

#define WIFI_SSID  ""   // "" = sempre a rede propria
#define WIFI_SENHA ""

#define WIFI_TIMEOUT_MS 20000
#define AP_SSID  "ALERTA_COLISAO"
#define AP_SENHA "colisao123"   // minimo de 8 caracteres
