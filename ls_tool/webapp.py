"""The Flask app the team clicks through.

Runs locally with `python run.py serve` and on Vercel as a serverless function
(see api/index.py). Data lives in Supabase, so both talk to the same archive.
Access is behind a login; accounts are created by an admin on the Users page.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import os
import re
import uuid
import zipfile
from typing import Dict, Optional
from urllib.parse import urlparse

from flask import (Flask, abort, g, jsonify, make_response, redirect,
                   render_template, request, send_file, session, url_for)
from werkzeug.datastructures import MultiDict

from . import auth, enrich, export_docx, export_pdf, manual_films, scraper
from . import screenings as scr
from . import store
from .catalog import fold, load_catalog
from .config import OUTPUT_DIR
from .i18n import film_title, minutes_label, norm_lang
from .i18n import t as t_doc
from .ui_strings import ui as ui_string
from .programme import MAX_PROPOSALS, Programme, ProgrammeRequest, generate

# How long a generated proposal stays downloadable. The handover between the
# "generate" and "download" clicks goes through the database, because on Vercel
# the two requests can be served by different instances.
SESSION_DAYS = 14

# Scheduled sync: how many changed film pages one run fetches, and how many at
# a time. Measured against the live site: ~0.37s per film at 6 workers, so 40
# films is around 20s - far inside the 300s a Vercel function may run.
SYNC_MAX_NEW = 40
SYNC_WORKERS = 6
# A run with 12 new films measured ~10s against the live site, and Hobby
# functions may run for 300s, so this is only a floor under the worst case:
# whatever has been fetched by then is saved, and the rest arrives next run.
SYNC_BUDGET_SECONDS = 120

# The same sync started by hand from the archive page. The team is waiting on
# the answer, so it takes a bigger bite and a longer budget; whatever it does
# not reach is reported back and picked up by pressing the button again.
MANUAL_MAX_NEW = 60
MANUAL_BUDGET_SECONDS = 200


def _split(value):
    if not value:
        return []
    return [v.strip() for v in str(value).split(",") if v.strip()]


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _date(value):
    try:
        return _dt.datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- doc handover
# A generated proposal has to survive the trip from the "generate" click to the
# "download" click, which on Vercel can be two different instances. Only the
# inputs travel: film ids, scores and the request. Everything else is rebuilt
# from the catalogue, so a document can never disagree with the archive.

def _request_json(req: ProgrammeRequest) -> dict:
    return dataclasses.asdict(req)


def _request_from_json(raw: dict) -> ProgrammeRequest:
    fields = set(ProgrammeRequest.__dataclass_fields__)
    return ProgrammeRequest(**{k: v for k, v in raw.items() if k in fields})


def _rating(form) -> Optional[str]:
    """The rating is a short list of the usual indexes plus a free-text 'other'."""
    picked = (form.get("rating") or "").strip()
    if picked == "custom":
        picked = (form.get("rating_custom") or "").strip()
    return picked or None


def _download_name(title: str, option: Optional[int], fmt: str, lang: str) -> str:
    """A file name the curator can tell apart in their downloads folder."""
    slug = re.sub(r"[^a-z0-9]+", "-", fold(title)).strip("-") or "programme"
    part = f"-{option}" if option else ""
    return f"{_dt.date.today():%Y%m%d}-{slug[:60]}{part}-{lang}.{fmt}"


def _programme_json(prog: Programme) -> dict:
    return {"ids": [f.id for f in prog.films], "score": prog.score,
            "breakdown": prog.breakdown}


def _programme_from_json(raw: dict, cat, req: ProgrammeRequest) -> Programme:
    films = [f for f in (cat.by_id(i) for i in raw.get("ids") or []) if f]
    return Programme(films=films, score=raw.get("score") or 0.0,
                     breakdown=raw.get("breakdown") or {}, request=req)


def _programmes_json(cat) -> dict:
    """Saved programmes and their films, for the fee panel in the log."""
    out = {}
    for p in _saved_programmes_or_empty():
        films = [f for f in (cat.by_id(i) for i in p.get("film_ids") or []) if f]
        out[str(p["id"])] = {
            "title": p["title"],
            "films": [{"id": f.id, "title": film_title(f, "en")} for f in films],
        }
    return out


def _with_edited_films(prog: Programme, form, cat) -> Programme:
    """The programme as the curator left it: the browser posts the film ids in
    the order shown, after any reordering, removing or adding."""
    raw = form.get("film_ids")
    if raw is None:
        return prog
    ids, seen = [], set()
    for x in _split(raw):
        if x.isdigit() and int(x) not in seen:
            seen.add(int(x))
            ids.append(int(x))
    films = [f for f in (cat.by_id(i) for i in ids) if f]
    if not films:
        return prog
    return Programme(films=films, score=prog.score, breakdown=prog.breakdown,
                     request=prog.request)


def _film_index(cat, lang: str) -> dict:
    """Every film's display data, so the page can redraw an edited programme."""
    return {str(f.id): {
        "t": film_title(f, lang), "d": f.director or "", "y": f.year or "",
        "g": ((f.genre_en or f.genre) if lang == "en" else f.genre) or "",
        "m": f.duration_min or 0, "k": f.keywords_in(lang),
        "u": (f.url_en if lang == "en" and f.url_en else f.url) or "",
    } for f in cat.films}


def _settings(key: str) -> dict:
    """Settings saved on the Settings page; empty until sql/08 has been run."""
    try:
        return store.settings_get(key)
    except Exception:
        return {}


def _fees() -> dict:
    saved = _settings("fees")
    out = dict(scr.DEFAULT_FEES)
    for k in out:
        v = _float(saved.get(k))
        if v is not None and v >= 0:
            out[k] = v
    return out


def _company() -> dict:
    return {k: (v or "").strip() for k, v in _settings("company").items()
            if isinstance(v, str)}


def _saved_programmes_or_empty() -> list:
    """The picker still works before sql/06_saved_programmes.sql has been run."""
    try:
        return store.saved_programmes()
    except Exception:
        return []


def _missing_config() -> list:
    """Environment variables the app cannot run without."""
    return [name for name in ("SUPABASE_URL", "FLASK_SECRET_KEY")
            if not os.environ.get(name)] + (
        [] if (os.environ.get("SUPABASE_SERVICE_KEY")
               or os.environ.get("SUPABASE_SECRET_KEY"))
        else ["SUPABASE_SERVICE_KEY"])


def _config_error_app(missing: list) -> Flask:
    """A one-page app that says what is missing.

    Raising at import time gives an opaque "Internal Server Error" with the
    reason buried in the platform log, which is the worst possible way to learn
    that an environment variable was not set.
    """
    app = Flask(__name__)

    @app.route("/", defaults={"path": ""})
    @app.route("/<path:path>")
    def config_error(path):
        return (
            "<h1>Configuration incomplete</h1>"
            "<p>These environment variables are not set:</p><ul>"
            + "".join(f"<li><code>{name}</code></li>" for name in missing)
            + "</ul><p>Add them in Vercel under Settings &rarr; Environment "
              "Variables (Production and Preview), then redeploy. Locally they "
              "go in <code>.env</code>.</p>",
            503,
        )

    return app


def create_app() -> Flask:
    missing = _missing_config()
    if missing:
        return _config_error_app(missing)

    app = Flask(__name__)
    app.config["catalog"] = None
    app.secret_key = auth.secret_key()
    app.permanent_session_lifetime = _dt.timedelta(days=SESSION_DAYS)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # Vercel serves over HTTPS; locally http://127.0.0.1 must still work.
        SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL")),
    )

    UI_COOKIE = "ui_lang"

    @app.before_request
    def require_login():
        """Everything except the login page needs a signed-in user."""
        endpoint = request.endpoint or ""
        if endpoint in auth.PUBLIC_ENDPOINTS:
            return None
        if request.endpoint is None:
            # Unknown path: let Flask answer 404. Redirecting here would loop
            # forever if the host ever rewrote the path out from under us.
            return None
        user = auth.current_user()
        if user is None:
            return redirect(url_for("login", next=request.full_path))
        # A new account must set its own password before doing anything else.
        if user.get("must_change_password") and endpoint not in (
                "password", "logout"):
            return redirect(url_for("password"))
        return None

    @app.context_processor
    def inject_user():
        return {"user": auth.current_user()}

    def ui_lang() -> str:
        """Interface language: ?ui= wins, then the cookie, then Lithuanian."""
        return norm_lang(request.args.get("ui") or request.cookies.get(UI_COOKIE))

    @app.context_processor
    def inject_ui():
        lang = ui_lang()
        return {
            "ui_lang": lang,
            "other_lang": "en" if lang == "lt" else "lt",
            "ui": lambda key, **kw: ui_string(lang, key, **kw),
            "ftitle": lambda film: film_title(film, lang),
            "fkeywords": lambda film: film.keywords_in(lang),
            "fgenre": lambda film: (film.genre_en or film.genre) if lang == "en"
                                   else film.genre,
        }

    @app.route("/lang/<code>")
    def set_lang(code):
        # Return to the page the switch was clicked on, but never follow a
        # referrer pointing somewhere else - that would be an open redirect.
        target = url_for("index")
        referrer = request.referrer
        if referrer:
            ref = urlparse(referrer)
            if not ref.netloc or ref.netloc == urlparse(request.host_url).netloc:
                target = ref.path + (f"?{ref.query}" if ref.query else "")

        resp = make_response(redirect(target))
        resp.set_cookie(UI_COOKIE, norm_lang(code), max_age=60 * 60 * 24 * 365,
                        samesite="Lax")
        return resp

    def catalog(refresh: bool = False):
        if refresh or app.config["catalog"] is None:
            app.config["catalog"] = load_catalog()
        return app.config["catalog"]

    # ------------------------------------------------------------------ access
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if auth.current_user() is not None:
            return redirect(url_for("index"))

        error = None
        email = ""
        if request.method == "POST":
            email = (request.form.get("email") or "").strip()
            password = request.form.get("password") or ""
            user = store.verify_password(email, password)
            if user is None:
                error = ui_string(ui_lang(), "login_failed")
            else:
                auth.sign_in(user)
                # Only ever redirect inside this site.
                target = request.form.get("next") or url_for("index")
                if urlparse(target).netloc:
                    target = url_for("index")
                return redirect(target)

        return render_template("login.html", error=error, email=email,
                               next=request.args.get("next") or "")

    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        auth.sign_out()
        return redirect(url_for("login"))

    @app.route("/password", methods=["GET", "POST"])
    def password():
        user = auth.current_user()
        error = saved = None
        if request.method == "POST":
            try:
                store.change_password(
                    user["id"],
                    request.form.get("old_password") or "",
                    request.form.get("new_password") or "",
                    request.form.get("new_password_confirm") or "",
                )
                g.pop("user", None)      # must_change_password just cleared
                saved = True
            except Exception as e:      # the RPC raises a bare error code
                error = auth.readable_error(e, ui_lang())
        return render_template("password.html", error=error, saved=saved)

    @app.route("/users", methods=["GET", "POST"])
    @auth.admin_required
    def users():
        me = auth.current_user()
        error = notice = None

        if request.method == "POST":
            action = request.form.get("action")
            target = request.form.get("user_id")
            try:
                if action == "create":
                    store.create_user(
                        me["id"],
                        (request.form.get("email") or "").strip(),
                        request.form.get("password") or "",
                        full_name=(request.form.get("full_name") or "").strip() or None,
                        is_admin=bool(request.form.get("is_admin")),
                    )
                    notice = "created"
                elif action == "set_password":
                    store.admin_set_password(
                        me["id"], target,
                        request.form.get("password") or "",
                        request.form.get("password_confirm") or "")
                    notice = "password_set"
                elif action == "toggle_active":
                    store.set_user_flags(
                        me["id"], target,
                        is_active=request.form.get("value") == "1")
                    notice = "updated"
                elif action == "toggle_admin":
                    store.set_user_flags(
                        me["id"], target,
                        is_admin=request.form.get("value") == "1")
                    notice = "updated"
                elif action == "delete":
                    store.delete_user(me["id"], target)
                    notice = "deleted"
            except Exception as e:
                error = auth.readable_error(e, ui_lang())

        return render_template("users.html", users=store.list_users(),
                               error=error, notice=notice, me=me)

    # ------------------------------------------------------------- programme
    @app.route("/", methods=["GET", "POST"])
    def index():
        cat = catalog()
        ctx = {
            "catalog": cat,
            "keyword_counts": cat.keyword_counts(ui_lang()),
            "genres": cat.genres,
            "genre_map": cat.genre_map(),
            "categories": cat.all_categories,
            "years": cat.years,
            # year inputs are bounded by what the archive actually contains
            "year_min": cat.years[0] if cat.years else None,
            "year_max": cat.years[-1] if cat.years else None,
            "max_proposals": MAX_PROPOSALS,
            "form": request.form if request.method == "POST" else MultiDict(),
        }

        if request.method != "POST":
            return render_template("index.html", **ctx)

        selected = request.form.getlist("keywords") + _split(
            request.form.get("keywords_extra"))
        req = ProgrammeRequest(
            title=request.form.get("title") or "",
            occasion=request.form.get("occasion") or None,
            intro=request.form.get("intro") or None,
            rating=_rating(request.form),
            keywords=selected,
            query=request.form.get("query") or None,
            genres=request.form.getlist("genres"),
            categories=request.form.getlist("categories"),
            year_from=_int(request.form.get("year_from")),
            year_to=_int(request.form.get("year_to")),
            min_films=_int(request.form.get("min_films"), 5),
            max_films=_int(request.form.get("max_films"), 6),
            max_minutes=_float(request.form.get("max_minutes"), 90.0),
            min_minutes=_float(request.form.get("min_minutes"), 75.0),
            require_any_keyword=bool(request.form.get("strict_keywords")),
            exclude_ids=[int(x) for x in _split(request.form.get("exclude_ids"))
                         if x.isdigit()],
            pin_ids=[int(x) for x in _split(request.form.get("pin_ids"))
                     if x.isdigit()],
            n_proposals=_int(request.form.get("n_proposals"), 2) or 2,
            all_proposals=(request.form.get("n_proposals") == "all"),
            seed=_int(request.form.get("seed")),
            lang=norm_lang(request.form.get("lang") or ui_lang()),
        )

        proposals, alternates, pool = generate(cat, req)
        token = uuid.uuid4().hex[:12]
        # Only the inputs are stored - film ids, scores and the request. The
        # document itself is rebuilt on download, from the same catalogue.
        store.document_put(token, "programme", {
            "request": _request_json(req),
            "proposals": [_programme_json(p) for p in proposals],
            # alternates are individual films, not programmes
            "alternates": [f.id for f in alternates],
        }, actor=auth.current_user()["id"])

        ctx.update({
            "proposals": proposals,
            "alternates": alternates,
            "pool_size": len(pool),
            "found_total": req.found_total,
            "film_index": _film_index(cat, ui_lang()),
            "time_labels": {"hour": t_doc(ui_lang(), "hour"),
                            "minute": t_doc(ui_lang(), "minute")},
            "token": token,
            "req": req,
            "submitted": True,
        })
        return render_template("index.html", **ctx)

    def _stored_programme(token):
        """The films behind a generated proposal, rebuilt from the catalogue."""
        entry = store.document_get(token)
        if not entry or entry["kind"] != "programme":
            abort(404)
        payload = entry["payload"]
        req = _request_from_json(payload["request"])
        cat = catalog()
        proposals = [_programme_from_json(p, cat, req) for p in payload["proposals"]]
        alternates = [f for f in (cat.by_id(i)
                                  for i in payload.get("alternates") or [])
                      if f is not None]
        if not proposals:
            abort(404)
        return req, proposals, alternates

    @app.route("/api/keepalive")
    def keepalive():
        """Touched by a Vercel cron job every day.

        A free Supabase project is paused after a week without "sufficient user
        database activity", which takes the archive offline until someone
        restores it by hand. This ran twice a week and read a single row, and
        that was not enough - the project was paused on 2026-09-21 - so it now
        runs daily and writes as well as reads. Supabase describes the
        threshold as a few requests to the database each day.

        Public on purpose: cron invocations carry no session and do not follow
        redirects, so a login redirect here would silently do nothing.
        """
        secret = os.environ.get("CRON_SECRET")
        expected = f"Bearer {secret}"
        if secret and request.headers.get("Authorization") != expected and (
                request.args.get("key") != secret):
            return jsonify({"error": "unauthorized"}), 401
        answer = {"at": _dt.datetime.utcnow().isoformat(timespec="seconds")}
        try:
            rows = (store.client().table("films").select("id")
                    .limit(1).execute().data)
            answer["films_reachable"] = bool(rows)
        except Exception as e:  # the point is to report it, not to crash
            return jsonify({"ok": False, "error": str(e)[:200]}), 502
        try:
            state = store.keepalive_ping(source=request.args.get("source") or "cron")
            answer["pings"] = state.get("pings")
        except Exception as e:
            # Reaching the database is what matters; the write is how we prove
            # it. A missing table (sql/05_keepalive.sql not run yet) should say
            # so rather than raise a false alarm through the failure alert.
            answer["wrote"] = False
            answer["note"] = str(e)[:200]
        return jsonify(dict(ok=True, **answer))

    @app.route("/api/sync-films", methods=["GET", "POST"])
    def sync_films():
        """Pull films the site has added or changed into the archive.

        Run by a Vercel cron job once a week, so a film published on
        lithuanianshorts.com turns up in the tool by itself. A serverless
        request cannot afford a full 435-film scrape, so this run reuses the
        keyword translations already stored and fetches at most SYNC_MAX_NEW
        film pages; anything left over is picked up by the next run. The same
        work can always be done in one go with `python run.py scrape`.

        Public for the same reason as keepalive - a cron invocation carries no
        session. Protected by CRON_SECRET when that is set, and by ?key= for a
        run started by hand.
        """
        secret = os.environ.get("CRON_SECRET")
        expected = f"Bearer {secret}"
        if secret and request.headers.get("Authorization") != expected and (
                request.args.get("key") != secret):
            return jsonify({"error": "unauthorized"}), 401

        log: list = []
        try:
            films = scraper.scrape(workers=SYNC_WORKERS, progress=log.append,
                                   reuse_translations=True,
                                   max_new=SYNC_MAX_NEW,
                                   deadline_seconds=SYNC_BUDGET_SECONDS)
        except Exception as e:
            try:
                store.record_scrape(0, ok=False, note=str(e)[:400])
            except Exception:
                pass
            return jsonify({"ok": False, "error": str(e)[:300], "log": log}), 502
        catalog(refresh=True)
        return jsonify({"ok": True, "films": len(films), "log": log})

    @app.route("/describe/<token>", methods=["POST"])
    def describe(token):
        """Draft the programme's introductory paragraph. The team edits it."""
        req, proposals, _alternates = _stored_programme(token)
        option = _int(request.form.get("option")) or 1
        if not 1 <= option <= len(proposals):
            abort(404)
        prog = _with_edited_films(proposals[option - 1], request.form, catalog())
        try:
            text = enrich.describe_programme(
                prog.films, req.title or None, req.lang)
        except enrich.EnrichError as e:
            return jsonify({"error": str(e)}), 502
        return jsonify({"text": text})

    @app.route("/download/<token>.<fmt>", methods=["GET", "POST"])
    def download(token, fmt):
        if fmt not in ("docx", "pdf"):
            abort(404)
        req, proposals, alternates = _stored_programme(token)

        # The description can be written, drafted or edited right before the
        # download, so what the form posts wins over what was stored.
        if request.method == "POST" and "intro" in request.form:
            req.intro = (request.form.get("intro") or "").strip() or None

        # The curator picks one option and gets a document containing only that
        # programme - the alternatives are a working aid, not something a venue
        # should ever read.
        option = _int(request.args.get("option"))
        if option is not None:
            if not 1 <= option <= len(proposals):
                abort(404)
            proposals = [_with_edited_films(proposals[option - 1], request.form,
                                            catalog())]

        lang = req.lang
        title = req.title or ""
        name = _download_name(title or "programme", option, fmt, lang)
        path = OUTPUT_DIR / name
        if option is not None:
            alternates = []
        if fmt == "docx":
            path = export_docx.programme_docx(proposals, alternates, path=path,
                                              lang=lang, company=_company())
        else:
            path = export_pdf.programme_pdf(proposals, alternates, path=path,
                                            lang=lang, notes=option is None,
                                            company=_company())
        return send_file(str(path), as_attachment=True, download_name=name)

    # --------------------------------------------------------------- settings
    COMPANY_FIELDS = ("name", "address", "code", "vat", "email", "phone",
                      "website", "iban")

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        saved = notice = error = None
        if request.method == "POST":
            company = {k: (request.form.get(f"co_{k}") or "").strip()
                       for k in COMPANY_FIELDS}
            fees = {}
            for k in scr.DEFAULT_FEES:
                v = _float(request.form.get(f"fee_{k}"))
                if v is None or v < 0:
                    error = ui_string(ui_lang(), "st_err_fee")
                    break
                fees[k] = v
            if error is None:
                try:
                    uid = auth.current_user()["id"]
                    store.settings_put("company", company, actor=uid)
                    store.settings_put("fees", fees, actor=uid)
                    notice = "st_saved"
                except Exception as e:
                    error = str(e)[:300]
        return render_template("settings.html", company=_company(),
                               fees=_fees(), fields=COMPANY_FIELDS,
                               error=error, notice=notice)

    # ------------------------------------------------------ saved programmes
    @app.route("/programmes/save/<token>", methods=["POST"])
    def programme_save(token):
        """Keep a generated option as a favourite programme."""
        req, proposals, _alternates = _stored_programme(token)
        option = _int(request.form.get("option")) or 1
        if not 1 <= option <= len(proposals):
            abort(404)
        prog = _with_edited_films(proposals[option - 1], request.form, catalog())
        title = (request.form.get("title") or req.title or "").strip() or (
            f"{ui_string(req.lang, 'sp_default_name')} {_dt.date.today():%Y-%m-%d}")
        intro = (request.form.get("intro") or "").strip() or req.intro
        saved = store.saved_programme_add(
            title, [f.id for f in prog.films], intro, req.lang,
            actor=auth.current_user()["id"])
        return jsonify({"id": saved["id"], "title": title})

    @app.route("/programmes/saved")
    def saved_programmes():
        cat = catalog()
        items = []
        for row in store.saved_programmes():
            films = [f for f in (cat.by_id(i) for i in row.get("film_ids") or [])
                     if f]
            items.append({"row": row, "films": films})
        return render_template("saved_programmes.html", items=items, catalog=cat)

    @app.route("/programmes/saved/download.<fmt>", methods=["POST"])
    def saved_programmes_download(fmt):
        """The descriptions of the ticked saved programmes, in the same design
        as a generated programme. One file for one programme, a ZIP with one
        file each for several."""
        if fmt not in ("docx", "pdf"):
            abort(404)
        cat = catalog()
        ids = [i for i in (_int(v) for v in request.form.getlist("ids")) if i]
        files = []
        for pid in ids:
            row = store.saved_programme_get(pid)
            if not row:
                continue
            films = [f for f in (cat.by_id(i) for i in row.get("film_ids") or [])
                     if f]
            if not films:
                continue
            lang = norm_lang(row.get("lang") or ui_lang())
            # a saved programme has no search limits: nothing to warn about
            req = ProgrammeRequest(title=row.get("title") or "", intro=row.get("intro"),
                                   lang=lang, min_films=1, max_films=len(films),
                                   min_minutes=0, max_minutes=10 ** 6)
            prog = Programme(films=films, score=0.0, breakdown={}, request=req)
            name = _download_name(req.title or "programme", None, fmt, lang)
            path = OUTPUT_DIR / name
            if fmt == "docx":
                export_docx.programme_docx([prog], path=path, lang=lang,
                                           company=_company())
            else:
                export_pdf.programme_pdf([prog], path=path, lang=lang,
                                         notes=False, company=_company())
            files.append((name, path))
        if not files:
            return redirect(url_for("saved_programmes"))
        if len(files) == 1:
            name, path = files[0]
            return send_file(str(path), as_attachment=True, download_name=name)
        zip_name = f"{_dt.date.today():%Y%m%d}-programmes-{fmt}.zip"
        zip_path = OUTPUT_DIR / zip_name
        seen = set()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, path in files:
                arc, n = name, 2
                while arc in seen:   # two programmes with the same title
                    stem, ext = os.path.splitext(name)
                    arc, n = f"{stem}-{n}{ext}", n + 1
                seen.add(arc)
                zf.write(path, arc)
        return send_file(str(zip_path), as_attachment=True, download_name=zip_name)

    @app.route("/programmes/saved/<int:programme_id>/delete", methods=["POST"])
    def saved_programme_delete(programme_id):
        if not store.saved_programme_delete(programme_id):
            abort(404)
        return redirect(url_for("saved_programmes"))

    # --------------------------------------------------------- screening log
    @app.route("/screenings", methods=["GET", "POST"])
    def screening_log():
        cat = catalog()
        errors, notice = [], request.args.get("msg")
        form = MultiDict()

        if request.method == "POST":
            form = request.form
            lang = ui_lang()
            picked = (form.get("film_id") or "").strip()
            is_programme = picked.startswith("p:")
            saved = (store.saved_programme_get(_int(picked[2:], 0))
                     if is_programme else None)
            films_in = [f for f in (cat.by_id(i)
                                    for i in (saved or {}).get("film_ids") or [])
                        if f]
            film = (cat.by_id(_int(picked))
                    if picked and not is_programme else None)
            title = (form.get("film_title") or "").strip()
            if is_programme:
                if not films_in:
                    errors.append(ui_string(lang, "s_err_film"))
            elif film is None and not title:
                errors.append(ui_string(lang, "s_err_film"))

            count = _int(form.get("screenings"), 1)
            if count is None or count < 1:
                errors.append(ui_string(lang, "s_err_count"))
            fee = _float(form.get("fee_eur"), 0.0)
            if fee is None or fee < 0:
                errors.append(ui_string(lang, "s_err_fee"))
            kind = form.get("kind") if form.get("kind") in (
                "commercial", "non_commercial") else "commercial"
            manual = form.get("fee_mode") == "manual"
            film_revenues = []
            if is_programme and films_in and not errors:
                # Fees typed here are per screening; the repeat-screening
                # discount is applied once, here, and the result is stored
                # as revenue_eur so it is never discounted again.
                if manual:
                    for f in films_in:
                        part = _float(form.get(f"film_rev_{f.id}"), 0.0)
                        if part is None or part < 0:
                            errors.append(ui_string(lang, "s_err_fee"))
                            break
                        film_revenues.append(scr.discounted_revenue(part, count))
                    if not errors and not fee:
                        fee = round(sum(_float(form.get(f"film_rev_{f.id}"), 0.0)
                                        for f in films_in), 2)
                else:
                    agency = _fees().get(kind, 0.0)
                    total = scr.discounted_revenue(fee, count)
                    if total < agency:
                        errors.append(ui_string(lang, "s_err_below_agency",
                                                fee=f"{agency:.2f}"))
                    else:
                        film_revenues = scr.split_programme_revenue(
                            total, agency, len(films_in))
            raw_date = (form.get("date") or "").strip()
            date = _date(raw_date) if raw_date else None
            if raw_date and date is None:
                errors.append(ui_string(lang, "s_err_date"))

            if not errors:
                common = {
                    "event": (form.get("event") or "").strip(),
                    "venue": (form.get("venue") or "").strip(),
                    "city": (form.get("city") or "").strip(),
                    "country": (form.get("country") or "").strip(),
                    "date": date or "",
                    "screenings": count,
                    "notes": (form.get("notes") or "").strip(),
                }
                programme = (form.get("programme") or "").strip()
                actor = auth.current_user()["id"]
                if is_programme:
                    # One row per film, so the per-film and per-director
                    # reports stay right. fee_eur holds the programme fee per
                    # screening and revenue_eur what the film earns of the
                    # whole booking, discount and agency fee already applied.
                    for f, part in zip(films_in, film_revenues):
                        scr.append_screening(dict(
                            common, film_id=f.id, film_title=f.title,
                            fee_eur=fee, revenue_eur=part, kind=kind,
                            programme=programme or saved["title"]), actor=actor)
                else:
                    scr.append_screening(dict(
                        common,
                        film_id=film.id if film else "",
                        # the plain title is stored too, so a row stays readable
                        # on its own; the film_id is what the report matches on
                        film_title=film.title if film else title,
                        fee_eur=fee, programme=programme), actor=actor)
                return redirect(url_for("screening_log", msg="added"))

        try:
            rows = scr.load_screenings()
            error = None
        except ValueError as e:
            rows, error = [], str(e)

        # newest first: the row just added is the one the user wants to see
        entries = []
        for row in sorted(rows, key=lambda r: (r.date or _dt.date.min, r.row or 0),
                          reverse=True):
            film = cat.by_id(row.film_id) if row.film_id else None
            entries.append({"row": row, "film": film})

        # One line per date; its screenings fold open underneath.
        days = []
        for entry in entries:
            if not days or days[-1]["date"] != entry["row"].date:
                days.append({"date": entry["row"].date, "entries": []})
            days[-1]["entries"].append(entry)
        for day in days:
            rows_ = [e["row"] for e in day["entries"]]
            day["screenings"] = sum(int(r.screenings or 1) for r in rows_)
            day["revenue"] = round(sum(r.revenue for r in rows_), 2)
            day["events"] = list(dict.fromkeys(r.event for r in rows_ if r.event))

        return render_template(
            "screenings.html", catalog=cat,
            films=sorted(cat.films, key=lambda f: (f.title or "").lower()),
            saved_programmes=_saved_programmes_or_empty(),
            prog_json=_programmes_json(cat),
            fees=_fees(),
            film_rev=({k[9:]: v for k, v in form.items()
                       if k.startswith("film_rev_")}),
            entries=entries, days=days, error=error, errors=errors, form=form,
            notice={"added": "s_added", "deleted": "s_deleted"}.get(notice),
            totals={"n": len(rows),
                    "s": sum(int(r.screenings or 1) for r in rows),
                    "v": round(sum(r.revenue for r in rows), 2)},
        )

    @app.route("/screenings/<int:screening_id>/delete", methods=["POST"])
    def screening_delete(screening_id):
        if not scr.delete_screening(screening_id):
            abort(404)
        return redirect(url_for("screening_log", msg="deleted"))

    @app.route("/screenings/delete-day", methods=["POST"])
    def screening_day_delete():
        """Delete every screening of one date line at once."""
        ids = [int(x) for x in _split(request.form.get("ids")) if x.isdigit()]
        if not ids or not scr.delete_many(ids):
            abort(404)
        return redirect(url_for("screening_log", msg="deleted"))

    # --------------------------------------------------------------- reports
    @app.route("/reports", methods=["GET", "POST"])
    def reports():
        cat = catalog()
        try:
            rows = scr.load_screenings()
            error = None
        except ValueError as e:
            rows, error = [], str(e)

        sheet_films = scr.films_in_sheet(rows, cat)
        ctx = {
            "catalog": cat,
            "has_rows": bool(rows),
            "error": error,
            "form": request.form if request.method == "POST" else MultiDict(),
            # Only films that actually appear in the sheet can be reported on.
            "sheet_films": sheet_films,
            "directors": scr.director_options(sheet_films),
        }

        if request.method != "POST" or not rows:
            return render_template("reports.html", **ctx)

        film_ids = [int(x) for x in request.form.getlist("film_ids") if str(x).isdigit()]
        built = scr.build_reports(
            rows, cat,
            film_ids=film_ids,
            director=request.form.get("director") or None,
            date_from=_date(request.form.get("date_from")),
            date_to=_date(request.form.get("date_to")),
        )
        token = uuid.uuid4().hex[:12]
        period = None
        if request.form.get("date_from") or request.form.get("date_to"):
            period = (f"{request.form.get('date_from') or '...'} - "
                      f"{request.form.get('date_to') or '...'}")
        # As with programmes, only the filters are stored; the report is
        # rebuilt from the screening log when the document is downloaded.
        store.document_put(token, "report", {
            "film_ids": film_ids,
            "director": request.form.get("director") or None,
            "date_from": request.form.get("date_from") or None,
            "date_to": request.form.get("date_to") or None,
            "title": request.form.get("title") or None,
            "recipient": request.form.get("recipient") or None,
            "period": period,
            "lang": norm_lang(request.form.get("lang") or ui_lang()),
        }, actor=auth.current_user()["id"])

        ctx.update({
            "reports": built,
            "totals": scr.totals(built),
            "token": token,
            "submitted": True,
        })
        return render_template("reports.html", **ctx)

    @app.route("/reports/download/<token>.<fmt>")
    def download_report(token, fmt):
        entry = store.document_get(token)
        if not entry or entry["kind"] != "report" or fmt not in ("docx", "pdf"):
            abort(404)
        payload = entry["payload"]
        built = scr.build_reports(
            scr.load_screenings(), catalog(),
            film_ids=payload.get("film_ids") or (),
            director=payload.get("director"),
            date_from=_date(payload.get("date_from")),
            date_to=_date(payload.get("date_to")),
        )
        kwargs = dict(title=payload.get("title"), period=payload.get("period"),
                      recipient=payload.get("recipient"), lang=payload.get("lang"))
        if fmt == "docx":
            path = export_docx.report_docx(built, company=_company(), **kwargs)
        else:
            path = export_pdf.report_pdf(built, company=_company(), **kwargs)
        return send_file(str(path), as_attachment=True, download_name=path.name)

    @app.route("/reports/sample.<fmt>")
    def sample_report(fmt):
        """A worked example of the report, built from invented screenings.

        The team is asked for a specimen before the real log has anything
        worth sending; this produces one from real archive films and made-up
        festivals, clearly marked as such on the document itself.
        """
        if fmt not in ("docx", "pdf"):
            abort(404)
        lang = norm_lang(request.args.get("lang") or ui_lang())
        built = scr.build_reports(scr.sample_screenings(catalog()), catalog())
        kwargs = dict(title=ui_string(lang, "r_sample_title"),
                      recipient=ui_string(lang, "r_sample_note"),
                      period=None, lang=lang)
        if fmt == "docx":
            path = export_docx.report_docx(built, company=_company(), **kwargs)
        else:
            path = export_pdf.report_pdf(built, company=_company(), **kwargs)
        return send_file(str(path), as_attachment=True, download_name=path.name)

    # --------------------------------------------------------------- archive
    @app.route("/films")
    def films():
        cat = catalog()
        q = request.args.get("q") or None
        results = cat.filter(query=q) if q else cat.films
        # Hand-added films first: they are the ones the team manages here, and
        # the listing is capped, so a new entry must never be pushed off the page.
        results = sorted(results, key=lambda f: (f.source != "manual",
                                                 -(f.year or 0), f.title or ""))
        msg = request.args.get("msg")
        notice = {"added": "nf_added", "updated": "nf_updated",
                  "deleted": "nf_deleted"}.get(msg)
        sync = None
        if msg == "synced":
            sync = {"ok": True,
                    "fetched": _int(request.args.get("fetched"), 0),
                    "total": _int(request.args.get("total"), 0),
                    "remaining": _int(request.args.get("remaining"), 0)}
        elif msg == "sync_failed":
            sync = {"ok": False, "detail": request.args.get("detail") or ""}
        return render_template("films.html", catalog=cat, films=results[:300],
                               q=q or "", total=len(results),
                               shown=min(300, len(results)), notice=notice,
                               sync=sync)

    # ------------------------------------------- AI keyword review
    PER_PAGE = 20
    PAGE_SIZES = (20, 50, 100)

    @app.route("/keywords", methods=["GET", "POST"])
    def keywords():
        from . import enrich

        cat = catalog()
        vocabulary = cat.all_keywords
        canonical = {fold(k): k for k in vocabulary}

        saved = 0
        if request.method == "POST":
            # Only films rendered on this page are touched, so paging through
            # the list never clears approvals made on another page.
            for raw_id in request.form.getlist("film_ids"):
                if not raw_id.isdigit():
                    continue
                picked = request.form.getlist(f"kw_{raw_id}")
                picked += _split(request.form.get(f"extra_{raw_id}"))
                # keep only real vocabulary terms, in canonical spelling
                clean, seen = [], set()
                for term in picked:
                    match = canonical.get(fold(term))
                    if match and match not in seen:
                        seen.add(match)
                        clean.append(match)
                enrich.approve(int(raw_id), clean, cat.keyword_map,
                               actor=auth.current_user()["id"])
                saved += 1
            catalog(refresh=True)
            cat = catalog()

        suggestions = enrich.load_suggestions()
        approved = enrich.load_approved()

        # A film needs review while the site has not tagged it itself.
        site_untagged = [f for f in cat.films
                         if f.keywords_source != "site" or not f.keywords]

        which = request.args.get("filter", "pending")
        if which == "pending":      # suggested, not yet approved
            rows = [f for f in site_untagged
                    if str(f.id) in suggestions and str(f.id) not in approved]
        elif which == "approved":
            rows = [f for f in site_untagged if str(f.id) in approved]
        elif which == "missing":    # no suggestions generated yet
            rows = [f for f in site_untagged if str(f.id) not in suggestions]
        else:                       # all films still lacking site keywords
            rows = list(site_untagged)

        query = (request.args.get("q") or "").strip()
        if query:
            needle = fold(query)
            rows = [f for f in rows if needle in f.haystack()]

        # NB: named page_num, not page - templates already use `page` for the
        # active nav item, and the two silently collide in Jinja.
        page_num = max(_int(request.args.get("page"), 1) or 1, 1)
        per_page = _int(request.args.get("per_page"), PER_PAGE)
        if per_page not in PAGE_SIZES:
            per_page = PER_PAGE
        pages = max((len(rows) + per_page - 1) // per_page, 1)
        page_num = min(page_num, pages)
        visible = rows[(page_num - 1) * per_page: page_num * per_page]

        entries = []
        for film in visible:
            record = suggestions.get(str(film.id), {})
            done = approved.get(str(film.id))
            entries.append({
                "film": film,
                "suggested": record.get("keywords") or [],
                "error": record.get("error"),
                "chosen": (done or {}).get("keywords") or record.get("keywords") or [],
                "approved": bool(done),
            })

        return render_template(
            "keywords.html", catalog=cat, entries=entries,
            vocabulary=vocabulary, filter=which, page_num=page_num, pages=pages,
            per_page=per_page, page_sizes=PAGE_SIZES,
            # every film still waiting for a suggestion, not just this page
            missing_ids=[f.id for f in site_untagged if str(f.id) not in suggestions],
            query=query, n_missing=len([f for f in site_untagged
                                        if str(f.id) not in suggestions]),
            matched=len(rows),
            saved=saved,
            n_untagged=len([f for f in cat.films if not f.keywords]),
            n_suggested=len(suggestions), n_approved=len(approved),
        )

    @app.route("/keywords/suggest", methods=["POST"])
    def keywords_suggest():
        """Generate suggestions on demand for the films named in the form."""
        from . import enrich

        cat = catalog()
        ids = [int(x) for x in request.form.getlist("film_ids") if x.isdigit()]
        films = [f for f in (cat.by_id(i) for i in ids) if f is not None]

        back = url_for("keywords", filter=request.form.get("filter") or "missing",
                       q=request.form.get("q") or None,
                       per_page=_int(request.form.get("per_page")) or None,
                       page=_int(request.form.get("page")) or None)
        if not films:
            return redirect(back)

        try:
            enrich.suggest_all(cat, films=films, progress=lambda *_a, **_k: None)
        except enrich.EnrichError as e:
            return redirect(url_for("keywords", filter="missing", error=str(e)))
        return redirect(back)

    # ------------------------------------------------- hand-entered films
    TEXT_FIELDS = ["title", "title_en", "genre", "genre_en", "country",
                   "country_en", "language", "language_en", "director",
                   "producer", "production_company", "distributor",
                   "synopsis", "synopsis_en", "url", "url_en"]

    def _film_form_ctx(form, editing=False, errors=(), film_id=None):
        cat = catalog()
        return {"catalog": cat, "form": form, "editing": editing,
                "errors": errors, "film_id": film_id,
                "genres": cat.genres, "all_keywords": cat.all_keywords}

    def _parse_film_form():
        """Turn the posted form into a manual-film dict plus any errors."""
        lang = ui_lang()
        form, errors = request.form, []

        data = {k: (form.get(k) or "").strip() or None for k in TEXT_FIELDS}
        data["year"] = _int(form.get("year"))
        data["keywords"] = _split(form.get("keywords"))
        data["keywords_en"] = _split(form.get("keywords_en"))

        if not data["title"]:
            errors.append(ui_string(lang, "nf_err_title"))

        raw_duration = (form.get("duration_min") or "").strip()
        duration = _float(raw_duration) if raw_duration else None
        if raw_duration and (duration is None or duration <= 0):
            errors.append(ui_string(lang, "nf_err_duration"))
        data["duration_min"] = duration
        return data, errors

    @app.route("/films/new", methods=["GET", "POST"])
    def film_new():
        if request.method == "POST":
            data, errors = _parse_film_form()
            if errors:
                return render_template("film_form.html",
                                       **_film_form_ctx(request.form, False, errors))
            manual_films.add(data)
            catalog(refresh=True)
            return redirect(url_for("films", msg="added"))
        return render_template("film_form.html", **_film_form_ctx(MultiDict()))

    @app.route("/films/<int:film_id>/edit", methods=["GET", "POST"])
    def film_edit(film_id):
        film = manual_films.get(film_id)
        if film is None:
            abort(404)  # scraped films are owned by the website, not editable here

        if request.method == "POST":
            data, errors = _parse_film_form()
            if errors:
                return render_template(
                    "film_form.html",
                    **_film_form_ctx(request.form, True, errors, film_id))
            manual_films.update(film_id, data)
            catalog(refresh=True)
            return redirect(url_for("films", msg="updated"))

        prefill = MultiDict({k: ("" if v is None else v)
                             for k, v in film.items()
                             if k not in ("keywords", "keywords_en")})
        prefill["keywords"] = ", ".join(film.get("keywords") or [])
        prefill["keywords_en"] = ", ".join(film.get("keywords_en") or [])
        return render_template("film_form.html",
                               **_film_form_ctx(prefill, True, (), film_id))

    @app.route("/films/<int:film_id>/delete", methods=["POST"])
    def film_delete(film_id):
        if not manual_films.delete(film_id):
            abort(404)
        catalog(refresh=True)
        return redirect(url_for("films", msg="deleted"))

    @app.route("/films/sync", methods=["POST"])
    def sync_now():
        """Pull new and changed films from the site, on request.

        The same job the weekly cron runs, but started from the archive page
        when the team does not want to wait for Monday. Films are upserted, so
        pressing it twice changes nothing; if more films changed than one run
        can fetch, the page says how many are left and the button picks them up.
        """
        stats: Dict = {}
        try:
            scraper.scrape(workers=SYNC_WORKERS, progress=lambda _m: None,
                           reuse_translations=True, max_new=MANUAL_MAX_NEW,
                           deadline_seconds=MANUAL_BUDGET_SECONDS, stats=stats)
        except Exception as e:
            try:
                store.record_scrape(0, ok=False, note=str(e)[:400])
            except Exception:
                pass
            return redirect(url_for("films", msg="sync_failed",
                                    detail=str(e)[:600]))
        catalog(refresh=True)
        return redirect(url_for("films", msg="synced",
                                fetched=stats.get("fetched", 0),
                                total=stats.get("total", 0),
                                remaining=stats.get("remaining", 0)))

    @app.route("/refresh", methods=["POST"])
    def refresh():
        """Re-read the archive from the database.

        The scrape itself is not run here on purpose: pulling 435 films takes
        minutes and a serverless request is killed long before that. New and
        changed films arrive through the weekly /api/sync-films cron, or from
        `python run.py scrape` on a machine; both write to the same database,
        and this button picks the result up.
        """
        catalog(refresh=True)
        return redirect(url_for("index"))

    @app.template_filter("minutes")
    def _minutes(value):
        return minutes_label(value, ui_lang())

    @app.template_filter("eur")
    def _eur(value):
        return f"{float(value or 0):,.2f} EUR".replace(",", " ")

    return app


app = create_app() if __name__ != "__main__" else None
