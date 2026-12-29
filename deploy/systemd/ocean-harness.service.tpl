[Unit]
Description=Ocean Harness (FastAPI) slot @SLOT@
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/ocean_harness/slots/@SLOT@
Environment=PYTHONUNBUFFERED=1
Environment=TMPDIR=/var/tmp
Environment=OH_FIELD_KEY_PATH=/opt/ocean_harness/data/oh_field_key.txt
Environment=OH_TENANT_PLUGIN_DIR=/opt/ocean_harness/data/tenant_plugins
EnvironmentFile=/opt/ocean_harness/.env
# Slot overrides (OH_PORT) are applied after the base .env so they win.
EnvironmentFile=/opt/ocean_harness/slots/@SLOT@/.env.slot
ExecStart=/opt/ocean_harness/slots/@SLOT@/.venv/bin/python -m app.server
Restart=always
RestartSec=3
LimitNOFILE=65535
# Memory guardrail: soft throttle at 600M, hard cap 800M RAM + 256M swap.
MemoryHigh=600M
MemoryMax=800M
MemorySwapMax=256M
# SIGTERM starts in-process drain; SIGKILL only fires at the end of the timeout.
KillMode=process
KillSignal=SIGTERM
TimeoutStopSec=920

[Install]
WantedBy=multi-user.target
