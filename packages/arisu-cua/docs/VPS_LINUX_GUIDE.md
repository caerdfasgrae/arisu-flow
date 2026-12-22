# Deploying Arisu Computer Use 2.2 on a Linux VPS (Headless 24/7)

Arisu Computer Use 2.2's **Core Headless** install (`pip install .` without `[hud]`) runs cleanly on inexpensive Ubuntu/Debian VPS instances (e.g., **2 vCPU / 2–4 GB RAM, no GPU**).

## Option 1: Docker Quickstart (Recommended)

```bash
docker build -f Dockerfile.vps -t arisu-cua-vps .
docker run -d --name arisu-vps --restart unless-stopped arisu-cua-vps
```

## Option 2: Native Ubuntu/Debian VPS Setup

```bash
sudo apt-get update && sudo apt-get install -y chromium-browser xvfb xdotool python3.11 python3-venv
git clone https://github.com/caerdfasgrae/arisu-computer-use.git
cd arisu-computer-use
python3.11 -m venv .venv && source .venv/bin/activate
pip install .
```

Start the virtual display and isolated CDP browser:
```bash
Xvfb :99 -screen 0 1280x720x24 &
export DISPLAY=:99
chromium-browser --headless=new --no-sandbox --remote-debugging-port=9222 about:blank &
```

## Connecting Antigravity / Claude / OpenCode via SSH MCP

Point your local MCP client config to run Arisu over SSH:
```json
{
  "mcpServers": {
    "arisu-cua-vps": {
      "command": "ssh",
      "args": ["user@your-vps-ip", "DISPLAY=:99 /path/to/.venv/bin/python -m arisu_cua.server"]
    }
  }
}
```
