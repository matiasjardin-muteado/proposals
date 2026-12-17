"""Recipient-scoped sharing and reading activity for CARTAGO survey reports."""

import csv
import hashlib
import hmac
import ipaddress
import re
import secrets
from datetime import datetime, timedelta, timezone
from io import StringIO
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import (
    Blueprint, Response, abort, current_app, jsonify, redirect, render_template,
    request, session, url_for,
)
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from werkzeug.security import check_password_hash, generate_password_hash

from database import db
from report_geo import approximate_location


reports = Blueprint("reports", __name__)
PUBLIC_ORIGIN = "https://documentos.grupocartago.com"
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
CHANNELS = ("WhatsApp", "Correo", "Otro")
EVENTS = {"start", "chapter", "click", "details", "filter", "scroll", "heartbeat", "hidden", "visible", "exit",
          "print_open", "print_close", "copy_selection", "device_info"}
ACTIVITY_LABELS = {
    "start": "Abrió", "chapter": "Cambió de capítulo", "click": "Seleccionó", "details": "Cambió el detalle",
    "filter": "Cambió un filtro", "scroll": "Avanzó en la página", "hidden": "Pasó a segundo plano",
    "visible": "Volvió al informe", "exit": "Salió", "print_open": "Abrió la vista de impresión",
    "print_close": "Cerró la vista de impresión", "copy_selection": "Copió una selección",
}
PRINT_POLICY = """<style>
#report-print-policy { display: none; }
@media print {
  html body > :not(#report-print-policy) { display: none !important; }
  html body > #report-print-policy { display: block !important; font: 16px/1.5 system-ui, sans-serif; color: #222; }
}
</style><div id="report-print-policy">CARTAGO Encuestas · El informe se consulta desde el enlace protegido.</div>"""
SALTA = ZoneInfo("America/Argentina/Salta")
TRACK_LIMIT = 20000
GUEST_LIFETIME = timedelta(hours=12)


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Report(db.Model):
    __tablename__ = "survey_reports"
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(75), nullable=False, unique=True)
    title = db.Column(db.String(160), nullable=False)
    html = db.Column(db.Text, nullable=False)
    published_at = db.Column(db.DateTime, nullable=False, default=now)
    notify = db.Column(db.Boolean, nullable=False, default=False)


class Invitation(db.Model):
    __tablename__ = "survey_report_invitations"
    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey(Report.id), nullable=False, index=True)
    public_id = db.Column(db.String(36), nullable=False, unique=True)
    name = db.Column(db.String(120), nullable=False)
    channel = db.Column(db.String(25), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    generation = db.Column(db.Integer, nullable=False, default=1)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now)
    first_opened_at = db.Column(db.DateTime)


class Visit(db.Model):
    __tablename__ = "survey_report_visits"
    id = db.Column(db.String(24), primary_key=True)
    invitation_id = db.Column(db.Integer, db.ForeignKey(Invitation.id), nullable=False, index=True)
    generation = db.Column(db.Integer, nullable=False)
    started_at = db.Column(db.DateTime, nullable=False, default=now)
    last_at = db.Column(db.DateTime, nullable=False, default=now)
    last_sequence = db.Column(db.Integer, nullable=False, default=0)
    location = db.Column(db.String(200), nullable=False, default="")
    ip_network = db.Column(db.String(50), nullable=False, default="")
    device = db.Column(db.String(20), nullable=False)
    browser = db.Column(db.String(50), nullable=False)
    screen = db.Column(db.String(20), nullable=False, default="")
    tz = db.Column(db.String(65), nullable=False, default="")
    origin = db.Column(db.String(150), nullable=False, default="")
    summary = db.Column(db.JSON, nullable=False, default=dict)


class Event(db.Model):
    __tablename__ = "survey_report_events"
    visit_id = db.Column(db.String(24), db.ForeignKey(Visit.id), primary_key=True)
    sequence = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(15), nullable=False)
    chapter = db.Column(db.String(100), nullable=False)
    label = db.Column(db.String(160), nullable=False)
    at = db.Column(db.DateTime, nullable=False, default=now)


class Attempt(db.Model):
    __tablename__ = "survey_report_attempts"
    invitation_id = db.Column(db.Integer, db.ForeignKey(Invitation.id), primary_key=True)
    window = db.Column(db.Integer, primary_key=True)
    network_key = db.Column(db.String(64), primary_key=True)
    count = db.Column(db.Integer, nullable=False)


class Delivery(db.Model):
    __tablename__ = "survey_report_deliveries"
    invitation_id = db.Column(db.Integer, db.ForeignKey(Invitation.id), primary_key=True)
    sent_at = db.Column(db.DateTime, nullable=False, default=now)


def insert_for(model):
    return (postgres_insert if db.engine.dialect.name == "postgresql" else sqlite_insert)(model)


def client_ip():
    value = request.headers.get("X-Real-IP") if request.headers.get("X-Railway-Request-Id") else request.remote_addr
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def login_allowed(invitation):
    window = int(now().replace(tzinfo=timezone.utc).timestamp()) // 900
    digest = hmac.new(current_app.secret_key.encode(), str(client_ip()).encode(), hashlib.sha256).hexdigest()
    # Count per connection and across the invitation. Both limits are shared by the workers.
    allowed = True
    for key, limit in ((digest, 12), ("all", 80)):
        stmt = insert_for(Attempt).values(invitation_id=invitation.id, window=window, network_key=key, count=1)
        used = db.session.execute(stmt.on_conflict_do_update(
            index_elements=[Attempt.invitation_id, Attempt.window, Attempt.network_key],
            set_={"count": Attempt.count + 1},
        ).returning(Attempt.count)).scalar_one()
        allowed &= used <= limit
    db.session.query(Attempt).filter(Attempt.window < window - 2).delete()
    db.session.commit()
    return allowed


def report_by_slug(slug):
    return Report.query.filter_by(slug=slug).first_or_404()


def invitation_by_link(slug, public_id):
    report = report_by_slug(slug)
    invitation = Invitation.query.filter_by(report_id=report.id, public_id=public_id).first_or_404()
    return report, invitation


def invite_status(invitation):
    if not invitation.active:
        return "Pausado"
    if invitation.expires_at <= now():
        return "Vencido"
    return "Habilitado"


def authorized(invitation):
    guest = session.get("survey_report_guest", {})
    return (
        invite_status(invitation) == "Habilitado"
        and guest.get("id") == invitation.id
        and guest.get("generation") == invitation.generation
        and guest.get("until", 0) > now().replace(tzinfo=timezone.utc).timestamp()
    )


def protected(response):
    response.headers.update({
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow, noarchive",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
    })
    return response


@reports.after_request
def protect_report_routes(response):
    return protected(response)


@reports.before_request
def report_admin_login():
    if request.endpoint and request.endpoint.startswith("reports.admin_") and not session.get("admin_logged_in"):
        return redirect(url_for("admin_login", next=request.path))


@reports.get("/informes/<slug>/")
def landing(slug):
    return render_template("reports/access.html", report=report_by_slug(slug), invitation=None)


@reports.route("/informes/<slug>/<public_id>", methods=["GET", "POST"])
def read_report(slug, public_id):
    report, invitation = invitation_by_link(slug, public_id)
    state = invite_status(invitation)
    if state != "Habilitado":
        return render_template("reports/access.html", report=report, invitation=invitation, state=state), 410
    if request.method == "POST":
        password = request.form.get("password", "").strip()[:160]
        if not login_allowed(invitation):
            return render_template("reports/access.html", report=report, invitation=invitation,
                                   error="Demasiados intentos. Probá dentro de unos minutos."), 429
        if not check_password_hash(invitation.password_hash, password):
            return render_template("reports/access.html", report=report, invitation=invitation,
                                   error="Revisá la clave y volvé a intentar."), 403
        expiration = min(invitation.expires_at, now() + GUEST_LIFETIME)
        session["survey_report_guest"] = {"id": invitation.id, "generation": invitation.generation,
                                           "until": expiration.replace(tzinfo=timezone.utc).timestamp()}
        return redirect(request.path, code=303)
    if not authorized(invitation):
        return render_template("reports/access.html", report=report, invitation=invitation)
    nonce = secrets.token_urlsafe(18)
    # The approved report is self-contained. Only the report code and the collector run here.
    html = re.sub(r"<script(?=[\s>])", lambda _: f'<script nonce="{nonce}"', report.html, flags=re.I)
    collector = url_for("static", filename="report-reader.js")
    tag = f'<script nonce="{nonce}" src="{collector}" defer></script>'
    if 'id="report-print-policy"' not in html:
        tag = PRINT_POLICY + tag
    html = re.sub(r"</body\s*>", lambda match: tag + match.group(), html, count=1, flags=re.I)
    result = Response(html, mimetype="text/html")
    result.headers["Content-Security-Policy"] = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        "style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    return result


def compact(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def device_and_browser(ua, reported_screen, touch):
    ua = ua.lower()
    shape = re.fullmatch(r"(\d{2,5})[×x](\d{2,5})", reported_screen)
    edge = min(map(int, shape.groups())) if shape else 0
    if "ipad" in ua or "tablet" in ua or ("android" in ua and "mobile" not in ua):
        device = "Tablet"
    elif any(word in ua for word in ("mobile", "iphone", "android")):
        device = "Celular"
    elif touch and 0 < edge < 600:
        device = "Celular"
    elif touch and "macintosh" in ua:
        device = "Tablet"
    else:
        device = "Computadora"
    brands = (("edg", "Edge"), ("fxios", "Firefox"), ("firefox", "Firefox"), ("crios", "Chrome"),
              ("samsungbrowser", "Samsung Internet"), ("chrome", "Chrome"), ("safari", "Safari"))
    return device, next((name for marker, name in brands if marker in ua), "Otro")


def referrer_origin(value):
    try:
        parts = urlsplit(value)
        return parts.hostname[:150] if parts.scheme in {"http", "https"} and parts.hostname else ""
    except ValueError:
        return ""


def value_int(value, limit):
    return min(limit, max(0, value)) if type(value) is int else 0


def clean_times(value):
    if not isinstance(value, dict):
        return {}
    return {compact(name, 120): value_int(seconds, 43200) for name, seconds in list(value.items())[:100] if name.strip()}


def client_details(data, ua):
    hints = data if isinstance(data, dict) else {}
    platform = compact(hints.get("platform"), 40)
    ua = ua.lower()
    if not platform:
        for marker, name in (("iphone", "iOS"), ("ipad", "iPadOS"), ("android", "Android"),
                             ("windows", "Windows"), ("macintosh", "macOS"), ("linux", "Linux")):
            if marker in ua:
                platform = name
                break
    return {
        "platform": platform,
        "model": compact(hints.get("model"), 80),
        "viewport": compact(hints.get("viewport"), 25),
        "orientation": hints.get("orientation") if hints.get("orientation") in ("Vertical", "Horizontal") else "",
    }


@reports.post("/informes/<slug>/<public_id>/actividad")
def activity(slug, public_id):
    report, invitation = invitation_by_link(slug, public_id)
    if not authorized(invitation):
        return jsonify(error="access"), 403
    origin = request.headers.get("Origin")
    if origin and origin != f"{'https' if request.headers.get('X-Forwarded-Proto') == 'https' else request.scheme}://{request.host}":
        return jsonify(error="origin"), 403
    if not request.is_json or not request.content_length or request.content_length > TRACK_LIMIT:
        return jsonify(error="payload"), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="payload"), 400
    visit_id = compact(payload.get("visit"), 24)
    sequence = value_int(payload.get("sequence"), 50000)
    kind = payload.get("kind")
    if not re.fullmatch(r"[a-f0-9]{24}", visit_id) or not sequence or not isinstance(kind, str) or kind not in EVENTS:
        return jsonify(error="event"), 400
    timestamp = now()
    first_open = False
    if kind == "start" and sequence == 1:
        ip = client_ip()
        network = str(ipaddress.ip_network((ip, 24 if ip.version == 4 else 48), strict=False)) if ip and ip.is_global else ""
        screen = compact(payload.get("screen"), 20)
        device, browser = device_and_browser(request.headers.get("User-Agent", ""), screen, payload.get("touch") is True)
        stmt = insert_for(Visit).values(
            id=visit_id, invitation_id=invitation.id, generation=invitation.generation,
            started_at=timestamp, last_at=timestamp, location=approximate_location(ip),
            ip_network=network, device=device, browser=browser,
            screen=screen, tz=compact(payload.get("tz"), 65),
            origin=referrer_origin(compact(payload.get("referrer"), 500)),
        )
        db.session.execute(stmt.on_conflict_do_nothing(index_elements=[Visit.id]))
        first_open = bool(db.session.execute(update(Invitation).where(
            Invitation.id == invitation.id, Invitation.first_opened_at.is_(None),
        ).values(first_opened_at=timestamp)).rowcount)
    visit = db.session.get(Visit, visit_id)
    if not visit or visit.invitation_id != invitation.id or visit.generation != invitation.generation:
        return jsonify(error="visit"), 409
    chapter = compact(payload.get("chapter"), 100)
    label = "" if kind in {"print_open", "print_close", "copy_selection", "device_info"} else compact(payload.get("label"), 160)
    event = insert_for(Event).values(visit_id=visit_id, sequence=sequence, kind=kind, chapter=chapter, label=label, at=timestamp)
    db.session.execute(event.on_conflict_do_nothing(index_elements=[Event.visit_id, Event.sequence]))
    summary = {
        "active": value_int(payload.get("active"), 43200),
        "chapters": clean_times(payload.get("chapters")),
        "places": clean_times(payload.get("places")),
        "scrolls": {key: min(100, number) for key, number in clean_times(payload.get("scrolls")).items()},
        "current": chapter,
        "client": client_details(payload.get("client"), request.headers.get("User-Agent", "")),
    }
    db.session.execute(update(Visit).where(Visit.id == visit_id, Visit.last_sequence < sequence).values(
        last_at=timestamp, last_sequence=sequence, summary=summary,
    ))
    db.session.commit()
    if first_open and report.notify:
        notify = current_app.extensions["survey_report_notify"]
        try:
            notify(f"Primera apertura de {report.title}",
                   f"Acceso asignado a {invitation.name}.\n{PUBLIC_ORIGIN}{url_for('reports.admin_panel', slug=slug)}")
        except Exception:
            current_app.logger.warning("No se pudo enviar la notificación del informe")
    return "", 204


def create_password():
    return "-".join(secrets.token_hex(3).upper() for _ in range(2))


def public_link(report, invitation):
    return PUBLIC_ORIGIN + url_for("reports.read_report", slug=report.slug, public_id=invitation.public_id)


def local_time(value):
    return value.replace(tzinfo=timezone.utc).astimezone(SALTA).strftime("%d/%m/%Y %H:%M:%S") if value else "—"


def duration(seconds):
    minutes, seconds = divmod(seconds or 0, 60)
    return f"{minutes} min {seconds:02} s" if minutes else f"{seconds} s"


def opening_delay(invitation, delivery):
    if not delivery or not invitation.first_opened_at or invitation.first_opened_at < delivery.sent_at:
        return ""
    return duration(int((invitation.first_opened_at - delivery.sent_at).total_seconds()))


def reading_label(visits):
    if not visits:
        return "Sin apertura"
    if len(visits) > 1:
        return "Volvió a abrir"
    first = visits[0].summary
    if first.get("active", 0) < 30 and len(first.get("chapters", {})) <= 1:
        return "Vistazo inicial"
    if len(first.get("chapters", {})) >= 3:
        return "Recorrió varios capítulos"
    return "Exploró el informe"


def event_totals(visit_ids):
    if not visit_ids:
        return {}
    rows = db.session.execute(select(Event.visit_id, Event.kind, db.func.count()).where(
        Event.visit_id.in_(visit_ids), Event.kind.in_(("copy_selection", "print_open")),
    ).group_by(Event.visit_id, Event.kind))
    counts = {}
    for visit_id, kind, count in rows:
        counts.setdefault(visit_id, {})[kind] = count
    return counts


def visit_location(visit):
    if visit.location or not visit.ip_network:
        return visit.location
    try:
        return approximate_location(ipaddress.ip_network(visit.ip_network).network_address)
    except ValueError:
        return ""


@reports.route("/admin/informes", methods=["GET", "POST"])
def admin_reports():
    if request.method == "POST":
        title = compact(request.form.get("title"), 160)
        slug = compact(request.form.get("slug"), 75).lower()
        upload = request.files.get("html")
        if not title or not SLUG.fullmatch(slug) or not upload:
            abort(400, "Completá el título, la dirección corta y el archivo HTML.")
        try:
            html = upload.stream.read(4_000_001).decode("utf-8")
        except UnicodeDecodeError:
            abort(400, "El HTML debe estar en UTF-8.")
        if len(html.encode("utf-8")) > 4_000_000 or not re.search(r"</body\s*>", html, re.I):
            abort(400, "Subí el HTML completo del informe, de hasta 4 MB.")
        report = Report.query.filter_by(slug=slug).first()
        if report and request.form.get("replace") != "yes":
            abort(409, "Ya hay un informe en esa dirección.")
        if not report:
            report = Report(slug=slug)
            db.session.add(report)
        report.title = title
        report.html = html
        report.published_at = now()
        db.session.commit()
        return redirect(url_for("reports.admin_panel", slug=slug), code=303)
    items = db.session.execute(select(Report.slug, Report.title, Report.published_at).order_by(Report.published_at.desc())).all()
    return render_template("reports/index.html", items=items, local_time=local_time)


@reports.route("/admin/informes/<slug>", methods=["GET", "POST"])
def admin_panel(slug):
    report = report_by_slug(slug)
    created = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "notify":
            report.notify = request.form.get("notify") == "yes"
        elif action == "create":
            name = compact(request.form.get("name"), 120)
            channel = request.form.get("channel")
            try:
                days = int(request.form.get("days", "30"))
            except ValueError:
                days = 0
            if not name or channel not in CHANNELS or not 1 <= days <= 365:
                abort(400, "Ingresá un destinatario, un canal y una vigencia de 1 a 365 días.")
            password = create_password()
            created = Invitation(report_id=report.id, public_id=secrets.token_urlsafe(18), name=name,
                                 channel=channel, password_hash=generate_password_hash(password),
                                 expires_at=now() + timedelta(days=days))
            db.session.add(created)
        else:
            invitation = Invitation.query.filter_by(report_id=report.id, public_id=request.form.get("invite")).first_or_404()
            if action == "pause":
                invitation.active = False
                invitation.generation += 1
            elif action == "resume" and invitation.expires_at > now():
                invitation.active = True
            elif action == "rotate":
                password = create_password()
                invitation.password_hash = generate_password_hash(password)
                invitation.generation += 1
                created = invitation
            elif action == "rename":
                name = compact(request.form.get("name"), 120)
                if not name:
                    abort(400, "Ingresá el nombre del destinatario.")
                invitation.name = name
            elif action == "mark_sent":
                stmt = insert_for(Delivery).values(invitation_id=invitation.id, sent_at=now())
                db.session.execute(stmt.on_conflict_do_nothing(index_elements=[Delivery.invitation_id]))
            else:
                abort(400)
        db.session.commit()
        if not created:
            return redirect(request.path, code=303)
    invites = Invitation.query.filter_by(report_id=report.id).order_by(Invitation.created_at.desc()).all()
    visits = (Visit.query.join(Invitation, Invitation.id == Visit.invitation_id)
              .filter(Invitation.report_id == report.id).order_by(Visit.started_at.desc()).all())
    grouped = {inv.id: [] for inv in invites}
    for visit in visits:
        grouped[visit.invitation_id].append(visit)
    deliveries = {item.invitation_id: item for item in Delivery.query.join(
        Invitation, Invitation.id == Delivery.invitation_id).filter(Invitation.report_id == report.id)}
    counts = event_totals([visit.id for visit in visits])
    query = compact(request.args.get("q"), 120)
    opened = request.args.get("opened", "")
    shown = [inv for inv in invites if query.casefold() in inv.name.casefold() and
             (opened not in {"yes", "no"} or bool(grouped[inv.id]) == (opened == "yes"))]
    return render_template("reports/panel.html", report=report, invites=shown, grouped=grouped, created=created,
                           query=query, opened=opened,
                           password=password if created else None, channels=CHANNELS, local_time=local_time,
                           duration=duration, state=invite_status, link=public_link, location_for=visit_location,
                           deliveries=deliveries, delay=opening_delay, reading_label=reading_label, activity_counts=counts)


@reports.get("/admin/informes/<slug>/sesiones/<visit_id>")
def admin_visit(slug, visit_id):
    report = report_by_slug(slug)
    visit = Visit.query.join(Invitation, Invitation.id == Visit.invitation_id).filter(
        Invitation.report_id == report.id, Visit.id == visit_id).first_or_404()
    invite = db.session.get(Invitation, visit.invitation_id)
    events = Event.query.filter_by(visit_id=visit_id).order_by(Event.sequence).all()
    return render_template("reports/visit.html", report=report, visit=visit, invite=invite, events=events,
                           local_time=local_time, duration=duration, location_for=visit_location,
                           activity_labels=ACTIVITY_LABELS)


def spreadsheet_safe(value):
    return "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value


@reports.get("/admin/informes/<slug>/lecturas.csv")
def admin_csv(slug):
    report = report_by_slug(slug)
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["Destinatario", "Canal del enlace", "Inicio (Salta)", "Último registro (Salta)", "Dispositivo",
                     "Navegador", "Pantalla", "Zona horaria", "Ubicación aproximada", "Red IP", "Origen",
                     "Tiempo visible (s)", "Segundos por capítulo", "Segundos por bloque", "Avance por capítulo",
                     "Sistema operativo", "Modelo informado", "Ventana visible", "Orientación", "Último capítulo",
                     "Copias de selección", "Vistas de impresión", "Envío marcado (Salta)", "Demora hasta primera apertura"])
    visits = db.session.execute(select(Visit, Invitation, Delivery)
                                .join(Invitation, Invitation.id == Visit.invitation_id)
                                .outerjoin(Delivery, Delivery.invitation_id == Invitation.id)
                                .where(Invitation.report_id == report.id).order_by(Visit.started_at.desc())).all()
    counts = event_totals([visit.id for visit, _, _ in visits])
    def format_items(items):
        return " | ".join(f"{name}: {value}" for name, value in items.items())
    for visit, invitation, delivery in visits:
        s = visit.summary
        client = s.get("client", {})
        events = counts.get(visit.id, {})
        writer.writerow(map(spreadsheet_safe, [
            invitation.name, invitation.channel, local_time(visit.started_at), local_time(visit.last_at), visit.device,
            visit.browser, visit.screen, visit.tz, visit_location(visit), visit.ip_network, visit.origin, s.get("active", 0),
            format_items(s.get("chapters", {})), format_items(s.get("places", {})), format_items(s.get("scrolls", {})),
            client.get("platform", ""), client.get("model", ""), client.get("viewport", ""), client.get("orientation", ""),
            s.get("current", ""), events.get("copy_selection", 0), events.get("print_open", 0),
            local_time(delivery.sent_at) if delivery else "", opening_delay(invitation, delivery),
        ]))
    return Response("\ufeff" + output.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{slug}-lecturas.csv"'})
