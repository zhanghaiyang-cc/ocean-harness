[Unit]
Description=Ocean Harness MCP Zipkit slot @SLOT@
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/ocean_harness/slots/@SLOT@
Environment=PYTHONUNBUFFERED=1
Environment=TMPDIR=/var/tmp
Environment=PATH=/opt/ocean_harness/.venv/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=/opt/ocean_harness/.env.zipkit
# Slot overrides (OH_ZIPKIT_ADMIN_PORT) are applied after .env.zipkit so they win.
EnvironmentFile=/opt/ocean_harness/slots/@SLOT@/.env.slot
ExecStart=/opt/ocean_harness/slots/@SLOT@/.venv/bin/python -m zipkit
Restart=always
RestartSec=3
LimitNOFILE=65535
NoNewPrivileges=true
PrivateTmp=true
MemoryMax=1200M
CPUQuota=200%
TasksMax=256
# Package runners are adopted from state.json by the next slot; keep them alive
# when the management plane stops (KillMode=process).
KillMode=process
KillSignal=SIGTERM
TimeoutStopSec=920

[Install]
WantedBy=multi-user.target
