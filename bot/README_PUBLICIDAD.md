# Publicidad por suscripción

Integrada en el bot existente (mismo proceso, misma base `bot.db`). **No hay un segundo programador**:
los anuncios se publican con el motor de mensajes recurrentes (`recurring_messages` + JobQueue).

## Instalar y ejecutar (Ubuntu)
```bash
sudo apt install -y python3.12 python3.12-venv
cd bot && python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && nano .env      # completar variables
python main.py
```
Servicio systemd: `ExecStart=/ruta/bot/.venv/bin/python /ruta/bot/main.py`, `WorkingDirectory=/ruta/bot`, `Restart=always`.

## Configuración mínima
1. `ADS_TARGET_CHAT_ID`: grupo donde se publica (el bot debe ser miembro con permiso de enviar).
2. `ADMIN_IDS`: quién administra (cada admin debe haber iniciado el bot para recibir avisos).
3. Cada método de pago se activa solo cuando está su credencial (ver `.env.example`); Stars no necesita ninguna.

## Uso
- Clientes: `/start` (si no administran grupos) o `/publicidad`.  Soporte: `/ayuda`, `/help` o la palabra «ayuda».
- Admin: `/panelads` (o botón en `/publicidad`). Precios, planes, métodos y aprobación se editan ahí.

## Mantenimiento
- Copias automáticas diarias en `backups/` (últimas `ADS_BACKUP_KEEP`); también desde Configuración.
- Comprobantes en `receipts/`. Registros en `logs/`.
- Prueba de lógica sin red: `python scripts/test_ads_offline.py`.
