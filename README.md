# Status Dashboard

Single-file Python status page for ammarateya.com — Claude-status-page styling with per-service 90-day uptime bars, wifi/ethernet detection, and live system metrics.

## Run

```
python3 dashboard.py
```

Listens on `127.0.0.1:3000`. Front it with a reverse proxy for public access.

## Stack
- Python stdlib only (`http.server`)
- Uptime history persisted to `uptime_history.json`
- Service checks: HTTP, TCP, systemd `is-active`
