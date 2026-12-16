# OpTurize — Sistema IoT para monitoreo y descongestión de destinos turísticos

## Problemática

El turismo en el Perú experimenta una **centralización extrema** en un número reducido de atractivos icónicos (Machu Picchu, Centro Histórico de Lima, Valle Sagrado). Esta sobrecarga genera:
* **Hacinamiento y deterioro:** Desgaste acelerado del patrimonio arqueológico, histórico y reservas naturales al sobrepasar su capacidad de carga admisible.
* **Invisibilidad de destinos secundarios:** Cientos de huacas provinciales, paisajes naturales y sitios culturales alternativos carecen de difusión, afluencia constante e infraestructura de medición.
* **Inequidad económica:** La concentración de ingresos excluye a comunidades locales, artesanos, guías y pequeños negocios de distritos menos promovidos.

## Solución propuesta

**OpTurize** es una solución de Internet de las Cosas (IoT) y analítica predictiva distribuida en 3 niveles:

1. **Monitoreo de aforo no invasivo en tiempo real (Edge):** Dispositivos basados en microcontroladores ESP32 y sensores respetuosos de la privacidad (Edge AI / PIR / Ultrasonidos) instalados en los puntos de acceso a atractivos turísticos.
2. **Control físico y visual en el sitio:** Semáforo LED tricolor indicador de estado de aforo (Libre, Moderado, Lleno), talanquera automática (servomotor), buzzer sonoro y display OLED informativo.
3. **Procesamiento y Analítica (Cloud / Local - AWS):** Ingesta de telemetría vía MQTT/HTTP, almacenamiento de series de tiempo y modelos de Machine Learning que cruzan afluencia histórica con datos climáticos y tráfico local para anticipar picos de saturación.
4. **Persuasión conductual al turista (TanStack Web App):** Plataforma web moderna que notifica el estado en vivo y emplea el **Modelo de Comportamiento de Fogg** ($B = MAP$: Motivación, Habilidad y Disparador) para incentivar activamente el desvío planificado hacia destinos alternativos cercanos.

## Arquitectura del sistema

```mermaid
flowchart TD
    subgraph EdgeLayer["1. Nivel de Dispositivos (Edge Computing)"]
        Sensors["Sensores (HC-SR04 Entrada/Salida, PIR, DHT11)"] -->|GPIO / I2C| ESP["ESP32 DevKit V1 (Controlador Central)"]
        ESP -->|Salidas Digitales / PWM| Actuators["Actuadores:\n- Semáforo Tricolor (LEDs)\n- Talanquera (Servo SG90)\n- Pantalla OLED SSD1306\n- Buzzer Activo"]
        ESP -->|WiFi / LPWAN - MQTT o HTTP| Gateway["Edge Gateway Local"]
    end

    subgraph CloudLayer["2. Plataforma Cloud (Local / AWS)"]
        Gateway -->|Payload JSON Seguro| Broker["Broker MQTT / Ingestion Service"]
        ExternalData["Fuentes Externas:\nClima y Tráfico"] --> Broker
        Broker --> DB[("Base de Datos\n(Aforos & Telemetría)")]
        DB <--> ML["Motor de Machine Learning\n(Predicción de Saturación)"]
    end

    subgraph AppLayer["3. Aplicación y Visualización (TanStack Web)"]
        DB --> API["API RESTful / Microservicios (Backend)"]
        API --> TanStackApp["Frontend Web Moderno (TanStack Router & Query)"]
        TanStackApp --> TouristView["Vista Turista:\nRecomendaciones en tiempo real + Incentivos Fogg"]
        TanStackApp --> AdminView["Dashboard Administrativo:\nMonitoreo de aforo y salud de sensores"]
    end
```

## Especificaciones de hardware (Capa Física)

Diseñado y verificado para simulación en **Wokwi** y prototipado físico sobre **ESP32 DevKit V1**:

| Componente | Tipo | Conexión ESP32 | Voltaje | Función |
| :--- | :--- | :--- | :--- | :--- |
| **HC-SR04 (Sensor A)** | Sensor Ultrasónico | Pin 5 (Trigger), Pin 18 (Echo) | 5V | Detección de paso al ingreso |
| **HC-SR04 (Sensor B)** | Sensor Ultrasónico | Pin 19 (Trigger), Pin 25 (Echo) | 5V | Detección de paso a la salida |
| **DHT11** | Sensor Ambiental | Pin 4 (Datos) | 3.3V | Monitoreo de temperatura y humedad |
| **SSD1306 (128x64)** | Pantalla OLED | Pin 21 (SDA), Pin 22 (SCL) | 3.3V | Despliegue visual local de aforo y clima |
| **LED Verde** | Actuador Visual | Pin 12 (+ Resistencia 220Ω) | 3.3V (GPIO) | Estado: *Acceso Libre* |
| **LED Amarillo** | Actuador Visual | Pin 14 (+ Resistencia 220Ω) | 3.3V (GPIO) | Estado: *Aforo Moderado (Alerta)* |
| **LED Rojo** | Actuador Visual | Pin 27 (+ Resistencia 220Ω) | 3.3V (GPIO) | Estado: *Aforo Máximo Superado* |
| **Servo SG90** | Actuador Mecánico | Pin 13 (PWM) | 5V | Talanquera / Barrera física de control |
| **Buzzer Activo** | Actuador Sonoro | Pin 23 (Digital) | 5V | Alarma sonora al superar aforo máximo |

### Estructura de telemetría (Payload MQTT/HTTP)

```json
{
  "id_dispositivo": "ESP32-GATEWAY-01",
  "conteo_aforo_actual": 38,
  "capacidad_maxima": 50,
  "estado_semaforo": "AMARILLO",
  "deteccion_pir": true,
  "temperatura": 22.4,
  "humedad": 75.0,
  "timestamp": "2026-09-20T16:00:00Z"
}
```

## Estructura del proyecto

```
opturize/
├── docs/                                                 # Documentación académica de laboratorios
│   ├── Laboratorio01.pdf                                 # Propuesta inicial y justificación del proyecto
│   ├── Laboratorio02.pdf                                 # Arquitectura general de 3 capas
│   ├── Laboratorio03.pdf                                 # Diseño físico, sensores y diagrama circuital
│   ├── Laboratorio04.pdf                                 # Complemento del laboratorio de sensores
│   └── Laboratorio05_Diseno_Comunicacion_Inalambrica.md # Diseño de la comunicación inalámbrica y telemetría
├── firmware/                                             # Código embebido ESP32 y simulación Wokwi
│   ├── firmware.ino                                      # Firmware Arduino/C++ para ESP32
│   ├── diagram.json                                      # Esquema circuital de simulación Wokwi
│   └── wokwi.toml                                        # Configuración de simulación Wokwi
├── src/
│   ├── backend/                                          # API REST, broker/cliente MQTT y lógica de datos
│   └── frontend/                                         # Aplicación web interactiva (TanStack Router & Query)
└── README.md                                             # Contexto, arquitectura y guía general del proyecto
```

## Diagrama
![Diagrama del prototipo](./docs/prototipo/protoboard_opturize.svg)


## Prototipo
![Prototipo](./docs/prototipo/foto_prototipo-1.jpg)
![Prototipo](./docs/prototipo/foto_prototipo-5.jpg)
