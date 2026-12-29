"""خدمات تجاوز حجب يوتيوب بلا كوكيز: بروكسي Cloudflare WARP + مزوّد PO Token.

- ``wireproxy`` يشغّل WireGuard (WARP) في مساحة المستخدم ويفتح SOCKS5 على
  ``127.0.0.1:1080`` بلا TUN ولا root.
- ``bgutil-pot server`` (نسخة Rust) يولّد PO Token على ``127.0.0.1:4416``
  بلا Node.js، وتستهلكه إضافة yt-dlp عبر ``youtubepot-bgutilhttp``.

التفعيل بمتغير البيئة ``WAQQAD_WARP=1`` (تضبطه صورة Modal). بدونه تبقى
الوحدة خاملة تمامًا فلا يتغير سلوك Render/المحلي.

ملف WARP (``wgcf-profile.conf``) يُؤخذ بالترتيب من:
1. السر ``WARP_WGCF_PROFILE_B64`` (محتوى الملف بترميز base64).
2. الملف المخزّن في ``WARP_STATE_DIR`` (Modal Volume، الافتراضي ``/warp``).
3. تسجيل جديد عبر ``wgcf register`` ثم ``wgcf generate``، ويُحفظ في الدليل.
"""

import base64
import os
import re
import shutil
import socket
import subprocess
import concurrent.futures
import threading
import time
from pathlib import Path

SOCKS_HOST = "127.0.0.1"
SOCKS_PORT = 1080
POT_HOST = "127.0.0.1"
POT_PORT = 4416

# socks5h يمرّر استعلامات DNS عبر نفق WARP أيضًا لإغلاق تسرب DNS.
SOCKS_URL = f"socks5h://{SOCKS_HOST}:{SOCKS_PORT}"
POT_URL = f"http://{POT_HOST}:{POT_PORT}"

PROFILE_NAME = "wgcf-profile.conf"
SOCKS_SECTION = f"[Socks5]\nBindAddress = {SOCKS_HOST}:{SOCKS_PORT}\n"
POT_PLUGIN_DIR = Path("/etc/yt-dlp/plugins/bgutil-ytdlp-pot-provider-rs")
EXIT_IP_URL = "https://api.ipify.org"
DEFAULT_WARP_ENDPOINTS = (
    "162.159.192.1:2408",
    "162.159.193.1:4500",
)

_LOCK = threading.Lock()
_PROCESSES = {}
_EXIT_IP_CACHE = {"ip": None, "checked_at": 0.0}
_EXIT_IP_TTL = float(os.environ.get("WARP_EXIT_IP_TTL", "60") or 60)

_RE_IPV6_LINE = re.compile(
    r"^(\s*(?:Address|AllowedIPs|DNS)\s*=\s*)(.+)$",
    flags=re.IGNORECASE,
)
_RE_ENDPOINT_LINE = re.compile(
    r"^(\s*Endpoint\s*=\s*)(.+)$",
    flags=re.IGNORECASE,
)
_RE_SOCKS_SECTION = re.compile(r"(?ms)^\[Socks5\]\s*.*?(?=^\[|\Z)")


def warp_enabled():
    return os.environ.get("WAQQAD_WARP", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def state_dir():
    return Path(os.environ.get("WARP_STATE_DIR", "/warp").strip() or "/warp")


def port_open(host, port, timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_port(host, port, timeout, process=None):
    deadline = time.monotonic() + timeout
    delay = 0.02
    while time.monotonic() < deadline:
        if port_open(host, port):
            return True
        if process is not None and process.poll() is not None:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(delay, remaining))
        delay = min(0.25, delay * 2.0)
    return port_open(host, port)


def strip_ipv6(profile_text):
    """يحذف عناوين IPv6 من Address وAllowedIPs وDNS لفرض IPv4 فقط (0.0.0.0/0)."""
    cleaned = []
    for raw_line in (profile_text or "").splitlines():
        match = _RE_IPV6_LINE.match(raw_line)
        if not match:
            cleaned.append(raw_line)
            continue
        prefix, value = match.group(1), match.group(2)
        ipv4_items = [
            item.strip()
            for item in value.split(",")
            if item.strip() and ":" not in item
        ]
        if ipv4_items:
            cleaned.append(f"{prefix}{', '.join(ipv4_items)}")
    return "\n".join(cleaned)


def resolve_endpoint_ipv4(endpoint):
    """يثبّت Endpoint الخاص بـ WireGuard على عنوان IPv4 صريح لتجنب مسار IPv6 المعطّل."""
    raw = (endpoint or "").strip()
    if not raw:
        return DEFAULT_WARP_ENDPOINTS[0]
    if raw.startswith("["):
        return DEFAULT_WARP_ENDPOINTS[0]
    host, sep, port = raw.rpartition(":")
    if not sep or not host or not port.isdigit():
        return DEFAULT_WARP_ENDPOINTS[0]
    try:
        socket.inet_aton(host)
        return f"{host}:{port}"
    except OSError:
        pass
    try:
        infos = socket.getaddrinfo(
            host, int(port), socket.AF_INET, socket.SOCK_DGRAM
        )
        if infos:
            return f"{infos[0][4][0]}:{port}"
    except OSError:
        pass
    return DEFAULT_WARP_ENDPOINTS[0]


def pin_endpoint_ipv4(profile_text, endpoint_override=None):
    """يستبدل سطر Endpoint بعنوان IPv4 صريح (أو المنفذ البديل عند التحديد)."""
    lines = []
    for raw_line in (profile_text or "").splitlines():
        match = _RE_ENDPOINT_LINE.match(raw_line)
        if match:
            target = (
                endpoint_override
                or resolve_endpoint_ipv4(match.group(2))
            )
            lines.append(f"{match.group(1)}{target}")
        else:
            lines.append(raw_line)
    return "\n".join(lines)


def with_socks_section(profile_text, endpoint_override=None):
    """ينقّي الملف إلى IPv4 فقط ويثبّت Endpoint على IPv4 ويضيف قسم [Socks5]."""
    text = _RE_SOCKS_SECTION.sub("", profile_text or "")
    text = pin_endpoint_ipv4(
        strip_ipv6(text), endpoint_override=endpoint_override
    ).rstrip()
    return f"{text}\n\n{SOCKS_SECTION}"


def _commit_volume():
    """يثبّت تغييرات Modal Volume إن كان الدليل مجلّدًا مرتبطًا بها."""
    try:
        import modal
        modal.Volume.from_name(
            os.environ.get("WARP_VOLUME_NAME", "waqqad-warp")
        ).commit()
    except Exception:
        pass


def _generate_profile(directory):
    wgcf = shutil.which("wgcf")
    if not wgcf:
        raise RuntimeError("wgcf غير مثبّت")
    env = dict(os.environ)
    for cmd in (["register", "--accept-tos"], ["generate"]):
        try:
            subprocess.run(
                [wgcf, *cmd],
                cwd=str(directory),
                env=env,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=90,
            )
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or b"").decode("utf-8", errors="ignore").strip()
            raise RuntimeError(
                f"wgcf {' '.join(cmd)} failed: {err[-240:] or exc.returncode}"
            ) from exc
    return (directory / PROFILE_NAME).read_text(encoding="utf-8")


def load_profile():
    """يعيد نص wgcf-profile.conf (من السر أو الدليل أو تسجيل جديد)."""
    encoded = os.environ.get("WARP_WGCF_PROFILE_B64", "").strip()
    if encoded:
        return base64.b64decode(encoded).decode("utf-8")

    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / PROFILE_NAME
    if path.is_file() and "[Interface]" in path.read_text(errors="ignore"):
        return path.read_text(encoding="utf-8")

    text = with_socks_section(_generate_profile(directory))
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    _commit_volume()
    return text


def _stop_process(name, host, port, wait_seconds=2.0):
    old = _PROCESSES.pop(name, None)
    if old is not None and old.poll() is None:
        old.terminate()
        try:
            old.wait(timeout=wait_seconds)
        except subprocess.TimeoutExpired:
            old.kill()
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline and port_open(host, port, timeout=0.2):
        time.sleep(0.1)


def _spawn(name, command, host, port, timeout, restart=False):
    """يشغّل عملية خلفية إن لم يكن المنفذ مفتوحًا، وينتظر جاهزيته."""
    if restart:
        _stop_process(name, host, port)
    elif port_open(host, port):
        return True
    old = _PROCESSES.get(name)
    if old is not None and old.poll() is None:
        old.terminate()
    log_path = Path(os.environ.get("TMPDIR", "/tmp")) / f"{name}.log"
    log_file = open(log_path, "wb")
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_file,
            start_new_session=True,
        )
    finally:
        log_file.close()
    _PROCESSES[name] = process
    ready = _wait_port(host, port, timeout, process)
    if not ready:
        tail = ""
        try:
            tail = log_path.read_text(encoding="utf-8", errors="ignore")[-240:].strip()
        except OSError:
            pass
        if tail:
            print(f"[WARP] {name} لم يفتح المنفذ {port}: {tail}", flush=True)
    return ready


def start_warp_proxy(timeout=30, endpoint_override=None, restart=False):
    if not restart and port_open(SOCKS_HOST, SOCKS_PORT):
        return True
    wireproxy = shutil.which("wireproxy")
    if not wireproxy:
        return False
    config = Path(os.environ.get("TMPDIR", "/tmp")) / PROFILE_NAME
    config.write_text(
        with_socks_section(load_profile(), endpoint_override=endpoint_override),
        encoding="utf-8",
    )
    config.chmod(0o600)
    return _spawn(
        "wireproxy",
        [wireproxy, "-c", str(config)],
        SOCKS_HOST, SOCKS_PORT, timeout, restart=restart,
    )


def start_pot_server(timeout=30):
    binary = shutil.which("bgutil-pot")
    if not binary:
        return False
    return _spawn(
        "bgutil-pot",
        [binary, "server", "--host", POT_HOST, "--port", str(POT_PORT)],
        POT_HOST, POT_PORT, timeout,
    )


def pot_plugin_layout_ok(plugin_dir=None):
    """يتحقق أن مجلد إضافة bgutil يحتوي yt_dlp_plugins مباشرة دون مجلد متداخل."""
    root = Path(plugin_dir or POT_PLUGIN_DIR)
    return (root / "yt_dlp_plugins" / "extractor").is_dir()


def check_exit_ip(timeout=6):
    """يفحص IP الخروج الفعلي عبر socks5h://127.0.0.1:1080 للتأكد من مرور الطلب بـ WARP."""
    try:
        import requests
        response = requests.get(
            EXIT_IP_URL,
            proxies={"http": SOCKS_URL, "https": SOCKS_URL},
            timeout=timeout,
        )
        response.raise_for_status()
        ip = (response.text or "").strip()
        if ip:
            print(f"[WARP] IP الخروج عبر {SOCKS_URL}: {ip}", flush=True)
            return ip
    except Exception as exc:
        print(
            f"[WARP] تعذّر فحص IP الخروج عبر {SOCKS_URL}: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
    return None


def ensure_services():
    """يضمن تشغيل الخدمتين ويعيد ``{"proxy": bool, "pot": bool}``.

    آمن للاستدعاء المتكرر: فحص سريع للمنافذ ثم إعادة تشغيل ما سقط فقط.
    لا يرفع استثناءً؛ الفشل يعني أن المنفذ غير جاهز فيُتجاوز إلى المسار
    القديم بدل إفشال المهمة.
    """
    state = {"proxy": False, "pot": False}
    if not warp_enabled():
        return state
    def _run_starter(key, starter):
        try:
            return key, bool(starter())
        except Exception as e:
            print(
                f"[WARP] تعذّر تشغيل {key}: {type(e).__name__}: {e}",
                flush=True,
            )
            return key, False

    with _LOCK:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(_run_starter, "proxy", start_warp_proxy),
                pool.submit(_run_starter, "pot", start_pot_server),
            ]
            for fut in futs:
                key, ok = fut.result()
                state[key] = ok
    if state["proxy"] and not check_exit_ip():
        # إذا فشل النفق على المنفذ الافتراضي (2408)، نعيد التشغيل مرة واحدة
        # على منفذ Cloudflare WARP البديل (4500) قبل تعطيل البروكسي.
        recovered = False
        try:
            with _LOCK:
                if start_warp_proxy(
                    endpoint_override=DEFAULT_WARP_ENDPOINTS[1],
                    restart=True,
                ):
                    recovered = bool(check_exit_ip())
        except Exception as e:
            print(
                f"[WARP] تعذّرت إعادة تشغيل WARP على المنفذ البديل: "
                f"{type(e).__name__}: {e}",
                flush=True,
            )
        state["proxy"] = recovered
    print(f"[WARP] الجاهزية: {state}", flush=True)
    return state
