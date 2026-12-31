#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_event.h"
#include "freertos/event_groups.h"


#include "abstractions/abstractions.h"
#include "safe_mode/debug.h"
#include "wdt/wdt.h"
#include "ota/ota.h"
#include "tasks/ota_task.h"
#include "nvs_store/nvs_store.h"
#include "tasks/w_task.h"
#include "tasks/server_task.h"
#include "safe_mode/safe_cmd.h"
#include "wifi/wifi.h"
#include "ble_prov/prov_master.h"
#include "esp_sntp.h"
#include "ble_prov/nimble_gatt.h"

static const char *TAG = "MAIN";

void loop_validation_task(void *pv) {
    mutex_log('I', TAG, "Verifying Boot Integrity...");
    vTaskDelay(pdMS_TO_TICKS(2000)); //10s check. the esp gets 2s of good execution to prove its not on a boot loop
    
    mutex_log('I', TAG, "Device stabilized successfully. Clearing boot tracking metrics.");
    nvs_reset(0);
    esp_err_t ret = esp_ota_mark_app_valid_cancel_rollback(); 
    if (ret != ESP_OK) {
        mutex_log('E', TAG, "Failed to cancel rollback (Normal if running from factory slot). rc=%d", ret);
    }
    vTaskDelete(NULL);
}


bool check_creds(void) {
    return (str_nvs_get("wifi_ssid", wifi_ssid, sizeof(wifi_ssid)) == ESP_OK &&
            str_nvs_get("wifi_pass", wifi_pass, sizeof(wifi_pass)) == ESP_OK &&
            str_nvs_get("server_ip", server_ip, sizeof(server_ip)) == ESP_OK);
}


void app_main(void) {

    //check if we have no boot loops first. secuity checks
    app_evt_group = xEventGroupCreate();
    printMutex = xSemaphoreCreateMutex();

    if(init_nvs() != ESP_OK) {
        mutex_log('E', TAG, "NVS Initialization Faillure. Going to safe mode..." );
        activate_safe_mode();
        return;
    }
  
    if(isBootLoop()) {
        mutex_log('W', TAG, "Boot loop threshold exceeded! Activating Safe Mode.");
        activate_safe_mode();
        return;
    } 
    
    //wifi hardware and event init
    reg_wifi_events();
    init_wifi_hardware();

    xTaskCreatePinnedToCore(loop_validation_task, "LoopValid", 4096, NULL, 1, NULL, 0);

    //Fast path: if we already connected before and the creds are in nvs just send them in
    bool existsCreds = check_creds();

    bool online = false; //if were actually connected to the internet or not

    if(existsCreds) {
        //connecting directly
        mutex_log('I', TAG, "Found NVS Credentials. Connecting directly...");
        wifi_conf(wifi_ssid, wifi_pass);

        EventBits_t bits = xEventGroupWaitBits(app_evt_group, WIFI_CONN_BIT, pdFALSE, pdTRUE, pdMS_TO_TICKS(WIFI_TIMEOUT));
        if(bits & WIFI_CONN_BIT) online = true;
        else {
            mutex_log('W', TAG, "Saved Wi-Fi timed out. Falling back to BLE provisioning...");
        }
    }


    //Slower path fallback: If we dont have anything in NVS then provision over BLE
    if(online == false) {
        xTaskCreatePinnedToCore(wifi_connect_task, "wifiConnect", 4096, NULL, 5, &wifi_task_handle, 1); //connect to wifi
        xTaskCreatePinnedToCore(server_prov_task, "serverConnect", 4096, NULL, 5, &server_ip_handle, 1); //now connect to the server

        //ble check
        if(ble_prov_task() != ESP_OK) {
            mutex_log('E', TAG, "Failed to init NimBLE Provisioning Stack.");
            return;
        }

        //gatekeeper
        mutex_log('I', TAG, "BLE active. Waiting for Wifi BT provisioning...");
        xEventGroupWaitBits(app_evt_group, WIFI_CONN_BIT, pdFALSE, pdTRUE, portMAX_DELAY); //get wifi bit
        str_nvs_set("wifi_ssid", wifi_ssid); //setting and committing changes to nvs because if the bits get set it mneans its successful
        str_nvs_set("wifi_pass", wifi_pass);

        mutex_log('I', TAG, "BLE active. Waiting for Server BT provisioning...");
        xEventGroupWaitBits(app_evt_group, SVR_CONN_BIT, pdFALSE, pdTRUE, portMAX_DELAY);
        //commit to nvs
        str_nvs_set("server_ip", server_ip);
    }

    //connected
    mutex_log('I', TAG, "We are online! Syncing time...");
    sync_time(); //syncing only AFTER we connect

    xTaskCreatePinnedToCore(perform_ota_task, "OtaUpdateTask", 8192, NULL, 2, NULL, 1); //finally running ota


 
}


