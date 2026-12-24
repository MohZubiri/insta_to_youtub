"use strict";

const byId = id => document.getElementById(id);
const number = new Intl.NumberFormat("ar-EG-u-nu-latn").format;
const form = byId("transfer");
const busyStates = ["running", "scanning"];
const states = {
    scanning: "جارٍ الفحص", running: "جارٍ النقل", paused: "متوقف مؤقتًا",
    finished: "انتهت قائمة النقل", error: "توقّف بسبب خطأ",
};
const stages = {
    pending: "في الانتظار", downloading: "جارٍ التنزيل", uploading: "جارٍ الرفع",
    done: "تم الرفع", failed: "تعذّر النقل",
};
const publications = {
    unchecked: "لم يُفحص النشر", queued: "بانتظار فحص النشر", processing: "قيد المعالجة",
    confirming: "عام · بانتظار تأكيد ثانٍ", public: "منشور للعامة بحسب يوتيوب",
    private: "خاص", unlisted: "غير مدرج", rejected: "مرفوض أو فشلت المعالجة",
    blocked: "محظور", restricted: "مشاهدة محدودة", review: "يحتاج إلى مراجعة",
    missing: "غير متاح حاليًا", retrying: "تعذّر الفحص مؤقتًا",
};
const emptyList = {
    available: "لا توجد فيديوهات متاحة للاختيار.",
    waiting: "لا توجد فيديوهات في الانتظار.",
    done: "لم يُنقل أي فيديو بعد.",
    review: "لا توجد فيديوهات بانتظار التأكيد أو المراجعة.",
    failed: "لا توجد فيديوهات متعثرة.",
};

const picks = new Set();
let waitingForSelection = false;
let statusData = null;
let posting = false;
let polling = false;
let refreshQueued = false;
let filter = "waiting";
let page = 1;
let previousList = "";
let edited = false;
let showDashboard = false;
let noticeTimer;

class ApiError extends Error {}

function setText(id, text) {
    const node = byId(id);
    if (node.textContent !== text) node.textContent = text;
}

function notify(message, error = false, temporary = false) {
    clearTimeout(noticeTimer);
    byId("notice").hidden = !message;
    setText("notice", message);
    if (error) byId("notice").scrollIntoView({block: "nearest"});
    if (temporary) noticeTimer = setTimeout(() => notify(""), 6000);
}

function setupReady(setup) {
    return Boolean(setup.cookies && setup.client_secret && setup.channel_id);
}

function updateStart() {
    setText("start", form.elements.select_all.value === "true" ? "بدء النقل" : "فحص الحساب");
}

function readPlan() {
    const f = form.elements;
    return {limit: f.limit.valueAsNumber, minutes: f.minutes.valueAsNumber,
        start: f.window_start.value, end: f.window_end.value};
}

function showPlan() {
    const plan = readPlan();
    const hours = plan.start === plan.end ? "طوال اليوم" : `من ${plan.start} إلى ${plan.end} بتوقيت الرياض`;
    setText("plan-summary", plan.limit && plan.minutes && plan.start && plan.end
        ? `حتى ${plan.limit} خلال ٢٤ ساعة، بفاصل ${plan.minutes} دقيقة، ${hours}.` : "");
}

let resumeDeadline = null;
function countdown() {
    if (resumeDeadline === null) return;
    const left = Math.max(0, Math.ceil((resumeDeadline - performance.now()) / 1000));
    setText("countdown", [Math.floor(left / 3600), Math.floor(left / 60) % 60, left % 60]
        .map(value => String(value).padStart(2, "0")).join(":"));
}

function renderSetup(setup, job) {
    const ready = setupReady(setup);
    if (!statusData || ready !== setupReady(statusData.setup)) {
        byId("setup").open = !ready;
    }
    setText("setup-title", ready ? "اكتمل الإعداد" : "إعداد الحسابات");
    setText("channel-name", setup.channel_title || "");
    if (setup.channel_id) {
        setText("youtube-info", "القناة المرتبطة بحساب جوجل جاهزة للرفع.");
    } else if (setup.client_secret) {
        setText("youtube-info", "ملف بيانات الاعتماد جاهز. اربط قناتك الآن.");
    } else {
        setText("youtube-info", "اختر ملف بيانات اعتماد جوجل بصيغة JSON، ثم اربط قناتك.");
    }
    setText("client-label", setup.client_secret ? "تغيير ملف JSON" : "اختيار ملف JSON");
    setText("connect", setup.channel_id ? "إعادة الربط" : "ربط يوتيوب");
    byId("disconnect").hidden = !setup.channel_id;
    setText("cookies-label", setup.cookies ? "تغيير ملف الجلسة" : "اختيار ملف الجلسة");
    setText("cookies-status", setup.cookies ? "الملف جاهز" : "");

    const lastJob = statusData?.job;
    const accountChanged = job?.instagram_username !== lastJob?.instagram_username ||
        job?.channel_id !== lastJob?.channel_id;
    if (accountChanged) {
        picks.clear();
        waitingForSelection = false;
    }
    if (job && !edited && (accountChanged || job.privacy !== lastJob?.privacy ||
        job.source !== lastJob?.source || job.made_for_kids !== lastJob?.made_for_kids ||
        job.select_all !== lastJob?.select_all || JSON.stringify(job.schedule) !== JSON.stringify(lastJob?.schedule))) {
        form.elements.instagram_url.value = "https://www.instagram.com/" + job.instagram_username + "/";
        form.elements.channel_url.value = job.channel_url;
        form.elements.source.value = job.source;
        form.elements.privacy.value = job.privacy;
        form.elements.made_for_kids.checked = job.made_for_kids;
        form.elements.select_all.value = String(job.select_all);
        form.elements.limit.value = job.schedule.limit;
        form.elements.minutes.value = job.schedule.minutes;
        form.elements.window_start.value = job.schedule.start;
        form.elements.window_end.value = job.schedule.end;
        showPlan();
        updateStart();
    }
    let hint = "";
    if (!ready) hint = "أكمل إعداد الحسابات أولًا.";
    else if (busyStates.includes(job?.state)) hint = "أوقف النقل مؤقتًا لتغيير الإعدادات.";
    else if (job?.state === "paused") hint = "سيحلّ النقل الجديد محلّ العملية المتوقفة مع حفظ السجل.";
    byId("form-hint").hidden = !hint;
    setText("form-hint", hint);
}

function setPicked(id, checked) {
    if (checked) picks.add(id);
    else picks.delete(id);
}

function updateSelection(blocked) {
    const boxes = byId("videos").querySelectorAll("input");
    const available = statusData?.counters.available || 0;
    const visible = filter === "available" && statusData?.job?.scan_complete &&
        boxes.length > 0 && available > 0;
    byId("selection").hidden = !visible;
    let checked = 0;
    for (const box of boxes) {
        box.disabled = blocked || !visible;
        box.checked = picks.has(Number(box.value));
        if (box.checked) checked++;
    }
    const selectPage = byId("select-page");
    selectPage.disabled = blocked || !visible;
    selectPage.checked = checked > 0 && checked === boxes.length;
    selectPage.indeterminate = checked > 0 && checked < boxes.length;
    setText("transfer-selected", `نقل المحدّد (${number(picks.size)})`);
    setText("transfer-all", `نقل الكل (${number(available)})`);
    byId("transfer-selected").disabled = blocked || !visible || !picks.size;
    byId("transfer-all").disabled = blocked || !visible;
}

function updateControls() {
    const blocked = posting || !byId("offline").hidden || !statusData;
    const active = busyStates.includes(statusData?.job?.state);
    const setup = statusData?.setup;
    for (const id of ["client-secret", "cookies", "disconnect", "fields"]) {
        byId(id).disabled = blocked || active;
    }
    const connect = byId("connect");
    if (blocked || active || !setup.client_secret) {
        connect.removeAttribute("href");
        connect.setAttribute("aria-disabled", "true");
    } else {
        connect.href = "/oauth/start";
        connect.removeAttribute("aria-disabled");
    }
    byId("start").disabled = blocked || active || !setupReady(setup);
    byId("pause").disabled = blocked;
    byId("resume").disabled = byId("rescan").disabled = blocked || !setupReady(setup);
    byId("retry-failed").disabled = blocked;
    for (const button of byId("videos").querySelectorAll("button")) button.disabled = blocked;
    updateSelection(blocked);
}

function renderDashboard({job, current, counters, resume_at}) {
    const active = busyStates.includes(job?.state);
    const waiting = job?.state === "paused" && job.scan_complete && !resume_at &&
        counters.remaining === 0 && counters.available > 0;
    if (waiting && !waitingForSelection) setFilter("available");
    waitingForSelection = waiting;
    document.querySelector(".workspace").classList.toggle("active", Boolean(job));
    setText("state", resume_at ? "انتظار تلقائي" : waiting ? "بانتظار اختيارك" : states[job?.state] || "لم يبدأ");
    byId("daily").hidden = !job;
    if (job) setText("daily", `رفعات القناة عبر التطبيق اليوم بتوقيت الرياض: ${number(job.uploads_today)} · آخر ٢٤ ساعة: ${number(job.uploads_24h)} من ${number(job.schedule.limit)}`);
    byId("account").hidden = !job;
    if (job) setText("account", `من \u2066@${job.instagram_username}\u2069 إلى \u2068${job.channel_title}\u2069`);
    for (const id of ["done", "failed", "remaining", "total"]) setText(id, number(counters[id]));
    byId("publication-summary").hidden = !counters.done;
    if (counters.done) {
        setText("publication-summary", `عام بحسب يوتيوب: ${number(job.published)} · للفحص والمراجعة: ${number(counters.done - job.published)}`);
    }
    const completed = counters.done + counters.failed;
    const progress = counters.total ? Math.floor(completed * 100 / counters.total) : 0;
    setText("overview", job?.state === "scanning"
        ? "عدد الفيديوهات المكتشفة حتى الآن: " + number(counters.scanned)
        : "تقدّم معالجة القائمة");
    byId("overall").value = progress;
    setText("overall-percent", number(progress) + "٪");
    byId("current").hidden = !current;
    if (current) {
        setText("caption", current.caption || "فيديو بلا وصف");
        setText("stage", stages[current.stage]);
        setText("percent", number(current.progress) + "٪");
        byId("video-progress").value = current.progress;
    }
    byId("job-info").hidden = !(job?.message || resume_at);
    setText("reason", job?.message || "");
    setText("resume-at", resume_at
        ? "الاستئناف التلقائي بتوقيتك المحلي: " + new Date(resume_at).toLocaleString("ar-EG-u-nu-latn")
        : "");
    byId("controls").hidden = !job;
    resumeDeadline = resume_at ? performance.now() + Date.parse(resume_at) - Date.parse(job.server_time) : null;
    byId("countdown").hidden = !resume_at;
    countdown();
    byId("pause").hidden = !active && !resume_at;
    setText("pause", resume_at ? "إيقاف الاستئناف التلقائي" : "إيقاف مؤقت");
    byId("resume").hidden = Boolean(resume_at) || waiting || !["paused", "error"].includes(job?.state);
    byId("rescan").hidden = active;
    if (job?.state === "finished" && statusData?.job?.state !== "finished" && filter === "waiting") {
        setFilter(counters.failed ? "failed" : "done");
    }
    byId("retry-failed").hidden = filter !== "failed" || !counters.failed;
    setText("available-count", counters.available ? `(${number(counters.available)})` : "");
    setText("fail-count", counters.failed ? `(${number(counters.failed)})` : "");
    if (showDashboard) {
        document.querySelector(".dashboard").scrollIntoView({block: "nearest"});
        showDashboard = false;
    }
}

function videoLink(text, href) {
    const link = document.createElement("a");
    link.dir = "ltr";
    link.textContent = text;
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
}

function videoItem(video) {
    const li = document.createElement("li");
    const caption = document.createElement("strong");
    caption.dir = "auto";
    caption.textContent = video.caption.split("\n").find(line => line.trim()) || "فيديو بلا وصف";
    if (filter === "available") {
        const label = document.createElement("label");
        label.className = "check";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.value = video.id;
        box.addEventListener("change", () => {
            setPicked(video.id, box.checked);
            updateControls();
        });
        label.append(box, caption);
        li.append(label);
    } else {
        li.append(caption);
    }
    const info = document.createElement("p");
    const stage = filter === "available" ? "" : stages[video.status];
    info.textContent = [video.taken_at.slice(0, 10), stage, video.error]
        .filter(Boolean).join(" · ");
    const links = document.createElement("div");
    links.className = "links";
    links.append(videoLink("إنستجرام", "https://www.instagram.com/p/" + encodeURIComponent(video.shortcode) + "/"));
    if (video.youtube_id) {
        const badge = document.createElement("strong");
        badge.className = "publication";
        badge.dataset.state = video.publication;
        badge.textContent = publications[video.publication] || publications.review;
        li.append(badge);
        const checked = video.checked_at ? "آخر فحص " + new Date(video.checked_at * 1000).toLocaleString("ar-EG") : "";
        info.textContent = [video.taken_at.slice(0, 10), video.publication_note,
            video.retained ? "النسخة محفوظة على الخادم" : "", checked,
            video.checking ? "الفحص التلقائي مفعّل" : ""].filter(Boolean).join(" · ");
        links.append(videoLink("يوتيوب", "https://www.youtube.com/watch?v=" + encodeURIComponent(video.youtube_id)));
        links.append(videoLink("استوديو يوتيوب", "https://studio.youtube.com/video/" + encodeURIComponent(video.youtube_id) + "/edit"));
        if (!["queued", "confirming"].includes(video.publication)) {
            const check = document.createElement("button");
            check.className = "compact";
            check.textContent = "فحص النشر";
            check.addEventListener("click", () => post(`videos/${video.id}/check`));
            links.append(check);
        }
    }
    const remove = filter === "waiting" && video.status === "pending";
    if (remove || video.status === "failed") {
        const action = remove ? "unselect" : "retry";
        const button = document.createElement("button");
        button.className = "compact";
        button.textContent = remove ? "إزالة" : "إعادة المحاولة";
        button.addEventListener("click", () => post(`videos/${video.id}/${action}`));
        links.append(button);
    }
    li.append(info, links);
    return li;
}

function renderList(data) {
    const pages = data?.pages || 0;
    if (page > Math.max(1, pages)) {
        page = Math.max(1, pages);
        refreshQueued = true;
        return;
    }
    const snapshot = JSON.stringify([filter, data]);
    if (previousList === snapshot) return;
    previousList = snapshot;
    byId("videos").replaceChildren(...(data?.videos || []).map(videoItem));
    byId("empty").hidden = Boolean(data?.videos.length);
    setText("empty", data ? emptyList[filter] : "ستظهر الفيديوهات هنا بعد فحص الحساب.");
    byId("pages").hidden = pages < 2;
    byId("previous").disabled = page <= 1;
    byId("next").disabled = page >= pages;
    setText("page", `صفحة ${number(page)} من ${number(pages)}`);
}

async function request(url, options = {}) {
    const response = await fetch(url, {signal: AbortSignal.timeout(options.method ? 60000 : 8000), ...options});
    const result = await response.json();
    if (!response.ok) throw new ApiError(result.error || "تعذّر تنفيذ الطلب.");
    return result;
}

async function refresh() {
    if (posting || polling) {
        refreshQueued = true;
        return;
    }
    polling = true;
    refreshQueued = false;
    try {
        const data = await request("/api/status");
        if (posting || refreshQueued) return;
        if (data.message && data.message !== statusData?.message) notify(data.message);
        renderSetup(data.setup, data.job);
        renderDashboard(data);
        statusData = data;
        const query = `/api/videos?status=${filter}&page=${page}`;
        const list = data.job ? await request(query) : null;
        if (!posting && !refreshQueued) renderList(list);
        byId("offline").hidden = true;
        byId("connection").classList.add("online");
        setText("connection", "الخادم متصل");
    } catch {
        byId("offline").hidden = false;
        byId("connection").classList.remove("online");
        setText("connection", "انقطع الاتصال");
    } finally {
        polling = false;
        updateControls();
        if (refreshQueued && !posting) refresh();
    }
}

async function post(action, body) {
    if (posting) return;
    posting = true;
    updateControls();
    notify("");
    try {
        const headers = {"X-Requested-With": "i2y"};
        if (typeof body === "string") headers["Content-Type"] = "application/json";
        const result = await request("/api/" + action, {method: "POST", headers, body});
        notify(result.message || "", false, true);
        if (action === "start" || action === "transfer") {
            picks.clear();
            setFilter("waiting");
        }
        if (action === "start" || action === "rescan") waitingForSelection = false;
        if (action === "start") {
            form.elements.confirmed.checked = false;
            edited = false;
            showDashboard = true;
        }
    } catch (error) {
        notify(error instanceof ApiError ? error.message : "تعذّر الاتصال بالخادم.", true);
    } finally {
        posting = false;
        refresh();
    }
}

function setFilter(status) {
    filter = status;
    page = 1;
    byId("selection").hidden = true;
    for (const button of byId("filters").children) {
        button.setAttribute("aria-pressed", String(button.dataset.status === filter));
    }
}

form.elements.select_all.addEventListener("change", updateStart);
byId("plan").addEventListener("input", showPlan);
showPlan();
setInterval(countdown, 1000);
form.addEventListener("input", event => {
    edited = true;
    event.target.setCustomValidity("");
});
form.addEventListener("invalid", event => {
    if (byId("plan").contains(event.target)) {
        byId("plan").open = true;
        return;
    }
    event.target.setCustomValidity(event.target.type === "checkbox"
        ? "أكّد حقك في إعادة نشر المحتوى قبل البدء."
        : "أدخل رابط الحساب أو القناة.");
}, true);
form.addEventListener("submit", event => {
    event.preventDefault();
    const fields = form.elements;
    post("start", JSON.stringify({
        instagram_url: fields.instagram_url.value.trim(),
        channel_url: fields.channel_url.value.trim(),
        privacy: fields.privacy.value,
        source: fields.source.value,
        select_all: fields.select_all.value === "true",
        schedule: readPlan(),
        made_for_kids: fields.made_for_kids.checked,
        confirmed: fields.confirmed.checked,
    }));
});

for (const id of ["cookies", "client-secret"]) {
    byId(id).addEventListener("change", event => {
        const file = event.target.files[0];
        if (!file) return;
        event.target.value = "";
        if (file.size > 1024 * 1024) {
            notify("يجب ألّا يتجاوز حجم الملف 1 ميبيبايت.", true);
            return;
        }
        const data = new FormData();
        data.append("file", file);
        post(id, data);
    });
}
for (const id of ["disconnect", "pause", "resume", "rescan", "retry-failed"]) {
    byId(id).addEventListener("click", () => post(id));
}
byId("select-page").addEventListener("change", event => {
    for (const box of byId("videos").querySelectorAll("input")) {
        setPicked(Number(box.value), event.target.checked);
    }
    updateControls();
});
byId("transfer-selected").addEventListener("click", () => {
    post("transfer", JSON.stringify({ids: [...picks]}));
});
byId("transfer-all").addEventListener("click", () => {
    const count = number(statusData.counters.available);
    if (window.confirm(`هل تريد نقل كل الفيديوهات المتاحة (${count})؟`)) {
        post("transfer", JSON.stringify({all: true}));
    }
});
for (const button of byId("filters").children) {
    button.addEventListener("click", () => {
        setFilter(button.dataset.status);
        refresh();
    });
}
byId("previous").addEventListener("click", () => {
    if (page > 1) page--;
    refresh();
});
byId("next").addEventListener("click", () => {
    page++;
    refresh();
});

refresh();
setInterval(() => {
    if (!posting && !polling) refresh();
}, 2000);
