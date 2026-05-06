import json
import os
import random
import string
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent

import requests


ROOM_ID = os.environ.get("BILI_ROOM_ID", "11790589")
USERINFO_PATH = Path(os.environ.get("MHY_USERINFO_PATH", ROOT / "Config" / "userinfo.json"))
APP_ID_GENSHIN = 4
GAME_MARKER_GENSHIN = "9E&"
DEVICE_ID = "".join(
    "-" if i in (8, 13, 18, 23) else random.choice("0123456789abcdef")
    for i in range(36)
)

BILI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
LIVE_REFERER = f"https://live.bilibili.com/{ROOM_ID}"
LOW_QUALITY_QN_ORDER = ("80", "150", "250", "400", "10000")
QUALITY_RANK = {qn: index for index, qn in enumerate(LOW_QUALITY_QN_ORDER)}
CDN_TEST_TIMEOUT = (1.0, 1.5)
CDN_TEST_BYTES = 2048
SCAN_FPS = 20
FRAME_WIDTH = 960
FRAME_HEIGHT = 540
ROI_WIDTH = 864
ROI_HEIGHT = 486
CORE_ROI_WIDTH = 480
CORE_ROI_HEIGHT = 360
FULL_ROI_FALLBACK_INTERVAL = 6
MAX_PARALLEL_STREAMS = 3
FLOATING_STREAM_ENABLED = True
FLOATING_CANDIDATE_POOL = 6
FLOATING_STREAM_WINDOW_SEC = 8.0
FLOATING_RETRY_DELAY_SEC = 0.2
FFMPEG_PROBESIZE = "262144"
FFMPEG_ANALYZEDURATION = "250000"
RECONNECT_DELAY_SEC = 0.5
PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

HK4E_SCAN = "https://api-sdk.mihoyo.com/hk4e_cn/combo/panda/qrcode/scan"
HK4E_CONFIRM = "https://api-sdk.mihoyo.com/hk4e_cn/combo/panda/qrcode/confirm"
GAME_TOKEN_URL = "https://api-takumi.mihoyo.com/auth/api/getGameToken"


@dataclass(frozen=True)
class StreamCandidate:
    qn: str
    actual_qn: str
    url: str
    host: str


@dataclass
class ActiveStream:
    slot: int
    candidate: StreamCandidate
    latency: float
    stop_event: threading.Event
    future: object
    label: str


class StreamEndedError(RuntimeError):
    pass


def direct_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in PROXY_ENV_KEYS:
        env.pop(key, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    return env


def bili_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": BILI_UA, "Referer": LIVE_REFERER})
    return session


def api_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    return session


def summarize_stream_error(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "stream ended"
    keywords = ("Stream ends prematurely", "I/O error", "invalidated", "Error during demuxing")
    interesting = [line for line in lines if any(keyword in line for keyword in keywords)]
    summary = " | ".join(interesting[-3:] or lines[-3:])
    return summary[:360]


def candidate_host(candidate: StreamCandidate) -> str:
    return urlparse(candidate.host).netloc or candidate.host


def format_latency(latency: float) -> str:
    return f"{latency * 1000:.0f}ms" if latency < float("inf") else "untested"


def get_ranked_stream_candidates(
    max_candidates: int = MAX_PARALLEL_STREAMS,
    log: bool = True,
) -> list[tuple[StreamCandidate, float]]:
    session = bili_session()
    init = session.get(
        "https://api.live.bilibili.com/room/v1/Room/room_init",
        params={"id": ROOM_ID},
        timeout=5,
    ).json()
    if init.get("code") != 0:
        raise RuntimeError(f"room_init failed: {init}")
    data = init["data"]
    if data.get("live_status") != 1:
        raise RuntimeError("Bilibili room is not live")
    real_room_id = str(data["room_id"])

    best_quality_rank = len(LOW_QUALITY_QN_ORDER)
    best_quality_candidates: list[StreamCandidate] = []
    for qn in LOW_QUALITY_QN_ORDER:
        play = session.get(
            "https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo",
            params={
                "codec": "0",
                "format": "0,2",
                "only_audio": "0",
                "only_video": "0",
                "protocol": "0,1",
                "qn": qn,
                "room_id": real_room_id,
            },
            timeout=5,
        ).json()
        candidates = parse_stream_candidates(play, qn)
        if not candidates:
            continue
        candidate_rank = min(quality_rank(candidate.actual_qn) for candidate in candidates)
        if candidate_rank < best_quality_rank:
            best_quality_rank = candidate_rank
            best_quality_candidates = [
                candidate
                for candidate in candidates
                if quality_rank(candidate.actual_qn) == candidate_rank
            ]
        if best_quality_rank <= quality_rank(qn):
            break
    if best_quality_candidates:
        ranked = rank_cdn_candidates(best_quality_candidates)
        selected = ranked[:max_candidates]
        best, latency = selected[0]
        cdn_summary = ", ".join(
            f"{candidate_host(candidate)}:{format_latency(lat)}"
            for candidate, lat in selected
        )
        if log:
            print(
                f"selected requested_qn={best.qn} actual_qn={best.actual_qn or best.qn} "
                f"cdn={candidate_host(best)} first_frame={format_latency(latency)} "
                f"parallel={len(selected)} [{cdn_summary}]"
            )
        return selected
    raise RuntimeError("No playable Bilibili stream URL found")


def get_stream_candidates(max_candidates: int = MAX_PARALLEL_STREAMS, log: bool = True) -> list[StreamCandidate]:
    return [candidate for candidate, _ in get_ranked_stream_candidates(max_candidates, log)]


def get_stream_url() -> str:
    return get_stream_candidates(max_candidates=1)[0].url


def quality_rank(qn: str) -> int:
    return QUALITY_RANK.get(str(qn), len(LOW_QUALITY_QN_ORDER))


def parse_stream_candidates(play: dict, requested_qn: str) -> list[StreamCandidate]:
    try:
        streams = play["data"]["playurl_info"]["playurl"]["stream"]
    except (KeyError, TypeError):
        return []

    candidates: list[StreamCandidate] = []
    seen: set[str] = set()
    for stream in streams or []:
        for fmt in stream.get("format", []) or []:
            for codec in fmt.get("codec", []) or []:
                base_url = codec.get("base_url")
                if not base_url:
                    continue
                actual_qn = str(codec.get("current_qn") or requested_qn)
                for info in codec.get("url_info", []) or []:
                    host = info.get("host")
                    extra = info.get("extra", "")
                    if not host:
                        continue
                    url = host + base_url + extra
                    if url in seen:
                        continue
                    seen.add(url)
                    candidates.append(
                        StreamCandidate(
                            qn=requested_qn,
                            actual_qn=actual_qn,
                            url=url,
                            host=host,
                        )
                    )
    return candidates


def measure_cdn_ttfb(candidate: StreamCandidate) -> tuple[StreamCandidate, float]:
    headers = {
        "User-Agent": BILI_UA,
        "Referer": LIVE_REFERER,
        "Origin": "https://live.bilibili.com",
        "Connection": "close",
    }
    start = time.perf_counter()
    session = requests.Session()
    session.trust_env = False
    response = None
    try:
        response = session.get(
            candidate.url,
            headers=headers,
            stream=True,
            timeout=CDN_TEST_TIMEOUT,
        )
        if response.status_code < 200 or response.status_code >= 300:
            return candidate, float("inf")
        for chunk in response.iter_content(chunk_size=CDN_TEST_BYTES):
            if chunk:
                return candidate, time.perf_counter() - start
        return candidate, float("inf")
    except requests.RequestException:
        return candidate, float("inf")
    finally:
        if response is not None:
            response.close()
        session.close()


def rank_cdn_candidates(candidates: list[StreamCandidate]) -> list[tuple[StreamCandidate, float]]:
    if len(candidates) == 1:
        candidate, latency = measure_cdn_first_frame(candidates[0])
        return [(candidate, latency)]

    measured: list[tuple[StreamCandidate, float]] = []
    with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as executor:
        futures = [executor.submit(measure_cdn_first_frame, candidate) for candidate in candidates]
        for future in as_completed(futures):
            candidate, latency = future.result()
            measured.append((candidate, latency))
    if any(latency < float("inf") for _, latency in measured):
        return sorted(measured, key=lambda item: item[1])

    measured = []
    with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as executor:
        futures = [executor.submit(measure_cdn_ttfb, candidate) for candidate in candidates]
        for future in as_completed(futures):
            candidate, latency = future.result()
            measured.append((candidate, latency))
    return sorted(measured, key=lambda item: item[1])


def select_fastest_cdn(candidates: list[StreamCandidate]) -> tuple[StreamCandidate, float]:
    return rank_cdn_candidates(candidates)[0]


def ffmpeg_live_input_args(stream_url: str) -> list[str]:
    return [
        "-flags",
        "low_delay",
        "-max_delay",
        "0",
        "-probesize",
        FFMPEG_PROBESIZE,
        "-analyzeduration",
        FFMPEG_ANALYZEDURATION,
        "-rw_timeout",
        "5000000",
        "-user_agent",
        BILI_UA,
        "-headers",
        f"Referer: {LIVE_REFERER}\r\nOrigin: https://live.bilibili.com\r\n",
        "-i",
        stream_url,
    ]


def measure_cdn_first_frame(candidate: StreamCandidate) -> tuple[StreamCandidate, float]:
    import imageio_ffmpeg

    probe_width, probe_height = 160, 90
    frame_size = probe_width * probe_height
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        *ffmpeg_live_input_args(candidate.url),
        "-an",
        "-frames:v",
        "1",
        "-vf",
        f"scale={probe_width}:{probe_height}",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    start = time.perf_counter()
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=direct_env(),
    )
    try:
        chunk = process.stdout.read(frame_size)
        if len(chunk) == frame_size:
            return candidate, time.perf_counter() - start
        return candidate, float("inf")
    except Exception:
        return candidate, float("inf")
    finally:
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()


def load_account():
    config_path = USERINFO_PATH
    if not config_path.exists():
        raise FileNotFoundError(
            f"Missing account config: {config_path}. "
            "Copy Config/userinfo.example.json to Config/userinfo.json, "
            "or set MHY_USERINFO_PATH to an existing MHY_Scanner userinfo.json."
        )
    with config_path.open("r", encoding="utf-8") as f:
        config = json.load(f)
    account = config["account"][config["last_account"] - 1]
    if account["type"] not in ("官服", "瀹樻湇", "Official", "official"):
        raise RuntimeError("This helper only handles official-server Genshin QR login")
    return account["uid"], account["mid"], account["access_key"]


def get_game_token(uid: str, mid: str, stoken: str, session: requests.Session | None = None) -> str:
    client = session or api_session()
    response = client.get(
        GAME_TOKEN_URL,
        params={"stoken": stoken, "mid": mid},
        timeout=5,
    )
    data = response.json()
    if data.get("retcode") != 0:
        raise RuntimeError(f"getGameToken failed: {data}")
    return data["data"]["game_token"]


def prewarm_scan_api(session: requests.Session) -> None:
    try:
        session.get("https://api-sdk.mihoyo.com", timeout=2)
    except requests.RequestException:
        pass


def scan_qr(ticket: str, session: requests.Session | None = None) -> bool:
    client = session or api_session()
    payload = {"app_id": APP_ID_GENSHIN, "device": DEVICE_ID, "ticket": ticket}
    data = client.post(HK4E_SCAN, json=payload, timeout=5).json()
    print(f"scan retcode={data.get('retcode')} message={data.get('message')}")
    return data.get("retcode") == 0


def confirm_qr(uid: str, game_token: str, ticket: str, session: requests.Session | None = None) -> bool:
    client = session or api_session()
    payload = {
        "app_id": APP_ID_GENSHIN,
        "device": DEVICE_ID,
        "payload": {
            "proto": "Account",
            "raw": json.dumps({"uid": uid, "token": game_token}, separators=(",", ":")),
        },
        "ticket": ticket,
    }
    data = client.post(HK4E_CONFIRM, json=payload, timeout=5).json()
    print(f"confirm retcode={data.get('retcode')} message={data.get('message')}")
    return data.get("retcode") == 0


def normalize_qr_result(result):
    if isinstance(result, str):
        return [result] if result else []
    if isinstance(result, tuple):
        result = result[0]
    return [x for x in result if isinstance(x, str) and x]


def decode_fast_qr(fast, frame):
    try:
        decoded = fast.detectAndDecode(frame)[0]
        return [decoded] if decoded else []
    except Exception:
        return []


def decode_wechat_qr(wechat, frame):
    try:
        return normalize_qr_result(wechat.detectAndDecode(frame))
    except Exception:
        return []


def center_crop(frame, width: int, height: int):
    frame_height, frame_width = frame.shape[:2]
    width = min(width, frame_width)
    height = min(height, frame_height)
    x = max(0, (frame_width - width) // 2)
    y = max(0, (frame_height - height) // 2)
    return frame[y : y + height, x : x + width]


def decode_stream(
    stream_url: str,
    timeout_sec: float | None = None,
    stop_event: threading.Event | None = None,
    ignored_tickets: set[str] | None = None,
    stream_label: str = "stream",
):
    import cv2
    import imageio_ffmpeg
    import numpy as np

    model_dir = ROOT / "ScanModel"
    wechat = cv2.wechat_qrcode_WeChatQRCode(
        str(model_dir / "detect.prototxt"),
        str(model_dir / "detect.caffemodel"),
        str(model_dir / "sr.prototxt"),
        str(model_dir / "sr.caffemodel"),
    )
    wechat.setScaleFactor(0.4)
    fast = cv2.QRCodeDetector()
    stop_event = stop_event or threading.Event()
    if ignored_tickets is None:
        ignored_tickets = set()

    width, height = ROI_WIDTH, ROI_HEIGHT
    frame_size = width * height * 3
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        *ffmpeg_live_input_args(stream_url),
        "-an",
        "-vf",
        (
            f"fps={SCAN_FPS},scale={FRAME_WIDTH}:{FRAME_HEIGHT},"
            f"crop={ROI_WIDTH}:{ROI_HEIGHT}:(in_w-{ROI_WIDTH})/2:(in_h-{ROI_HEIGHT})/2"
        ),
        "-pix_fmt",
        "bgr24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=direct_env(),
    )
    if timeout_sec is None:
        print(
            f"{stream_label} scanning core ROI {CORE_ROI_WIDTH}x{CORE_ROI_HEIGHT} "
            f"with fallback {ROI_WIDTH}x{ROI_HEIGHT} at {SCAN_FPS}fps until QR appears"
        )
    else:
        print(
            f"{stream_label} scanning core ROI {CORE_ROI_WIDTH}x{CORE_ROI_HEIGHT} "
            f"with fallback {ROI_WIDTH}x{ROI_HEIGHT} at {SCAN_FPS}fps for {timeout_sec:g}s"
        )
    deadline = None if timeout_sec is None else time.time() + timeout_sec
    frame_count = 0
    try:
        while not stop_event.is_set() and (deadline is None or time.time() < deadline):
            chunk = process.stdout.read(frame_size)
            if len(chunk) != frame_size:
                break
            frame_count += 1
            frame = np.frombuffer(chunk, dtype=np.uint8).reshape((height, width, 3))

            scan_frames = [center_crop(frame, CORE_ROI_WIDTH, CORE_ROI_HEIGHT)]
            if frame_count % FULL_ROI_FALLBACK_INTERVAL == 0:
                scan_frames.append(frame)

            for scan_frame in scan_frames:
                candidates = decode_fast_qr(fast, scan_frame)
                if not candidates:
                    candidates = decode_wechat_qr(wechat, scan_frame)

                for text in candidates:
                    if len(text) < 85:
                        continue
                    marker = text[79:82]
                    ticket = text[-24:]
                    if marker == GAME_MARKER_GENSHIN and ticket not in ignored_tickets:
                        print(f"{stream_label} decoded marker={marker!r} ticket_suffix={ticket[-6:]}")
                        stop_event.set()
                        return ticket
        try:
            process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            pass
        if stop_event.is_set():
            raise StreamEndedError("stopped after another stream decoded a QR")
        if process.poll() is not None:
            err = process.stderr.read().decode("utf-8", errors="ignore")
            if err:
                raise StreamEndedError(summarize_stream_error(err))
            raise StreamEndedError("ffmpeg stream ended")
        if timeout_sec is None:
            raise StreamEndedError("video stream ended before decoding a fresh Genshin QR")
        raise TimeoutError("Timed out before decoding a fresh Genshin QR from the video stream")
    finally:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()


def decode_any_stream(
    candidates: list[StreamCandidate] | list[tuple[StreamCandidate, float]],
    timeout_sec: float | None = None,
    ignored_tickets: set[str] | None = None,
) -> str:
    if not candidates:
        raise StreamEndedError("no stream candidates to decode")

    ranked_candidates: list[tuple[StreamCandidate, float]] = []
    for item in candidates:
        if isinstance(item, tuple):
            ranked_candidates.append(item)
        else:
            ranked_candidates.append((item, float("inf")))

    worker_count = max(len(ranked_candidates) + 4, MAX_PARALLEL_STREAMS + 4)
    executor = ThreadPoolExecutor(max_workers=worker_count)
    futures: dict[object, tuple[str, int]] = {}
    active: dict[int, ActiveStream] = {}
    floating_active: ActiveStream | None = None
    deadline = None if timeout_sec is None else time.time() + timeout_sec
    last_stream_error: StreamEndedError | None = None
    floating_attempt = 0
    next_floating_at = 0.0

    def remaining_timeout() -> float | None:
        if deadline is None:
            return None
        return max(0.1, deadline - time.time())

    def submit_stream(
        slot: int,
        candidate: StreamCandidate,
        latency: float,
        label: str,
        stream_timeout: float | None,
        kind: str,
    ) -> ActiveStream:
        stop_event = threading.Event()
        future = executor.submit(
            decode_stream,
            candidate.url,
            stream_timeout,
            stop_event,
            ignored_tickets,
            label,
        )
        stream = ActiveStream(slot, candidate, latency, stop_event, future, label)
        futures[future] = (kind, slot)
        return stream

    def submit_stable(slot: int, candidate: StreamCandidate, latency: float) -> ActiveStream:
        host = candidate_host(candidate)
        label = f"stream#{slot} {host}"
        stream = submit_stream(slot, candidate, latency, label, remaining_timeout(), "stable")
        active[slot] = stream
        return stream

    def stop_all_streams() -> None:
        for stream in active.values():
            stream.stop_event.set()
        if floating_active is not None:
            floating_active.stop_event.set()

    def active_urls() -> set[str]:
        urls = {stream.candidate.url for stream in active.values()}
        if floating_active is not None:
            urls.add(floating_active.candidate.url)
        return urls

    def active_hosts() -> set[str]:
        return {candidate_host(stream.candidate) for stream in active.values()}

    def refill_stable_slot(slot: int) -> None:
        try:
            ranked = get_ranked_stream_candidates(max_candidates=FLOATING_CANDIDATE_POOL, log=False)
        except Exception as exc:
            print(f"stream#{slot} refill failed: {exc}")
            return
        used_urls = active_urls()
        pool = [(candidate, latency) for candidate, latency in ranked if candidate.url not in used_urls]
        if not pool:
            pool = ranked
        if not pool:
            return
        candidate, latency = pool[0]
        print(f"stream#{slot} refilled with {candidate_host(candidate)} first_frame={format_latency(latency)}")
        submit_stable(slot, candidate, latency)

    def maybe_start_floating() -> None:
        nonlocal floating_active, floating_attempt, next_floating_at
        if not FLOATING_STREAM_ENABLED or floating_active is not None or not active:
            return
        if time.time() < next_floating_at:
            return
        try:
            ranked = get_ranked_stream_candidates(max_candidates=FLOATING_CANDIDATE_POOL, log=False)
        except Exception as exc:
            print(f"floating stream candidate refresh failed: {exc}")
            next_floating_at = time.time() + FLOATING_RETRY_DELAY_SEC
            return

        used_urls = active_urls()
        stable_hosts = active_hosts()
        pool = [
            (candidate, latency)
            for candidate, latency in ranked
            if candidate.url not in used_urls and candidate_host(candidate) not in stable_hosts
        ]
        if not pool:
            pool = [(candidate, latency) for candidate, latency in ranked if candidate.url not in used_urls]
        if not pool:
            pool = ranked
        if not pool:
            next_floating_at = time.time() + FLOATING_RETRY_DELAY_SEC
            return

        candidate, latency = pool[floating_attempt % len(pool)]
        floating_attempt += 1
        host = candidate_host(candidate)
        slowest_slot, slowest = max(active.items(), key=lambda item: item[1].latency)
        if latency < slowest.latency:
            print(
                f"floating#{floating_attempt} {host} first_frame={format_latency(latency)} "
                f"REPLACE stream#{slowest_slot} {candidate_host(slowest.candidate)} "
                f"first_frame={format_latency(slowest.latency)}"
            )
            slowest.stop_event.set()
            submit_stable(slowest_slot, candidate, latency)
            next_floating_at = time.time() + FLOATING_RETRY_DELAY_SEC
            return

        window = FLOATING_STREAM_WINDOW_SEC
        if deadline is not None:
            window = max(0.1, min(window, deadline - time.time()))
        print(
            f"floating#{floating_attempt} {host} first_frame={format_latency(latency)} "
            f"NO_REPLACE slowest=stream#{slowest_slot} "
            f"{candidate_host(slowest.candidate)} {format_latency(slowest.latency)}; "
            f"trying for {window:g}s"
        )
        label = f"floating#{floating_attempt} {host}"
        floating_active = submit_stream(0, candidate, latency, label, window, "floating")

    try:
        for index, (candidate, latency) in enumerate(ranked_candidates, start=1):
            submit_stable(index, candidate, latency)

        while futures:
            maybe_start_floating()
            if deadline is None:
                wait_timeout = 0.1
            else:
                wait_timeout = max(0.0, min(0.1, deadline - time.time()))
                if wait_timeout == 0.0:
                    raise TimeoutError("Timed out before decoding a fresh Genshin QR from any video stream")

            done, _ = wait(set(futures), timeout=wait_timeout, return_when=FIRST_COMPLETED)
            for future in done:
                kind, slot = futures.pop(future)
                try:
                    ticket = future.result()
                except StreamEndedError as exc:
                    last_stream_error = exc
                    if kind == "stable":
                        current = active.get(slot)
                        if current is not None and current.future is future:
                            active.pop(slot, None)
                            print(f"stream#{slot} ended; refilling: {exc}")
                            refill_stable_slot(slot)
                    elif floating_active is not None and floating_active.future is future:
                        floating_active = None
                        next_floating_at = time.time() + FLOATING_RETRY_DELAY_SEC
                    continue
                except TimeoutError:
                    if kind == "floating" and floating_active is not None and floating_active.future is future:
                        floating_active = None
                        next_floating_at = time.time() + FLOATING_RETRY_DELAY_SEC
                    elif kind == "stable":
                        current = active.get(slot)
                        if current is not None and current.future is future:
                            active.pop(slot, None)
                    continue
                stop_all_streams()
                return ticket

        raise last_stream_error or StreamEndedError("all video streams ended before decoding a QR")
    finally:
        stop_all_streams()
        executor.shutdown(wait=False, cancel_futures=True)


def main():
    uid, mid, stoken = load_account()
    print("loaded official account")
    session = api_session()
    game_token = get_game_token(uid, mid, stoken, session)
    print("obtained game token")
    prewarm_scan_api(session)
    ignored_tickets: set[str] = set()
    reconnect_count = 0
    while True:
        candidates = get_ranked_stream_candidates()
        floating_text = " + 1 floating probe" if FLOATING_STREAM_ENABLED else ""
        print(f"opened {len(candidates)} stable Bilibili stream URL(s){floating_text}")
        try:
            ticket = decode_any_stream(candidates, ignored_tickets=ignored_tickets)
        except StreamEndedError as exc:
            reconnect_count += 1
            print(
                f"stream interrupted, reconnecting #{reconnect_count} "
                f"in {RECONNECT_DELAY_SEC:g}s: {exc}"
            )
            time.sleep(RECONNECT_DELAY_SEC)
            continue

        ignored_tickets.add(ticket)
        if not scan_qr(ticket, session):
            print("scan failed; keep watching for the next QR")
            continue
        if not confirm_qr(uid, game_token, ticket, session):
            print("confirm failed; keep watching for the next QR")
            continue
        print("SUCCESS")
        return


if __name__ == "__main__":
    main()
