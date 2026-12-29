[Unit]
Description=Ocean Harness MCP Hub slot @SLOT@
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/ocean_harness/slots/@SLOT@
Environment=PYTHONUNBUFFERED=1
Environment=TMPDIR=/var/tmp
EnvironmentFile=/etc/ocean-harness/hub.env
# Slot overrides (OH_HUB_PORT) are applied after hub.env so they win.
EnvironmentFile=/opt/ocean_harness/slots/@SLOT@/.env.slot
ExecStart=/opt/ocean_harness/slots/@SLOT@/.venv/bin/python -m mcp_hub
Restart=always
RestartSec=3
LimitNOFILE=65535
NoNewPrivileges=true
# Memory guardrail: soft throttle at 192M, hard cap 320M RAM + 128M swap.
MemoryHigh=192M
MemoryMax=320M
MemorySwapMax=128M
KillMode=process
KillSignal=SIGTERM
TimeoutStopSec=320

[Install]
WantedBy=multi-user.target
