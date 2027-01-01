# Logan Gold

Servicio Python para interpretar señales de Telegram y gestionar órdenes de XAUUSD en una cuenta demo de MT5 con cobertura (hedging).

## Pruebas locales

En un equipo nuevo con Python 3.10 de 64 bits, crea un entorno propio con
`py -3.10 -m venv .venv` e instala las dependencias con
`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.
El BAT da prioridad a `.venv` frente al antiguo `venv`.

En una carpeta nueva, copia `.env.example` a `.env` sin reemplazar archivos
existentes. Configura los datos de Telegram localmente y ejecuta
`.\.venv\Scripts\python.exe -I -B setup_telegram.py` en la terminal del servidor.
El asistente solicita el código de Telegram y, si procede, el segundo factor.
No inicia MT5 ni envía mensajes a los chats. Si queda un archivo
`login_pending.session`, comprueba las sesiones activas en Telegram antes de
reintentar. No compartas archivos de sesión. Usa solo credenciales demo en MT5.

En Windows ejecuta `.\arrancar_bot.bat --check` desde la carpeta del proyecto.
Utiliza el Python del entorno local, carga las dependencias, ejecuta las pruebas y comprueba
la presencia de `.env` y `trading_bot_session.session` sin leerlos. No abre conexiones.
Para el arranque desatendido se requieren ambos archivos. Ejecutar el BAT sin
argumentos inicia el bot y puede enviar órdenes a la cuenta demo.

Desde la raíz del proyecto, con Python 3.10, ejecuta

```powershell
python -B -S -m unittest discover -s tests
```

La suite usa un adaptador simulado y bases SQLite temporales. No requiere instalar dependencias, iniciar MT5 ni abrir Telegram.

## Actualización de una instalación existente

Antes de actualizar otra copia, guarda fuera del repositorio la configuración local y las sesiones que necesites conservar. Git puede retirar los archivos que han dejado de estar versionados. Revoca las sesiones expuestas y sustituye los secretos comprometidos. El historial sigue conteniendo versiones antiguas.

El servicio utiliza las variables locales `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `MT5_ACCOUNT`, `MT5_PASSWORD`, `MT5_SERVER` y `LOGAN_GOLD_CHANNEL_ID`. El destino opcional `ALERT_CHAT_ID` usa Mensajes guardados por defecto.

## Persistencia y recuperación

En demo EUR, `REFERENCE_CAPITAL=1000` limita el saldo usado para calcular el lote
inicial al menor entre el saldo de MT5 y 1.000 €. Es el valor predeterminado
incluso si falta la variable. Se admiten referencias de 200 a 10.000 €.
El límite de cálculo no simula el margen ni limita las pérdidas de la cuenta.

Cada instalación genera su propia base `data/trading_bot.db` al conectar con MT5. Las migraciones de `database/migrations/` se aplican en orden. La base guarda texto de mensajes y datos de la cuenta en claro. Limita el acceso a la carpeta y a sus copias de seguridad.

Antes de procesar señales, el servicio contrasta la cuenta, los tickets y los comentarios de MT5 con SQLite. Si detecta tickets desconocidos o una operación interrumpida con exposición, detiene el procesamiento. Revisa el registro, las posiciones y las pendientes en demo antes de reanudar. No borres la base para resolver una discrepancia.

La recuperación no descarga mensajes perdidos durante una desconexión. La entrada YA permanece sin SL hasta recibir los parámetros. Un cambio explícito del SL puede ampliar la pérdida potencial.
