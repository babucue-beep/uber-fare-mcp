# uber-fare-mcp

MCP server for estimating Uber fares in **India (INR)** across **Moto, Auto, Go, Premier, and XL** with time-of-day surge, live weather impact, and pre-filled Uber ride deep links.

Supports **Streamable HTTP** (`/mcp`, Render-ready with optional Bearer auth) and **stdio** (`--stdio`) transports.

## MCP Tools

| Tool | Description |
| --- | --- |
| `estimate_uber_fare` | Estimates INR fares, trip duration, surge multiplier, weather impact, recommendations, and Uber deep links between two locations. |
| `compare_ride_options` | Compares and ranks ride tiers filtered by passenger count (`sort_by`: `price`, `eta`, or `capacity`), including Uber deep links. |
| `get_weather_for_location` | Fetches live weather and estimated surge/ETA impact for a place name or `lat, lng` coordinates. |
| `estimate_surge_windows` | Forecasts hourly surge multipliers (1–24 hours ahead) combining IST demand curves with hourly weather forecasts. |
| `get_fare_rates` | Returns configured India (INR) ride tier rates, city multipliers, providers, and active server mode. |

## Data Providers

Works out of the box with free, no-key APIs:

- **Geocoding:** OpenStreetMap Nominatim (or pass direct `lat, lng` coordinates)
- **Routing:** OSRM driving API with Haversine distance fallback
- **Weather:** Open-Meteo current weather & hourly precipitation forecast

Optional live estimates:

- **`UBER_SERVER_TOKEN`:** When set (and no manual surge/hour override is passed), `estimate_uber_fare` queries the Uber Price Estimates API (`api.uber.com/v1.2/estimates/price`) and falls back to the local estimator on error.

## Uber Deep Links

Both `estimate_uber_fare` and `compare_ride_options` return a `deep_links` object with properly URL-encoded pickup and drop-off coordinates, `nickname`, and `formatted_address` so the Uber app reliably pre-fills both pins:

```json
{
  "deep_links": {
    "universal_url": "https://m.uber.com/ul/?action=setPickup&pickup%5Blatitude%5D=...&pickup%5Blongitude%5D=...&pickup%5Bnickname%5D=...&pickup%5Bformatted_address%5D=...&dropoff%5Blatitude%5D=...&dropoff%5Blongitude%5D=...&dropoff%5Bnickname%5D=...&dropoff%5Bformatted_address%5D=...",
    "app_url": "uber://riderequest?action=setPickup&pickup%5Blatitude%5D=...&pickup%5Blongitude%5D=...&pickup%5Bnickname%5D=...&pickup%5Bformatted_address%5D=...&dropoff%5Blatitude%5D=...&dropoff%5Blongitude%5D=...&dropoff%5Bnickname%5D=...&dropoff%5Bformatted_address%5D=..."
  }
}
```

## Local Setup (Antigravity `mcp_config.json`)

Add `uber-fare-mcp` to `~/.gemini/antigravity/mcp_config.json` (on Windows: `C:\Users\<user>\.gemini\antigravity\mcp_config.json`):

```json
{
  "mcpServers": {
    "uber-fare-mcp": {
      "command": "C:\\Users\\richa\\.gemini\\antigravity\\scratch\\uber-fare-mcp\\.venv\\Scripts\\python.exe",
      "args": [
        "C:\\Users\\richa\\.gemini\\antigravity\\scratch\\uber-fare-mcp\\server.py",
        "--stdio"
      ],
      "env": {
        "DEFAULT_COUNTRY": "in",
        "TIMEZONE": "Asia/Kolkata"
      }
    }
  }
}
```

> **Windows note:** Save `mcp_config.json` as **UTF-8 without BOM** (PowerShell `Set-Content -Encoding utf8` adds a BOM on Windows PowerShell 5.1, which can break JSON parsing in MCP clients). Restart or reload Antigravity after editing `mcp_config.json` or `server.py`.

## Render Blueprint Deployment

This repo includes a `render.yaml` Blueprint for deploying as a Python web service:

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn server:app --host 0.0.0.0 --port $PORT`
- **Endpoints:** `/mcp` (Streamable HTTP), `/health` (health check), `/` (server metadata)
- **Environment variables:** `PYTHON_VERSION` (`3.12.7`), `MCP_API_KEY` (auto-generated Bearer token for `/mcp`), `DEFAULT_COUNTRY` (`in`), `TIMEZONE` (`Asia/Kolkata`), and optional `UBER_SERVER_TOKEN`, `ALLOWED_HOSTS`, and `ALLOWED_ORIGINS`.

## Quick Verification

```powershell
.\.venv\Scripts\python.exe -m py_compile server.py
```
