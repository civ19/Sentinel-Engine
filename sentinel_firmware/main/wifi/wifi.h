#include "esp_event.h"
#pragma once

#define WIFI_CONN_BIT (1 << 0)
#define WIFI_TIMEOUT 15000 //15s timeout

extern EventGroupHandle_t app_evt_group;

void reg_wifi_events();
void init_wifi_hardware();
void wifi_conf(const char *dyn_ssid, const char *dyn_pass);



