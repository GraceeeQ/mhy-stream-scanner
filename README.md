# MHY Stream Scanner

Pure video-stream scanner for Genshin QR login codes in a Bilibili live room.

## What is packaged

- `stream_scan_once.py`: current successful pure video-stream path.
- `ScanModel/`: WeChat QR model files used by OpenCV.
- `Config/userinfo.example.json`: placeholder account config only.

Real login state is intentionally not committed. `Config/userinfo.json` is ignored by Git.

## Setup

```powershell
python -m pip install -r requirements.txt
```

Prepare account config in one of two ways:

```powershell
Copy-Item .\Config\userinfo.example.json .\Config\userinfo.json
```

Then fill `uid`, `mid`, and `access_key`.

### How to get `uid`, `mid`, and `access_key`

The easiest way is to use the existing open-source project [Theresa-0328/MHY_Scanner](https://github.com/Theresa-0328/MHY_Scanner):

1. Download and run `MHY_Scanner`.
2. Use its account management UI to log in.
3. After login succeeds, open its `Config/userinfo.json`.
4. Copy the corresponding `type`, `uid`, `mid`, and `access_key` fields into this repository's `Config/userinfo.json`.

Do not commit your filled `Config/userinfo.json`; it contains login credentials and is ignored by `.gitignore`.

Or point to an existing MHY Scanner config without copying it:

```powershell
$env:MHY_USERINFO_PATH="C:\path\to\MHY_Scanner_1.1.15\Config\userinfo.json"
```

## Run

Default room is `11790589`.

```powershell
python .\stream_scan_once.py
```

Override the room:

```powershell
$env:BILI_ROOM_ID="11790589"
python .\stream_scan_once.py
```

## Current strategy

- Prefer low Bilibili stream quality.
- Measure CDN first-frame startup time.
- Run multiple stable CDN streams in parallel.
- Keep one floating probe stream.
- Replace the slowest stable stream when the floating candidate has better startup time.
- Scan a small center ROI every frame, with a larger center ROI fallback.
- Reuse and prewarm the Mihoyo API session.
- Ignore already-used tickets and keep watching for the next QR.

Console messages include `REPLACE` / `NO_REPLACE` when the floating stream compares against stable streams.

## Credits

Thanks to [Theresa-0328/MHY_Scanner](https://github.com/Theresa-0328/MHY_Scanner). This package reuses the same login-state format and packages the WeChat QR model files from that project.
