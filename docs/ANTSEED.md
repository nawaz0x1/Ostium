# Deploy an Antseed Seller on the AWS Server (Full Setup)

This is the complete, tested runbook for selling AI services on the **Antseed network** from the
same EC2 server that runs Ostium. It covers Node/CLI setup, identity, wiring **Ostium gateway** as
the upstream, provider/service config, Base ETH registration, AWS ports, systemd service,
reachability verification and troubleshooting.

> **Terms of use:** Antseed is for providers adding value on top of AI models (managed products,
> TEE inference, domain solutions, fine-tuned/self-hosted models) — **not raw resale of API keys or
> subscription access**. The `claude-code`/`claude-oauth`/`openai-responses` plugins are for local
> testing only. You are responsible for complying with your upstream provider's terms.

---

## 1. Prerequisites

- Linux server with public IP (Elastic IP recommended), ideally the Ostium EC2 server.
- **Node.js 20+** (this server uses nvm Node `v26.x`; note the nvm `bin` path for systemd below).
- **Antseed CLI:** `@antseed/cli`.
- **Ostium running** locally: gateway `http://127.0.0.1:3000`, webapp `http://127.0.0.1:3001`.
- **A dedicated seller wallet key** (EVM private key) with a small amount of **ETH on Base** for
  gas (registration ~0.0000012 ETH; keep >0.00005 ETH for advertising; ~0.0005 ETH recommended;
  optional self-refuel threshold). Staking ANTS is optional.
- **Inbound ports open:** **UDP 6881** (DHT) and **TCP 6882** (buyer connections).
- **Public address:** `<Elastic-IP-or-domain>:6882`.

### Terms / safety
- Use a dedicated seller key, not your main wallet key.
- Never paste the private key into chat, logs, git or shell history.
- Keep secrets in `~/.config/antseed/env` (`chmod 600`); never commit them.

---

## 2. Install Node.js 20+ and Antseed CLI

Check versions:

```bash
node -v
npm -v
antseed --version 2>/dev/null || echo "antseed not installed"
```

If Node < 20 on Amazon Linux (one option):

```bash
curl -fsSL https://rpm.nodesource.com/setup_20.x | sudo -E bash -
sudo dnf install -y nodejs
```

(or use nvm, which installs Node under `~/.nvm/versions/node/<ver>/bin`).

Install CLI:

```bash
sudo npm install -g @antseed/cli
antseed --version
```

If using nvm and `antseed` command is not found under systemd later, remember:

```bash
command -v node
command -v antseed
# Example: /home/ec2-user/.nvm/versions/node/v26.15.1/bin/antseed
```

---

## 3. Identity and secret env file (do not print key)

Create secure env directory/file:

```bash
mkdir -p ~/.config/antseed
chmod 700 ~/.config/antseed
nano ~/.config/antseed/env
chmod 600 ~/.config/antseed/env
```

Put **plain** `KEY=value` lines in the file (systemd `EnvironmentFile` format; no `export`):

```text
ANTSEED_IDENTITY_HEX=<64-hex-char-private-key>
OPENAI_API_KEY=sk-ost-...
```

Load safely in your shell (no echo of values):

```bash
set -a
source ~/.config/antseed/env
set +a
test -n "${ANTSEED_IDENTITY_HEX:-}" && echo "identity key loaded"
test -n "${OPENAI_API_KEY:-}" && echo "OpenAI key loaded"
```

Create/check identity & wallet address:

```bash
antseed seller status
```

Save the printed **Wallet address** — this is where you send **ETH on Base** and receive **USDC**.
Do not share the private key.

### Change seller display name

Default display name looks like `antseed-neon-otter-44f4`. Set a custom name:

```bash
antseed config set identity.displayName "Quantflow"
antseed config show | head -8
sudo systemctl restart antseed-seller
```

The display name is shown to buyers and published in peer metadata; after changing it, restart
the seller so the new metadata is announced.

---

## 4. Wire your Ostium gateway as upstream (Option A)

Antseed runs on the same EC2 instance, so use loopback (no `/v1` suffix):

```text
base URL: http://127.0.0.1:3000
plugin:   openai
```

### 4.1 Create an Ostium API key
Open your Ostium dashboard (`http://<server>:3001/app` or your domain) → **API Keys** → create a
key named e.g. `Antseed seller`. Leave model allowlist blank (or include both models) and copy the
`sk-ost-...` secret into `~/.config/antseed/env` as `OPENAI_API_KEY=`.

Make sure the Ostium account/key can call the models:
- If Ostium live billing is enabled, ensure the user has credit balance.
- If Ostium **shadow billing** is enabled (red top bar), usage is metered but not deducted.
- Verify from server:

```bash
curl -s http://127.0.0.1:3000/v1/models \
  -H "Authorization: Bearer $OPENAI_API_KEY" | head -c 300
echo
```

### 4.2 Remove old providers (if any)

Inspect config:

```bash
antseed config seller show
```

Remove old providers (use exact names shown in your config):

```bash
antseed config seller remove-provider Quantflow
antseed config seller remove-provider inference
```

If it refuses because services exist, remove services first:

```bash
antseed config seller remove-service <provider> <serviceId>
antseed config seller remove-provider <provider>
```

### 4.3 Add provider `Quantflow`

```bash
antseed config seller add-provider Quantflow \
  --plugin openai \
  --base-url http://127.0.0.1:3000
```

### 4.4 Add services and prices (USD per 1M tokens)

Example config used on this server (maps buyer-facing service IDs to Ostium upstream IDs):

```bash
antseed config seller add-service Quantflow deepseek-v4.1-flash \
  --upstream "deepseek/DeepSeek-V4.1-Flash" \
  --input 0.20 --cached 0.003 --output 0.40 \
  --categories coding

antseed config seller add-service Quantflow deepseek-v4.1-flash-abliterated \
  --upstream "deepseek/DeepSeek-V4.1-Flash-abliterated" \
  --input 0.45 --cached 0.005 --output 0.90 \
  --categories coding
```

> Pricing note: `deepseek-v4.1-flash` at `0.20 / 0.40 / 0.003` equals Ostium's upstream cost
> (zero margin). Set your selling prices above your Ostium cost if you want margin, e.g.:

```bash
antseed seller settings set --price Quantflow/deepseek-v4.1-flash=0.30/0.60/0.005
```

### 4.4b Change prices later (no ETH/restart cost)

Format: `[provider/]model=<input>/<output>/<cached>` in **USD per 1M tokens**
(input first, then output, then cached input). Always include the provider name.

```bash
# Current example prices:
# deepseek-v4.1-flash:             input 0.20 / output 0.40 / cached 0.003
# deepseek-v4.1-flash-abliterated: input 0.45 / output 0.90 / cached 0.005

# Raise the first service to 50% margin (0.30 / 0.60 / 0.005):
antseed seller settings set --price Quantflow/deepseek-v4.1-flash=0.30/0.60/0.005

# Both services in one command:
antseed seller settings set \
  --price Quantflow/deepseek-v4.1-flash=0.30/0.60/0.005 \
  --price Quantflow/deepseek-v4.1-flash-abliterated=0.45/0.90/0.005

# Apply changes (seller reloads config/meta on restart):
sudo systemctl restart antseed-seller
sudo systemctl status antseed-seller --no-pager
```

Verify the prices after restart:

```bash
antseed config seller show
curl -s http://localhost:6882/metadata | python3 -m json.tool | grep -A6 -i pricing
```

Notes:
- Cached input price must be **less than or equal to** input price.
- Use `antseed seller settings set --price ...` (not raw `config seller set ...`) for dotted
  service ids like `kimi-k2.6`.
- Buyers see updated prices in the seller metadata after the restart; changing price does not
  require re-registering on-chain or spending ETH.
- Other seller settings:
  ```bash
  antseed seller settings                  # show current settings
  antseed seller settings set --max-buyers 5
  antseed seller settings set --display-name "Quantflow"   # seller display override (if applicable)
  antseed config set identity.displayName "Quantflow"      # peer identity display name
  ```

Check config:

```bash
antseed config seller show
```

Expected fields:

```json
{
  "reserveFloor": 10,
  "maxConcurrentBuyers": 50,
  "providers": {
    "Quantflow": {
      "plugin": "openai",
      "baseUrl": "http://127.0.0.1:3000",
      "services": {
        "deepseek-v4.1-flash": {
          "upstreamModel": "deepseek/DeepSeek-V4.1-Flash",
          "categories": ["coding"],
          "pricing": {
            "inputUsdPerMillion": 0.2,
            "outputUsdPerMillion": 0.4,
            "cachedInputUsdPerMillion": 0.003
          }
        }
      }
    }
  },
  "publicAddress": "18.139.3.0:6882"
}
```

### 4.5 Concurrency

Default max buyers is 50; lower it to what your Ostium/gateway/upstream can safely handle:

```bash
antseed seller settings set --max-buyers 5
```

---

## 5. Fund and register on Base

Send **ETH on Base** to the wallet address printed by `antseed seller status` (recommended
~0.0005 ETH; minimum advertising threshold ~0.00005 ETH; registration gas is tiny).

After ETH is confirmed on Base:

```bash
antseed seller register
antseed seller status
```

Expect `Seller eligible: true` and an `Agent ID`. Staking ANTS is optional and not needed to sell.
If the seller is already registered with the same identity key, skipping registration is fine.

---

## 6. Public reachability (AWS + host firewall)

### 6.1 AWS EC2 Security Group inbound rules

In **EC2 Console → Instance → Security → Security group → Edit inbound rules**, add:

| Type | Protocol | Port range | Source | Purpose |
|---|---|---|---|---|
| Custom UDP | UDP | `6881` | `0.0.0.0/0` (+ `::/0` if IPv6) | Antseed DHT |
| Custom TCP | TCP | `6882` | `0.0.0.0/0` (+ `::/0` if IPv6) | Buyers connect to seller |

Keep SSH `22`; for web access use Caddy/Cloudflare instead of exposing `3000`/`3001` (Antseed
talks to Ostium over loopback `127.0.0.1:3000` anyway). **Cloudflare Tunnel does not carry Antseed
UDP 6881/TCP 6882** — those must be opened directly on EC2.

### 6.2 Host firewall

```bash
sudo systemctl status firewalld --no-pager
```

If active:

```bash
sudo firewall-cmd --permanent --add-port=6882/tcp
sudo firewall-cmd --permanent --add-port=6881/udp
sudo firewall-cmd --reload
```

### 6.3 Set announced public address

Get public IP/DNS (Elastic IP preferred; if instance stop/start changes IP, update this or use an
Elastic IP):

```bash
curl -s https://checkip.amazonaws.com
antseed config seller set publicAddress "18.139.3.0:6882"
```

Use **TCP 6882** in `publicAddress`, not 6881.

---

## 7. Run seller as a systemd service

### 7.1 Unit file (`/etc/systemd/system/antseed-seller.service`)

Node was installed via nvm, so systemd needs the nvm bin directory in `PATH` and `HOME` set for
`ec2-user`. Without `PATH` the service fails with `status=127` because `antseed` uses
`#!/usr/bin/env node`.

```bash
sudo tee /etc/systemd/system/antseed-seller.service >/dev/null <<'EOF'
[Unit]
Description=Antseed Seller
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ec2-user
Group=ec2-user
WorkingDirectory=/home/ec2-user
Environment=HOME=/home/ec2-user
Environment=PATH=/home/ec2-user/.nvm/versions/node/v26.15.1/bin:/home/ec2-user/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=/home/ec2-user/.config/antseed/env
Environment=MALLOC_ARENA_MAX=2
Environment=MALLOC_MMAP_THRESHOLD_=131072
Environment=MALLOC_TRIM_THRESHOLD_=131072
ExecStart=/home/ec2-user/.nvm/versions/node/v26.15.1/bin/antseed seller start
Restart=always
RestartSec=5
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF
```

> Adjust Node version/paths to match `command -v node` / `command -v antseed` on your server. If
> you later update Node via nvm, update this unit or add a drop-in. Keep `EnvironmentFile` plain
> `KEY=value` lines — no `export` prefix, no quotes needed.

If editing an existing unit, easiest to add a drop-in:

```bash
sudo mkdir -p /etc/systemd/system/antseed-seller.service.d
sudo tee /etc/systemd/system/antseed-seller.service.d/path.conf >/dev/null <<'EOF'
[Service]
Environment=HOME=/home/ec2-user
Environment=PATH=/home/ec2-user/.nvm/versions/node/v26.15.1/bin:/home/ec2-user/.local/bin:/usr/local/bin:/usr/bin:/bin
EOF
```

### 7.2 Enable and start

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now antseed-seller
sudo systemctl status antseed-seller --no-pager
sudo journalctl -u antseed-seller -n 60 --no-pager
```

Expected: service active/running, `Seeding active`, peer ID printed, local dashboard at
`http://127.0.0.1:3120`.

Quick tmux alternative if testing manually (no systemd):

```bash
tmux new -s antseed
set -a; source ~/.config/antseed/env; set +a
antseed seller start
# detach: Ctrl+B then D
```

### 7.3 Test the Node path if status=127

```bash
head -1 "$(command -v antseed)"
sudo -u ec2-user env HOME=/home/ec2-user PATH=/home/ec2-user/.nvm/versions/node/v26.15.1/bin:/usr/local/bin:/usr/bin:/bin antseed --version
```

If that prints a version, the unit PATH is the only issue.

---

## 8. Verify seller + outside reachability

On EC2:

```bash
curl -s http://localhost:6882/metadata | python3 -m json.tool | head -100
antseed seller doctor
```

`doctor` checks `publicAddress` is public and opens a local TCP probe to `<publicAddress>:6882`.
A successful local probe does **not** prove external reachability.

From **another network** (your laptop or another server):

```bash
nc -vz 18.139.3.0 6882          # Linux/macOS; expect "succeeded!"
# Windows PowerShell:
# Test-NetConnection 18.139.3.0 -Port 6882
```

If `antseed` is installed on another machine:

```bash
antseed network peer <peer-id>       # peer id = printed peer ID or wallet address
antseed network browse --service deepseek-v4.1-flash
```

`antseed seller doctor` passing locally but external `nc` failing usually means AWS Security Group
is missing UDP 6881 / TCP 6882, `firewalld` is blocking them, or `publicAddress` is using a stale
or private IP (`172.31.x.x`).

---

## 9. Day-2 operations

```bash
sudo systemctl status antseed-seller --no-pager
sudo journalctl -u antseed-seller -n 50 --no-pager
sudo systemctl restart antseed-seller       # after config changes
antseed seller logs
antseed seller usage
antseed seller rewards
antseed seller rewards claim
antseed seller dashboard                    # local dashboard URL; use SSH tunnel if remote
curl -s http://localhost:6882/metadata
```

After changing config (`add-provider`, `add-service`, `settings set --price`, `publicAddress`),
restart the seller service. Keep `~/.antseed/identity.key` / `~/.config/antseed/env` backed up
securely off-host (not in git).

---

## 10. Troubleshooting

| Problem | Fix |
|---|---|
| `systemd status=127` / service auto-restarts | `antseed` shebang can’t find `node`; add nvm bin to `Environment=PATH=...` and `Environment=HOME=/home/ec2-user`, reload/restart. |
| `EnvironmentFile` ignored / missing vars | Env file must be plain `KEY=value` lines (no `export`, no quotes needed); `chmod 600`; verify with `sudo systemctl cat antseed-seller` and `grep -E '^[A-Z_]+=' ~/.config/antseed/env | cut -d= -f1` (don’t print values). |
| `Invalid seller config key` | Use `add-service` / `remove-service` / `seller settings set`; use exact provider names (`Quantflow`) and service IDs. |
| Old provider still configured | `antseed config seller show`; `remove-service <provider> <service>` then `remove-provider <provider>`. |
| `seller.publicAddress is empty` | `antseed config seller set publicAddress "<public-ip>:6882"`. |
| `insufficient funds` on register | Send ETH on **Base** to wallet address; error `want <wei>` gives exact amount. |
| `doctor` fails locally | Seller isn’t running/listening on 6882; check `systemctl status`, `ss -lntup | grep 6882`, journal. Run `doctor` only after seller starts. |
| `doctor` passes locally, buyers can’t connect | Open AWS Security Group TCP 6882 + UDP 6881 from `0.0.0.0/0`, host firewalld, verify from external `nc -vz`, check Elastic IP/publicAddress. |
| Buyer requests fail via Ostium upstream | Check Ostium key `OPENAI_API_KEY` works from server (`curl .../v1/models -H Authorization`), gateway is on `127.0.0.1:3000`, model not restricted/key allowlist includes it, Ostium billing/credit if live mode. |
| Price change not applied | `antseed seller settings set --price Quantflow/<model>=<in>/<out>/<cached>` then restart service; avoid old CLI dot-splitting bugs by using `settings set`, not `config seller set` on dotted service IDs. |
| `Peers connected: 0` initially | Normal right after start; DHT discovery can take a few minutes. Check `network peer` / `network browse`. |
| Public IP changed | Update `publicAddress` or attach an Elastic IP; EC2 public IPs can change on stop/start. |

---

## 11. Quick checklist

- [ ] Node 20+, `@antseed/cli` installed
- [ ] `ANTSEED_IDENTITY_HEX` + `OPENAI_API_KEY` in `~/.config/antseed/env` (`chmod 600`)
- [ ] Ostium gateway reachable on `127.0.0.1:3000` and API key works
- [ ] Provider `Quantflow` (openai, `baseUrl http://127.0.0.1:3000`) with services/prices
- [ ] ETH on Base sent to seller wallet; `Seller eligible: true`
- [ ] AWS SG inbound: UDP 6881, TCP 6882 (+ SSH); host firewall if active
- [ ] `publicAddress = <Elastic-IP-or-domain>:6882`
- [ ] systemd unit has nvm `PATH`, `HOME=/home/ec2-user`, `EnvironmentFile=~/.config/antseed/env`
- [ ] `antseed seller doctor` passes; external `nc -vz <ip> 6882` open
- [ ] `curl http://localhost:6882/metadata` shows provider/services/prices
- [ ] Hardened: secrets off git, backups of wallet/env, monitoring via `seller logs/usage/dashboard`
