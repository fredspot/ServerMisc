# 4K Release Guide for `fleur` (Android TV / DirectPlay)

When manually grabbing a 4K (`2160p`) movie or creating a 4K Radarr profile for `fleur`, choose releases that **DirectPlay 100% untouched** (full 4K 10-bit HDR/Dolby Vision + Atmos, 0% GPU transcoding) on Android TV / Google TV clients instead of forcing a lossy transcode.

---

## Recommended 4K Releases (DirectPlay, Full Quality)

1. **Best overall — `2160p BluRay` Encode (`x265` / `HEVC` 10-bit, ~15–30 GB, 18–30 Mbps):**
   - **Video:** `HDR10` or `Dolby Vision Profile 8.1 (HDR10 fallback)` (`DV HDR` from reputable encode groups, *not* dual-layer Blu-ray Profile 7)
   - **Audio:** `DDP 5.1` / `EAC3 5.1 Atmos` or `AC3 5.1`
   - **Subtitles:** `SRT` (`subrip`) preferred (PGS triggers burn-in transcoding on some clients)
   - **Why:** Keeps Blu-ray film grain and full 10-bit HDR while DirectPlaying smoothly on both LAN (even 100 Mbps Smart TV Ethernet) and remote connections.

2. **Great streaming alternative — `2160p WEB-DL` (~15–25 GB, 15–25 Mbps):**
   - **Video:** `HEVC 10-bit`, `HDR10` or `Dolby Vision Profile 8.1` (`MA`, `ATVP`, `AMZN`, `DSNP`, `NF`)
   - **Audio:** `DDP 5.1 Atmos` (`EAC3 5.1`)
   - **Why:** Native DirectPlay on practically every Android TV / Google TV / Apple TV with 0% GPU usage and full HDR/Atmos.

---

## What to Avoid (Triggers Lossy Transcoding)

- **`Remux-2160p` with Dolby Vision Profile 7 (`DOVIWithEL`, 60–85 GB, 55–110 Mbps peaks):**
  - Jellyfin for Android TV's ExoPlayer rejects dual-layer DV Profile 7 (`VideoRangeTypeNotSupported`) and TrueHD 7.1 (`AudioCodecNotSupported`).
  - That forces a **server transcode** (losing native HDR/Dolby Vision and re-encoding the video), and its 55–108 Mbps `.ts` HLS bursts choke Smart TV 100 Mbps Ethernet ports and Wi-Fi — giving *worse* quality and buffering than a 20–30 GB DirectPlay 4K encode/WEB-DL.
- **`TrueHD 7.1` / `DTS-HD MA` as the only audio track:**
  - Make sure the release includes a compatibility `DDP 5.1` / `EAC3 5.1` or `AC3 5.1` track (or switch to it in the player).

---

## Server & Client Notes

- **Jellyfin server (`encoding.xml`):** Configured with `EnableThrottling=true` (180 s), `EnableSegmentDeletion=true` (720 s), `EnableTonemapping=true` (CUDA `bt2390`), and `EncoderPreset=medium` (NVENC `p4`) so any unavoidable transcode stays clean and doesn't fill the NVMe.
- **TV network tip:** Most Smart TVs only have a **100 Mbps** Ethernet port (~85–90 Mbps real-world max). For high-bitrate 4K on LAN, **5 GHz Wi-Fi** (or a USB-to-Gigabit Ethernet adapter) is often much faster than the TV's built-in Ethernet jack.
- **Playing an existing 4K Remux untouched on LAN:** If you keep a 4K Blu-ray Remux, an external player on Android TV (such as **Kodi + Jellyfin addon** or **Nova Video Player**) can read the HDR10 base layer directly without forcing Jellyfin to transcode.
