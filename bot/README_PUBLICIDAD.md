# Bot de publicidad por suscripción (bot SEPARADO)

Proceso independiente (`ads_bot.py`) con su propio token. Comparte `.env` y la base `bot.db` con el bot
de moderación, igual que `broadcast_bot.py`. El bot de moderación no se modificó en su comportamiento.
**No hay un segundo programador**: los anuncios se publican con el motor de mensajes recurrentes
(`recurring_messages` + JobQueue); cada proceso carga solo sus filas.

## Instalar y ejecutar (Ubuntu)
1. Crea un bot nuevo en @BotFather. Agrégalo al grupo de publicidad como administrador (enviar y borrar mensajes).
2. Agrega al `.env`: `ADS_BOT_TOKEN`, `ADMIN_IDS`, `ADS_TARGET_CHAT_ID`, `ADS_GROUP_NAME` (ver `.env.example`).
3. `pip install -r requirements.txt` y prueba: `python ads_bot.py`
4. Servicio systemd `/etc/systemd/system/ads-bot.service`:
```
[Unit]
Description=Bot de publicidad
After=network.target
[Service]
WorkingDirectory=/ruta/bot
ExecStart=/ruta/bot/.venv/bin/python ads_bot.py
Restart=always
[Install]
WantedBy=multi-user.target
```
`sudo systemctl daemon-reload && sudo systemctl enable --now ads-bot && journalctl -u ads-bot -f`

## Uso
- Clientes: `/start`, `/publicidad`. Soporte: `/ayuda`, `/help` o la palabra «ayuda».
- Admin (`ADMIN_IDS`): `/panelads`. Precios, planes, métodos y aprobación se editan ahí.
- Credenciales de pago: cada método se activa solo cuando está su variable (Stars no necesita ninguna).

## Mantenimiento
Copias diarias en `backups/`; comprobantes en `receipts/`; logs en `logs/`.
Prueba de lógica sin red: `python scripts/test_ads_offline.py`.
