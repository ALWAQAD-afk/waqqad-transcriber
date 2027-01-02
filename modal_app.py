"""تشغيل مفرّغ الوقّاد على Modal كمنصة أساسية.

الفصل المقصود:
- ``web``: نقطة ASGI سريعة تستضيف تطبيق Flask نفسه (ويبهوك تيليجرام،
  صفحات الرفع، الحالة، التنزيل، والتصدير). لا تنفّذ معالجة صوتية ثقيلة.
- ``process_job``: دالة خلفية مستقلة (Modal Function) تنفّذ التنزيل
  (تيليجرام/روابط)، وffmpeg، والتفريغ، والتنقيح، والإرسال. لها مهلة
  طويلة وتنظيف إلزامي لمجلد العمل في ``finally``.

النشر:
    modal deploy modal_app.py

الأسرار:
    أنشئ Secret في Modal باسم ``waqqad-transcriber-env`` يحوي متغيرات
    البيئة نفسها الموجودة في ``.env.example`` (أو غيّر الاسم عبر
    ``MODAL_SECRET_NAMES``). لا تُوضع الأسرار داخل الصورة أو المستودع.

التراجع:
    هذا الملف إضافة مستقلة. يمكن حذفه أو ``git revert`` للالتزام الذي
    أضافه، ويبقى ``app.py`` قادرًا على العمل محليًا أو على Render.
"""

from __future__ import annotations

import os
import traceback
from typing import Any

import modal

APP_NAME = os.environ.get("MODAL_APP_NAME", "waqqad-transcriber").strip()
SECRET_NAMES = [
    name.strip()
    for name in os.environ.get(
        "MODAL_SECRET_NAMES",
        os.environ.get("MODAL_SECRET_NAME", "waqqad-transcriber-env"),
    ).split(",")
    if name.strip()
]

PROJECT_ROOT = "/root/project"

# مجلّد دائم لملف wgcf-profile.conf كي لا يُسجَّل حساب WARP جديد عند كل
# إقلاع. يمكن بدلًا منه وضع الملف في سر Modal: WARP_WGCF_PROFILE_B64.
WARP_DIR = "/warp"
MODAL_WORKER_REGION = (
    os.environ.get("MODAL_WORKER_REGION", "").strip() or None
)
warp_volume = modal.Volume.from_name(
    os.environ.get("WARP_VOLUME_NAME", "waqqad-warp"),
    create_if_missing=True,
)

# تخزين مؤقت سريع لحالة مهام الويب المستقل (PWA) ونصوصها بين حاوية الويب والعامل.
web_jobs_dict = modal.Dict.from_name(
    os.environ.get("WEB_JOBS_DICT_NAME", "waqqad-web-jobs"),
    create_if_missing=True,
)


def _secrets() -> list[modal.Secret]:
    """أسرار Modal المطلوبة. الاسم قابل للتغيير دون تعديل الكود."""
    return [modal.Secret.from_name(name) for name in SECRET_NAMES]


# الصورة تحتوي Python + ffmpeg/ffprobe + Deno + مزوّد PO Token (bgutil)
# عبر Dockerfile.modal، ثم مكتبات requirements.txt وmodal وFastAPI.
# نسخ المشروع المحلي متعمد ليشمل app.py ووحداته وwarraq.html وكل ما يقرأه التطبيق.
image = (
    modal.Image.from_dockerfile("Dockerfile.modal")
    .pip_install_from_requirements("requirements.txt")
    .pip_install(
        "modal>=1.0,<2.0",
        "fastapi[standard]>=0.115",
    )
    # أحدث yt-dlp (يتجاوز تثبيت requirements.txt). وإضافة bgutil القديمة
    # (TypeScript/Deno) تتعارض مع إضافة Rust المثبّتة في Dockerfile.modal
    # (/etc/yt-dlp/plugins)، فتُزال هنا ويُستعمل bgutil-pot عبر HTTP.
    .run_commands(
        "pip install -U yt-dlp yt-dlp-ejs PySocks",
        "pip uninstall -y bgutil-ytdlp-pot-provider",
    )
    .add_local_dir(
        ".",
        remote_path=PROJECT_ROOT,
        copy=True,
        ignore=[
            ".git",
            ".git/**",
            ".venv",
            ".venv/**",
            "venv",
            "venv/**",
            "__pycache__",
            "**/__pycache__",
            "*.pyc",
            ".pytest_cache",
            ".env",
            ".env.*",
        ],
    )
    .workdir(PROJECT_ROOT)
    .env({
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": PROJECT_ROOT,
        "TMPDIR": "/tmp",
        "DENO_DIR": "/opt/bgutil/server/.cache/deno",
        "WAQQAD_MODAL_MODE": "1",
        # تفعيل بروكسي WARP ومزوّد PO Token المحليين (warp_services.py).
        "WAQQAD_WARP": "1",
        "WARP_STATE_DIR": WARP_DIR,
    })
)

app = modal.App(APP_NAME)


@app.function(
    image=image,
    secrets=_secrets(),
    timeout=10 * 60,
    cpu=1.0,
    memory=1024,
)
@modal.concurrent(max_inputs=100)
@modal.asgi_app()
def web():
    """نقطة الويب السريعة: Flask عبر ASGI/WSGI داخل Modal.

    استخدام ``modal.asgi_app`` يمنحنا ASGI واحدًا يمكن لـ Modal توسيعه
    أفقيًا، بينما يبقى منطق المسارات في ``app.py`` كما هو دون تكرار.
    """
    os.environ.setdefault("WAQQAD_MODAL_MODE", "1")
    os.environ.setdefault("TMPDIR", "/tmp")

    from fastapi import FastAPI
    from starlette.middleware.wsgi import WSGIMiddleware

    from app import app as flask_app

    api = FastAPI(
        title="Waqqad Transcriber (Modal)",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    import web_standalone

    web_standalone.register_web_routes(
        api,
        web_jobs_dict,
        lambda job_payload: process_job.spawn(job_payload),
    )

    # Mount at root so all existing Flask routes and webhooks keep working.
    api.mount("/", WSGIMiddleware(flask_app))
    return api


def _mark_worker_failure(waqqad, job_id: str, exc: BaseException) -> None:
    """تسجيل فشل غير متوقع في دالة Modal دون إخفائه عن لوحة Modal."""
    try:
        job = waqqad.get_job(job_id) or {}
        if job.get("status") in {"completed", "failed"}:
            return
        waqqad.update_job(
            job_id,
            status="failed",
            stage="error",
            error=f"Modal worker failed: {type(exc).__name__}: {exc}",
            processing_backend="modal",
        )
        waqqad.log_transcription_failure(job_id)
    except Exception as update_error:
        print(
            f"[MODAL WORKER] could not mark job {job_id} failed: "
            f"{update_error}",
            flush=True,
        )


@app.function(
    image=image,
    secrets=_secrets(),
    timeout=6 * 60 * 60,
    cpu=2.0,
    memory=4096,
    region=MODAL_WORKER_REGION,
    volumes={WARP_DIR: warp_volume},
)
def process_job(payload: dict[str, Any]) -> dict[str, Any]:
    """الدالة الثقيلة: تنزيل + ffmpeg + تفريغ + تنقيح + إرسال.

    ``payload`` أنواعه:
      - upload: يمرّر بايتات الملف من حاوية الويب إلى هنا.
      - bot: يمرّر بيانات مرفق تيليجرام، وتنزّله هذه الدالة بنفسها.
      - url: يمرّر الرابط، وتنزّله هذه الدالة بنفسها.
      - deepgram_finalize: نتيجة callback جاهزة تُحفظ وتُرسل هنا.

    لا تُستخدم أي مسارات محلية من حاوية الويب؛ كل مسار يُبنى من job_id
    داخل حاوية العامل. التنظيف في ``finally`` إلزامي في كل الحالات.
    """
    # يجب ضبط هذه الرايات قبل استيراد app لأن الإعدادات تُقرأ عند الاستيراد.
    os.environ["WAQQAD_MODAL_MODE"] = "1"
    os.environ["WAQQAD_MODAL_WORKER"] = "1"
    os.environ["WAQQAD_SYNC_REFINE"] = "1"
    os.environ.setdefault("TMPDIR", "/tmp")

    import app as waqqad

    job_id = str(payload.get("job_id") or "").strip()
    kind = str(payload.get("kind") or "").strip()

    if not job_id or kind not in {
        "upload", "web_upload", "bot", "url", "deepgram_finalize"
    }:
        raise ValueError(f"Invalid Modal job payload: {payload!r}")

    # تشغيل wireproxy وbgutil-pot فقط لمهام الروابط (url): مهام الرفع
    # والبوت وإنهاء Deepgram لا تحتاج يوتيوب، فيُوفّر 2-8 ثوانٍ وذاكرة
    # عمليتين خلفيتين في كل مهمة غير رابط.
    if (
        kind == "url"
        and os.environ.get("WAQQAD_WARP", "1").strip() not in {"0", "false", "no"}
    ):
        import warp_services
        warp_services.ensure_services()

    try:
        if kind == "web_upload":
            import web_standalone
            return web_standalone.run_web_upload_job(
                waqqad,
                payload,
                web_jobs_dict,
            )

        elif kind == "upload":
            file_bytes = payload.pop("file_bytes", None)
            if not isinstance(file_bytes, (bytes, bytearray)):
                raise ValueError("upload payload is missing file_bytes")

            file_size = len(file_bytes)
            filename = waqqad._safe_upload_name(
                payload.get("filename") or "upload"
            )
            destination = (
                waqqad.get_work_dir(job_id) / "original" / filename
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(file_bytes)
            # تحرير ذاكرة الملف فور الكتابة للقرص قبل ffmpeg وCohere.
            del file_bytes
            waqqad.update_job(
                job_id,
                stage="processing",
                file_size_bytes=file_size,
            )
            waqqad.process_transcription_job(job_id, destination)

        elif kind == "bot":
            attachment = payload.get("attachment") or {}
            filename = waqqad._safe_upload_name(
                attachment.get("file_name") or "attachment"
            )
            destination = (
                waqqad.get_work_dir(job_id) / "original" / filename
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            waqqad.run_bot_job(job_id, attachment, destination)

        elif kind == "url":
            url = str(payload.get("url") or "").strip()
            if not url:
                raise ValueError("url payload is empty")
            destination = waqqad.get_work_dir(job_id) / "original"
            destination.mkdir(parents=True, exist_ok=True)
            waqqad.run_url_job(
                job_id,
                url,
                destination,
                bool(payload.get("notify", True)),
            )

        else:  # deepgram_finalize
            transcript = str(payload.get("transcript") or "")
            if not transcript.strip():
                raise ValueError("deepgram_finalize transcript is empty")
            waqqad.finalize_transcript(
                job_id,
                transcript,
                engine="deepgram",
            )

        return {"status": "ok", "job_id": job_id, "kind": kind}

    except Exception as exc:
        print(
            f"[MODAL WORKER] job {job_id} ({kind}) failed: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
        traceback.print_exc()
        if kind != "web_upload":
            _mark_worker_failure(waqqad, job_id, exc)
        # إعادة الرفع تُظهر الفشل في Modal وتسمح للمراقبة بالتقاطه.
        raise

    finally:
        # تنظيف إلزامي حتى لو فشل التنزيل أو ffmpeg أو الإرسال أو التنقيح.
        waqqad.cleanup_job_workdir(job_id)
