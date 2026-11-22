# qBittorrent Health Check Script Setup

## Script Location
The script has been uploaded to the server at:
- **Current location**: `~/qbittorrent_scripts/qbittorrent_health_check.sh`
- **Target location**: `/home/fleur/media-server/qbittorrent/config/qbittorrent_health_check.sh`

## Setup Instructions

### 1. Move the script to the target directory

SSH into the server and move the script:
```bash
ssh fred@192.168.2.55

# Move the script (you may need sudo)
sudo cp ~/qbittorrent_scripts/qbittorrent_health_check.sh /home/fleur/media-server/qbittorrent/config/
sudo chmod +x /home/fleur/media-server/qbittorrent/config/qbittorrent_health_check.sh
sudo chown fleur:fleur /home/fleur/media-server/qbittorrent/config/qbittorrent_health_check.sh
```

### 2. Configure qBittorrent credentials (if needed)

The script uses default credentials:
- Username: `admin`
- Password: `adminadmin`

If your qBittorrent uses different credentials, edit the script:
```bash
nano /home/fleur/media-server/qbittorrent/config/qbittorrent_health_check.sh
```

Update these lines:
```bash
QBITTORRENT_USER="${QBITTORRENT_USER:-admin}"
QBITTORRENT_PASS="${QBITTORRENT_PASS:-adminadmin}"
```

Or set environment variables:
```bash
export QBITTORRENT_USER="your_username"
export QBITTORRENT_PASS="your_password"
```

### 3. Test the script manually

Run the script to test it:
```bash
/home/fleur/media-server/qbittorrent/config/qbittorrent_health_check.sh
```

The script will:
1. Check if qBittorrent is accessible
2. Add a test Ubuntu torrent
3. Monitor download progress
4. If download fails or doesn't progress, restart qbittorrent and VPN containers
5. Clean up the test torrent after verification

### 4. Schedule with cron (recommended)

Add to crontab to run every 30 minutes:
```bash
crontab -e
```

Add this line:
```
*/30 * * * * /home/fleur/media-server/qbittorrent/config/qbittorrent_health_check.sh >> /home/fleur/media-server/qbittorrent/config/logs/cron.log 2>&1
```

Or run every hour:
```
0 * * * * /home/fleur/media-server/qbittorrent/config/qbittorrent_health_check.sh >> /home/fleur/media-server/qbittorrent/config/logs/cron.log 2>&1
```

## How It Works

1. **Lock File**: Prevents multiple instances from running simultaneously
2. **API Login**: Authenticates with qBittorrent Web API
3. **Add Test Torrent**: Adds Ubuntu ISO torrent for testing
4. **Monitor Progress**: Checks download speed and progress every 30 seconds
5. **Failure Detection**: If no progress after 3 minutes, considers it failed
6. **Container Restart**: Restarts `qbittorrent` and `nordvpn` containers if download fails
7. **Cleanup**: Removes test torrent after verification

## Logs

Logs are stored in:
```
/home/fleur/media-server/qbittorrent/config/logs/qbittorrent_health_YYYYMMDD_HHMMSS.log
```

## Configuration Options

You can customize these variables in the script:
- `MAX_WAIT_TIME`: Maximum time to wait for download (default: 300 seconds)
- `PROGRESS_CHECK_INTERVAL`: How often to check progress (default: 30 seconds)
- `MIN_DOWNLOAD_SPEED`: Minimum download speed in bytes/sec (default: 1000 = 1KB/s)
- `TEST_DOWNLOAD_DIR`: Where to download test files (default: `/home/fleur/media-server/qbittorrent/downloads/test`)

## Troubleshooting

### Script can't connect to qBittorrent
- Check if qBittorrent container is running: `docker ps | grep qbittorrent`
- Verify the port (default: 8080) is correct
- Check if credentials are correct

### Script can't restart containers
- Ensure the script has permission to run `docker restart`
- You may need to add the user to the docker group: `sudo usermod -aG docker fleur`
- Or use `sudo` in the restart_containers function

### Test torrent not downloading
- Check VPN connectivity
- Verify qBittorrent can reach the internet
- Check if the Ubuntu torrent URL is still valid

## Notes

- The script uses Ubuntu 22.04.3 Desktop ISO torrent for testing
- Test downloads are stored in a separate directory and cleaned up automatically
- The script will restart containers if download fails, so use with caution in production
- Consider adjusting the test frequency based on your needs
