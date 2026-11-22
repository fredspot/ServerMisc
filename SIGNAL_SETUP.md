# Signal alerts for Jellyfin monitoring

One-time setup to receive Signal messages when Jellyfin goes down.

## 1. Install signal-cli (already done on server if deployed)

```bash
mkdir -p ~/.local/signal-cli ~/.local/bin
curl -L -o /tmp/signal-cli.tar.gz \
  https://github.com/AsamK/signal-cli/releases/download/v0.14.6/signal-cli-0.14.6-Linux-native.tar.gz
tar xzf /tmp/signal-cli.tar.gz -C ~/.local/signal-cli
ln -sf ~/.local/signal-cli/signal-cli ~/.local/bin/signal-cli
signal-cli --version
```

### QR code shows as "?" in SSH

The native binary often can't draw QR codes in SSH terminals. Use the helper script instead:

```bash
/home/fleur/media-server/jellyfin/config/signal_link_helper.sh
```

This will:
1. Capture the `sgnl://linkdevice?...` URI
2. Save a PNG QR code to `signal-link.png`
3. Serve it briefly at `http://192.168.1.55:8765/signal-link.png` (open on your phone, zoom in, scan with Signal)

Or generate manually from the URI line printed above the broken QR:

```bash
grep -o 'sgnl://linkdevice[^[:space:]]*' ~/media-server/jellyfin/config/logs/signal-link.log \
  | qrencode -o ~/media-server/jellyfin/config/signal-link.png
```

## 2. Link this server to your Signal account

On the server (SSH as `fleur`):

```bash
export PATH="$HOME/.local/bin:$PATH"
/home/fleur/media-server/jellyfin/config/signal_link_helper.sh
```

If `signal-cli` is still not found, use the full path:

```bash
/home/fleur/.local/bin/signal-cli link -n "fleur-server"
```

A `tslink://` URL and QR code will appear. On your phone:

1. Open **Signal**
2. **Settings → Linked devices → Link new device**
3. Scan the QR code (or open the link on a machine with a display)

This links the server as a secondary device — like Signal Desktop. No separate phone number needed.

## 3. Configure your phone number

```bash
cp /home/fleur/media-server/jellyfin/config/signal.env.example \
   /home/fleur/media-server/jellyfin/config/signal.env
nano /home/fleur/media-server/jellyfin/config/signal.env
```

Set both values to your number in E.164 format:

```
SIGNAL_RECIPIENT="+14155551234"
SIGNAL_ACCOUNT="+14155551234"
```

## 4. Test

```bash
signal-cli -a "+14155551234" send -m "Test from fleur-server" "+14155551234"
/home/fleur/media-server/jellyfin/config/jellyfin_health_check.sh
```

## 5. Cron (every 5 minutes)

```
*/5 * * * * /home/fleur/media-server/jellyfin/config/jellyfin_health_check.sh >> /home/fleur/media-server/jellyfin/config/logs/health-cron.log 2>&1
```

## What you'll get

- **Down alert** when public URL, local Jellyfin, or container health fails
- **Recovery alert** when it comes back
- **Reminder** every 6 hours if still down (no spam every 5 minutes)

Logs: `/home/fleur/media-server/jellyfin/config/logs/jellyfin_health.log`
