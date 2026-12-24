import logging
from io import BytesIO

from flask import Flask, Request, Response, jsonify, render_template, request
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from . import config, db, instagram, schedule, worker, youtube

MAX_FILE_SIZE = 1024 * 1024


class LocalRequest(Request):
    # Keep small credential uploads out of the system temporary directory.
    def _get_file_stream(self, *args: object, **kwargs: object) -> BytesIO:
        return BytesIO()


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _uploaded_text() -> str:
    upload = request.files.get("file")
    if not upload:
        raise ApiError("اختر ملفًا لرفعه.")
    content = upload.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise RequestEntityTooLarge()
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ApiError("تعذّرت قراءة الملف. استخدم ترميز UTF-8.") from None


def _save_channel(channel: dict[str, str]) -> None:
    db.set_setting("channel_title", channel["title"])
    db.set_setting("channel_id", channel["id"])


def _setup() -> db.Row:
    channel = db.get_setting("channel_id") if config.TOKEN_FILE.is_file() else ""
    return {
        "cookies": config.COOKIES_FILE.is_file(),
        "client_secret": config.CLIENT_SECRET_FILE.is_file(),
        "channel_id": channel or None,
        "channel_title": db.get_setting("channel_title") if channel else None,
    }


def _check_ready() -> None:
    try:
        instagram.validate_cookies(config.COOKIES_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise ApiError("ارفع ملف ارتباط إنستجرام أولًا.") from None
    try:
        youtube.validate_client_secret(config.CLIENT_SECRET_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise ApiError("ارفع ملف إعدادات جوجل أولًا.") from None
    if not config.TOKEN_FILE.is_file():
        raise ApiError("اربط قناة يوتيوب أولًا.")


def _start_job() -> None:
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("confirmed") is not True:
        raise ApiError("يجب تأكيد ملكيتك للمحتوى أو حصولك على إذن بنشره.")
    source, privacy = data.get("source", "all"), data.get("privacy", "public")
    if source not in ("all", "posts") or privacy not in ("public", "unlisted", "private"):
        raise ApiError("تحقّق من خيارات المصدر والخصوصية.")
    kids = data.get("made_for_kids", False)
    if not isinstance(kids, bool):
        raise ApiError("حدّد ما إذا كان المحتوى مخصّصًا للأطفال.")
    select_all = data.get("select_all", True)
    if not isinstance(select_all, bool):
        raise ApiError("حدّد طريقة النقل.")
    plan = data.get("schedule", schedule.DEFAULT)
    if not schedule.valid(plan):
        raise ApiError("تحقّق من عدد الفيديوهات والفاصل بالدقائق وساعات الرفع.")
    profile, channel_url = data.get("instagram_url"), data.get("channel_url")
    if not isinstance(profile, str) or not isinstance(channel_url, str):
        raise ApiError("أدخل رابط حساب إنستجرام ورابط قناة يوتيوب.")
    username = instagram.parse_username(profile)
    _check_ready()
    channel = youtube.ensure_channel_matches(channel_url)
    _save_channel(channel)
    # Never persist arbitrary query parameters from a pasted link.
    canonical_url = "https://www.youtube.com/channel/" + channel["id"]
    db.create_job(username, channel["id"], channel["title"], canonical_url, source, privacy,
                  kids, select_all, plan)


def _transfer_ids() -> list[int] | None:
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or len(data) != 1:
        raise ApiError("حدّد الفيديوهات المطلوبة أو اختر نقل الكل.")
    if data.get("all") is True:
        return None
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids or any(
        type(video_id) is not int or not 1 <= video_id < 2**63 for video_id in ids
    ):
        raise ApiError("حدّد فيديو واحدًا على الأقل من القائمة.")
    return ids


def _require_job() -> db.Row:
    job = db.get_job()
    if not job:
        raise ApiError("لا توجد مهمة نقل بعد.", 409)
    return job


def _check_identity(job: db.Row) -> None:
    if job["channel_id"] != _setup()["channel_id"]:
        raise ApiError(worker.CHANNEL_CHANGED, 409)


def create_app(start_worker: bool = True) -> Flask:
    db.init_db()
    app = Flask(__name__)
    app.request_class = LocalRequest
    app.config.update(MAX_CONTENT_LENGTH=MAX_FILE_SIZE + 16384, MAX_FORM_PARTS=4)
    app.json.ensure_ascii = False
    queue = worker.Worker()
    app.extensions["worker"] = queue
    if start_worker:
        queue.start()

    def require_idle() -> None:
        job = db.get_job()
        if job and job["state"] in worker.ACTIVE:
            raise ApiError("هناك مهمة قيد التنفيذ. أوقفها مؤقتًا أولًا.", 409)
        if queue.busy:
            raise ApiError("جارٍ إيقاف العملية الحالية. حاول مرة أخرى بعد لحظات.", 409)

    @app.before_request
    def check_origin() -> None:
        host = request.environ.get("HTTP_HOST", "").lower()
        suffix = "" if config.PORT == 80 else f":{config.PORT}"
        allowed = (config.PUBLIC_HOST,) if config.PUBLIC_HOST else (
            f"localhost{suffix}", f"127.0.0.1{suffix}"
        )
        if host not in allowed:
            raise ApiError("عنوان الخادم غير مسموح به.", 403)
        if config.PUBLIC_HOST and not request.headers.get("X-Remote-User"):
            raise ApiError("يلزم تسجيل الدخول عبر Nginx.", 403)
        if request.method == "POST":
            origin = request.headers.get("Origin")
            expected = config.browser_origin() if config.PUBLIC_HOST else f"http://{host}"
            if request.headers.get("X-Requested-With") != "i2y" or (
                origin is not None and origin != expected
            ):
                raise ApiError("طلب غير مسموح به.", 403)

    @app.after_request
    def secure(response: Response) -> Response:
        response.headers.update({
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; "
                                       "object-src 'none'; base-uri 'none'; form-action 'self'",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        })
        return response

    @app.errorhandler(Exception)
    def handle_error(error: Exception) -> tuple[Response, int]:
        if isinstance(error, ApiError):
            return jsonify(error=str(error)), error.status
        if isinstance(error, (instagram.InstagramError, youtube.YouTubeError)):
            return jsonify(error=str(error)), 400
        if isinstance(error, RequestEntityTooLarge):
            return jsonify(error="الحد الأقصى لحجم الملف ميبيبايت واحد."), 413
        if isinstance(error, HTTPException):
            return jsonify(error="الطلب غير صالح أو الصفحة غير موجودة."), error.code or 400
        logging.error("خطأ في معالجة الطلب (%s)", type(error).__name__)
        return jsonify(error="تعذّرت معالجة الطلب بسبب خطأ داخلي."), 500

    @app.get("/")
    def index() -> str | Response:
        if not ({"code", "state"} <= request.args.keys() or "error" in request.args):
            return render_template("index.html", web_redirect=config.browser_origin() + "/"
                                   if config.PUBLIC_HOST else None)
        with queue.control:
            try:
                require_idle()
                code = "" if "error" in request.args else request.args.get("code", "")
                youtube.complete_oauth(code, request.args.get("state", ""))
                _save_channel(youtube.my_channel())
                queue.wake.set()
                message = "تم ربط قناة يوتيوب."
            except ApiError as error:
                db.pop_setting("oauth_pending")
                message = str(error)
            except youtube.YouTubeError as error:
                message = str(error)
            db.set_setting("oauth_message", message)
        return Response(status=302, headers={"Location": "/"})

    @app.get("/oauth/start")
    def oauth_start() -> Response:
        with queue.control:
            require_idle()
            return Response(status=302, headers={"Location": youtube.authorization_url()})

    @app.get("/api/status")
    def status() -> Response:
        return jsonify(**db.status(), setup=_setup(), message=db.get_setting("oauth_message"))

    @app.get("/api/videos")
    def videos() -> Response:
        page = request.args.get("page", "1")
        if not page.isascii() or not page.isdigit() or len(page) > 9 or int(page) < 1:
            raise ApiError("رقم الصفحة غير صالح.")
        try:
            return jsonify(db.list_videos(request.args.get("status", ""), int(page)))
        except KeyError:
            raise ApiError("حالة الفيديو غير صالحة.") from None

    @app.post("/api/cookies")
    def cookies() -> Response:
        with queue.control:
            require_idle()
            text = _uploaded_text()
            instagram.validate_cookies(text)
            config.write_secret(config.COOKIES_FILE, text)
            return jsonify(message="تم حفظ ملف ارتباط إنستجرام.")

    @app.post("/api/client-secret")
    def client_secret() -> Response:
        with queue.control:
            require_idle()
            text = _uploaded_text()
            youtube.validate_client_secret(text)
            config.write_secret(config.CLIENT_SECRET_FILE, text)
            youtube.disconnect()
            db.pop_setting("oauth_message")
            return jsonify(message="تم حفظ إعدادات جوجل. اربط قناتك الآن.")

    @app.post("/api/disconnect")
    def disconnect() -> Response:
        with queue.control:
            require_idle()
            youtube.disconnect()
            db.pop_setting("oauth_message")
            return jsonify(message="تم إلغاء ربط القناة.")

    @app.post("/api/start")
    def start() -> Response:
        with queue.control:
            require_idle()
            _start_job()
            db.pop_setting("oauth_message")
            queue.wake.set()
            return jsonify(message="بدأ فحص حساب إنستجرام.")

    @app.post("/api/transfer")
    def transfer() -> Response:
        with queue.control:
            ids = _transfer_ids()
            job = _require_job()
            if job["state"] == "scanning" or not job["scan_complete"]:
                raise ApiError("أكمل فحص الحساب أولًا.", 409)
            if job["state"] != "running":
                require_idle()
                _check_ready()
                _check_identity(job)
            if not db.select_videos(ids):
                raise ApiError("لا توجد فيديوهات متاحة للنقل ضمن اختيارك.", 404)
            if job["state"] == "paused" and job["resume_at"]:
                return jsonify(message="أُضيفت الفيديوهات إلى قائمة الانتظار وستُنقل عند استئناف المهمة.")
            if job["state"] == "running":
                return jsonify(message="أُضيفت الفيديوهات إلى قائمة الانتظار.")
            worker.resume(job)
            queue.wake.set()
            return jsonify(message="بدأ نقل الفيديوهات المحدّدة.")

    @app.post("/api/videos/<int:video_id>/unselect")
    def unselect(video_id: int) -> Response:
        with queue.control:
            _require_job()
            if video_id >= 2**63 or not db.unselect_video(video_id):
                raise ApiError("لا يمكن إزالة هذا الفيديو من قائمة الانتظار.", 404)
            return jsonify(message="أُزيل الفيديو من قائمة الانتظار.")

    @app.post("/api/pause")
    def pause() -> Response:
        with queue.control:
            job = _require_job()
            if job["state"] not in worker.ACTIVE and not job["resume_at"]:
                raise ApiError("لا توجد مهمة نشطة لإيقافها.", 409)
            queue.pause()
            return jsonify(message="تم طلب الإيقاف المؤقت.")

    @app.post("/api/resume")
    @app.post("/api/rescan")
    def resume_or_rescan() -> Response:
        with queue.control:
            require_idle()
            job = _require_job()
            rescan = request.path == "/api/rescan"
            if not rescan and job["state"] not in ("paused", "error"):
                raise ApiError("لا توجد مهمة متوقفة لاستئنافها.", 409)
            _check_ready()
            _check_identity(job)
            if rescan:
                db.update_job(state="scanning", scanned=0, scan_complete=0,
                              connection_failures=0, message="", resume_at=None)
            else:
                worker.resume(job)
            queue.wake.set()
            return jsonify(message="بدأ الفحص مجددًا." if rescan else "استؤنفت المهمة.")

    @app.post("/api/videos/<int:video_id>/check")
    def check_publication(video_id: int) -> Response:
        with queue.control:
            job = _require_job()
            if db.get_setting("channel_id") != job["channel_id"]:
                raise ApiError(worker.CHANNEL_CHANGED, 409)
            if video_id >= 2**63 or not db.request_check(video_id):
                raise ApiError("الفيديو غير متاح للفحص أو يجري فحصه بالفعل.", 409)
            if job["state"] not in worker.ACTIVE:
                queue.wake.set()
            return jsonify(message="أُضيف الفيديو لفحص النشر دون إعادة رفعه.")

    @app.post("/api/retry-failed")
    @app.post("/api/videos/<int:video_id>/retry")
    def retry(video_id: int | None = None) -> Response:
        with queue.control:
            job = _require_job()
            if job["state"] == "finished":
                _check_identity(job)
            if not db.retry_failed(video_id):
                raise ApiError("لم يتم العثور على فيديو متعثر لإعادة المحاولة.", 404)
            if job["state"] == "finished":
                queue.wake.set()
            return jsonify(message="أُعيدت الفيديوهات المحددة إلى قائمة الانتظار.")

    return app
