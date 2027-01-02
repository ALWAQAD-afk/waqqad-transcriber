"""مسارات الويب المستقل (PWA) لبوت «الوقّاد» على Modal دون اعتماد على تليجرام.

يستعمل هذا الملف محرّك التفريغ نفسه في ``app.py`` (Cohere 2 أساسًا،
وDeepgram احتياطًا، وتنقيح Gemini)، ويخزّن حالة المهام والنصوص مؤقتًا
في ``modal.Dict`` (``waqqad-web-jobs``) بدل ربطها بحسابات تليجرام.
"""

import hmac
import mimetypes
import os
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

import requests

DEFAULT_ALLOWED_ORIGINS = ["https://alwaqad-afk.github.io"]


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _allowed_origins() -> list[str]:
    raw = os.environ.get("WEB_ALLOWED_ORIGINS", "").strip()
    if not raw:
        return list(DEFAULT_ALLOWED_ORIGINS)
    origins = [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
    return origins or list(DEFAULT_ALLOWED_ORIGINS)


def _dict_put(store: Any, job_id: str, data: dict[str, Any]) -> None:
    store[str(job_id)] = data


def _dict_get(store: Any, job_id: str) -> Optional[dict[str, Any]]:
    val = store.get(str(job_id))
    return dict(val) if isinstance(val, dict) else None


def _dict_update(store: Any, job_id: str, **updates: Any) -> dict[str, Any]:
    current = _dict_get(store, job_id) or {"job_id": str(job_id)}
    current.update(updates)
    _dict_put(store, job_id, current)
    return current


def _public_web_job(job: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "job_id": job.get("job_id"),
        "status": job.get("status"),
        "stage": job.get("stage"),
        "error": job.get("error"),
        "original_filename": job.get("original_filename"),
        "file_size_bytes": job.get("file_size_bytes"),
        "engine": job.get("engine"),
        "current_part": job.get("current_part"),
        "total_parts": job.get("total_parts"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
        "processing_seconds": job.get("processing_seconds"),
        "refine_status": job.get("refine_status") or "disabled",
    }
    if job.get("status") == "completed":
        payload["transcript"] = job.get("transcript") or ""
        if job.get("refined_conservative"):
            payload["refined_conservative"] = job.get("refined_conservative")
        if job.get("refined_liberal"):
            payload["refined_liberal"] = job.get("refined_liberal")
    return payload


def register_web_routes(
    api: Any,
    web_jobs_dict: Any,
    spawn_worker_fn: Callable[[dict[str, Any]], Any],
) -> None:
    """تسجيل مسارات الويب المستقل وCORS على تطبيق FastAPI في Modal."""
    from fastapi import Request, Response
    from fastapi.responses import JSONResponse
    from starlette.concurrency import run_in_threadpool

    allowed_origins = set(_allowed_origins())

    @api.middleware("http")
    async def _web_api_cors_middleware(request: Request, call_next):
        if not request.url.path.startswith("/api/web/"):
            return await call_next(request)

        origin = (request.headers.get("origin") or "").rstrip("/")
        origin_ok = origin in allowed_origins

        if request.method == "OPTIONS":
            resp = Response(status_code=204)
        else:
            try:
                resp = await call_next(request)
            except Exception as exc:
                print(
                    f"[WEB API ERROR] {request.url.path}: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                resp = JSONResponse(
                    {"error": f"خطأ في الخادم: {type(exc).__name__}: {exc}"},
                    status_code=500,
                )

        if origin_ok:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = (
                "Content-Type, X-Web-Job-Token"
            )
            resp.headers["Access-Control-Max-Age"] = "86400"
        return resp

    @api.post("/api/web/transcribe")
    async def web_transcribe(request: Request):
        form = await request.form()
        uploaded = form.get("file")
        if uploaded is None or not hasattr(uploaded, "read"):
            return JSONResponse({"error": "لم يُرفع ملف."}, status_code=400)

        original_name = (getattr(uploaded, "filename", None) or "").strip()
        if not original_name:
            return JSONResponse({"error": "اسم الملف فارغ."}, status_code=400)

        file_bytes = await uploaded.read()
        if not file_bytes:
            return JSONResponse({"error": "الملف فارغ."}, status_code=400)

        web_refine = _truthy(form.get("refine"), default=True)
        job_id = str(uuid.uuid4())
        web_token = secrets.token_urlsafe(24)

        job_data: dict[str, Any] = {
            "job_id": job_id,
            "source": "web_standalone",
            "web_token": web_token,
            "web_refine": web_refine,
            "status": "queued",
            "stage": "queued",
            "error": None,
            "original_filename": original_name,
            "file_size_bytes": len(file_bytes),
            "engine": None,
            "current_part": None,
            "total_parts": None,
            "started_at": time.time(),
            "completed_at": None,
            "processing_seconds": None,
            "refine_status": "pending" if web_refine else "disabled",
        }
        await run_in_threadpool(_dict_put, web_jobs_dict, job_id, job_data)

        try:
            await run_in_threadpool(
                spawn_worker_fn,
                {
                    "job_id": job_id,
                    "kind": "web_upload",
                    "filename": original_name,
                    "file_bytes": file_bytes,
                    "web_refine": web_refine,
                },
            )
        except Exception as exc:
            await run_in_threadpool(
                _dict_update,
                web_jobs_dict,
                job_id,
                status="failed",
                stage="error",
                error=f"تعذّر تشغيل المهمة على الخادم: {type(exc).__name__}",
            )
            return JSONResponse(
                {
                    "job_id": job_id,
                    "status": "failed",
                    "error": "تعذّر تشغيل المهمة على الخادم الآن. أعد المحاولة بعد قليل.",
                },
                status_code=503,
            )

        return JSONResponse(
            {
                "job_id": job_id,
                "token": web_token,
                "status": "queued",
                "backend": "modal",
            },
            status_code=202,
        )

    @api.get("/api/web/status/{job_id}")
    async def web_job_status(job_id: str, request: Request):
        supplied = (
            request.headers.get("x-web-job-token")
            or request.query_params.get("token")
            or ""
        ).strip()
        if not supplied:
            return JSONResponse({"error": "رمز المهمة مفقود."}, status_code=401)

        job = await run_in_threadpool(_dict_get, web_jobs_dict, job_id)
        if not job or job.get("source") != "web_standalone":
            return JSONResponse({"error": "المهمة غير موجودة."}, status_code=404)

        expected = str(job.get("web_token") or "")
        if not expected or not hmac.compare_digest(expected, supplied):
            return JSONResponse({"error": "رمز المهمة غير صحيح."}, status_code=403)

        return JSONResponse(_public_web_job(job), status_code=200)


def _transcribe_deepgram_sync(waqqad: Any, input_file: Path) -> str:
    """استدعاء Deepgram Nova-3 متزامنًا كبديل احتياطي لمهام الويب المستقل."""
    api_key = getattr(waqqad, "DEEPGRAM_API_KEY", None)
    if not api_key:
        raise RuntimeError("DEEPGRAM_API_KEY غير مضبوط على الخادم.")

    content_type = mimetypes.guess_type(str(input_file))[0] or "audio/mpeg"
    url = "https://api.deepgram.com/v1/listen"
    params = {
        "model": "nova-3",
        "language": "ar",
        "smart_format": "true",
    }
    headers = {
        "Authorization": f"Token {api_key}",
        "Content-Type": content_type,
    }
    with open(input_file, "rb") as audio_fp:
        resp = requests.post(
            url,
            params=params,
            headers=headers,
            data=audio_fp,
            timeout=15 * 60,
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"Deepgram HTTP {resp.status_code}: {resp.text[:300]}")

    data = resp.json()
    transcript = (
        data["results"]["channels"][0]["alternatives"][0]["transcript"]
    )
    if not str(transcript or "").strip():
        raise RuntimeError("عاد Deepgram بنص فارغ.")
    return str(transcript).strip()


def run_web_upload_job(
    waqqad: Any,
    payload: dict[str, Any],
    web_jobs_dict: Any,
) -> dict[str, Any]:
    """تنفيذ مهمة تفريغ ملف من الويب المستقل داخل عامل Modal."""
    job_id = str(payload.get("job_id") or "").strip()
    file_bytes = payload.pop("file_bytes", None)
    if not job_id or not isinstance(file_bytes, (bytes, bytearray)):
        raise ValueError("Invalid web_upload payload")

    started_at = (_dict_get(web_jobs_dict, job_id) or {}).get("started_at") or time.time()
    filename = waqqad._safe_upload_name(payload.get("filename") or "upload")
    destination = waqqad.get_work_dir(job_id) / "original" / filename
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(file_bytes)
    file_size = len(file_bytes)
    del file_bytes

    _dict_update(
        web_jobs_dict,
        job_id,
        status="processing",
        stage="preparing_audio",
        file_size_bytes=file_size,
    )

    try:
        engine = "cohere"
        transcript = ""

        if not getattr(waqqad, "COHERE_API_KEYS", None):
            _dict_update(
                web_jobs_dict,
                job_id,
                stage="fallback_to_deepgram",
                engine="deepgram",
            )
            _dict_update(web_jobs_dict, job_id, stage="waiting_deepgram")
            transcript = _transcribe_deepgram_sync(waqqad, destination)
            engine = "deepgram"
        else:
            parts = waqqad.prepare_cohere_parts(job_id, destination)
            total_parts = len(parts)
            _dict_update(
                web_jobs_dict,
                job_id,
                stage="transcribing_cohere",
                engine="cohere",
                current_part=1,
                total_parts=total_parts,
            )

            try:
                transcripts_by_index: dict[int, str] = {}
                concurrency = int(getattr(waqqad, "COHERE_CONCURRENCY", 1) or 1)
                max_workers = min(total_parts, concurrency) if total_parts > 1 else 1

                def _run_part(item: tuple[int, Path]) -> tuple[int, str]:
                    idx, part_path = item
                    text, _key_idx = waqqad.cohere_transcribe_part(
                        job_id,
                        part_path,
                        idx,
                        total_parts,
                    )
                    return idx, str(text or "").strip()

                completed_parts = 0
                if max_workers > 1:
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        futures = [
                            pool.submit(_run_part, (i, p))
                            for i, p in enumerate(parts, start=1)
                        ]
                        for fut in as_completed(futures):
                            idx, text = fut.result()
                            transcripts_by_index[idx] = text
                            completed_parts += 1
                            _dict_update(
                                web_jobs_dict,
                                job_id,
                                stage="transcribing_cohere",
                                current_part=completed_parts,
                                total_parts=total_parts,
                            )
                else:
                    for i, part_path in enumerate(parts, start=1):
                        _dict_update(
                            web_jobs_dict,
                            job_id,
                            stage="transcribing_cohere",
                            current_part=i,
                            total_parts=total_parts,
                        )
                        idx, text = _run_part((i, part_path))
                        transcripts_by_index[idx] = text

                _dict_update(web_jobs_dict, job_id, stage="merging")
                transcript = "\n\n".join(
                    transcripts_by_index[i]
                    for i in range(1, total_parts + 1)
                    if transcripts_by_index.get(i)
                ).strip()
                if not transcript:
                    raise RuntimeError("لم يُستخرج نص من الملف الصوتي.")

            except waqqad.CohereUnavailableError as exc:
                print(
                    f"[WEB WORKER] Cohere unavailable for {job_id}: {exc}; "
                    "falling back to Deepgram.",
                    flush=True,
                )
                _dict_update(
                    web_jobs_dict,
                    job_id,
                    stage="fallback_to_deepgram",
                    engine="deepgram",
                )
                _dict_update(web_jobs_dict, job_id, stage="waiting_deepgram")
                transcript = _transcribe_deepgram_sync(waqqad, destination)
                engine = "deepgram"

        completed_at = time.time()
        processing_seconds = max(0.0, completed_at - float(started_at))
        should_refine = (
            bool(payload.get("web_refine", True))
            and bool(getattr(waqqad, "REFINE_ENABLED", False))
            and getattr(waqqad, "refine_document", None) is not None
        )

        # نسجّل الاكتمال والنص الخام فورًا ليصل إلى المتصفح بلا انتظار التنقيح.
        _dict_update(
            web_jobs_dict,
            job_id,
            status="completed",
            stage="done",
            engine=engine,
            transcript=transcript,
            completed_at=completed_at,
            processing_seconds=processing_seconds,
            refine_status="running" if should_refine else "disabled",
        )

        if should_refine:
            any_ok = False
            any_fail = False
            fatal_cls = getattr(waqqad, "GeminiFatalError", None)
            for mode, field_name in (
                ("conservative", "refined_conservative"),
                ("liberal", "refined_liberal"),
            ):
                try:
                    result = waqqad.refine_document(transcript, mode)
                    refined_text = str((result or {}).get("text") or "").strip()
                    if not refined_text:
                        raise RuntimeError("الناتج فارغ")
                    _dict_update(web_jobs_dict, job_id, **{field_name: refined_text})
                    any_ok = True
                except Exception as exc:
                    any_fail = True
                    print(
                        f"[WEB REFINE] {mode} failed for {job_id}: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    if fatal_cls and isinstance(exc, fatal_cls):
                        break

            final_refine = (
                "done" if (any_ok and not any_fail)
                else "partial" if any_ok
                else "failed"
            )
            _dict_update(web_jobs_dict, job_id, refine_status=final_refine)

        return {"status": "ok", "job_id": job_id, "kind": "web_upload"}

    except Exception as exc:
        _dict_update(
            web_jobs_dict,
            job_id,
            status="failed",
            stage="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        raise
