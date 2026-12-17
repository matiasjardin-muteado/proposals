import os
import re
import tempfile
import unittest
from datetime import timedelta
from io import BytesIO

TEST_DB = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.name}/test.sqlite"
os.environ.pop("RAILWAY_ENVIRONMENT_ID", None)

from app import app  # noqa: E402
from database import db  # noqa: E402
from survey_reports import Event, Invitation, Report, Visit, now  # noqa: E402


def csrf(response):
    return re.search(rb'name="_csrf_token" value="([^"]+)"', response.data)[1].decode()


class ReportTrackingTest(unittest.TestCase):
    def test_authorization_tracking_expiry_and_revoke(self):
        admin = app.test_client()
        guest = app.test_client()
        login = "/admin/login?next=/admin/informes"
        from app import ADMIN_PASSWORD
        signed_in = admin.post(login, data={"_csrf_token": csrf(admin.get(login)), "password": ADMIN_PASSWORD})
        self.assertTrue(signed_in.headers["Location"].endswith("/admin/informes"))
        title = "Informe de prueba"
        data = {
            "_csrf_token": csrf(admin.get("/admin/informes")), "title": title, "slug": "prueba",
            "html": (BytesIO(b"<html><body><p>Contenido reservado</p><script>let x=1;</script></body></html>"), "report.html"),
        }
        self.assertEqual(admin.post("/admin/informes", data=data).status_code, 303)
        panel = "/admin/informes/prueba"
        self.assertEqual(guest.get(panel).status_code, 302)
        response = admin.post(panel, data={
            "_csrf_token": csrf(admin.get(panel)), "action": "create", "name": "Acceso de prueba",
            "channel": "WhatsApp", "days": "30",
        })
        self.assertEqual(response.status_code, 200)
        password = re.search(rb"Clave ([A-F0-9-]{13})", response.data)[1].decode()
        with app.app_context():
            invitation = Invitation.query.one()
            invite_id = invitation.public_id
            self.assertNotEqual(invitation.password_hash, password)
        sent = admin.post(panel, data={"_csrf_token": csrf(admin.get(panel)), "action": "mark_sent", "invite": invite_id})
        self.assertEqual(sent.status_code, 303)
        url = f"/informes/prueba/{invite_id}"
        start = guest.get(url)
        self.assertNotIn(b"Contenido reservado", start.data)
        payload = {"visit": "ab" * 12, "sequence": 1, "kind": "start", "chapter": "Panorama", "screen": "393×852", "touch": True}
        self.assertEqual(guest.post(url + "/actividad", json=payload).status_code, 403)
        self.assertEqual(guest.post(url, data={"_csrf_token": csrf(start), "password": "incorrecto"}).status_code, 403)
        self.assertEqual(guest.post(url, data={"_csrf_token": csrf(start), "password": password}).status_code, 303)
        report = guest.get(url)
        self.assertIn(b"Contenido reservado", report.data)
        self.assertIn(b"report-reader.js", report.data)
        self.assertIn(b'id="report-print-policy"', report.data)
        self.assertNotIn(b"Descargar", report.data)
        self.assertIn("no-store", report.headers["Cache-Control"])
        self.assertEqual(guest.post(url + "/actividad", json=payload, headers={"Origin":"https://elsewhere.example"}).status_code, 403)
        for _ in range(2):
            self.assertEqual(guest.post(url + "/actividad", json=payload).status_code, 204)
        snapshot = {**payload, "sequence": 3, "kind": "heartbeat", "active": 8,
                    "chapters": {"Panorama": 4, "Cruces": 4}, "places": {"Cruces · Edad": 4},
                    "scrolls": {"Cruces": 95}}
        self.assertEqual(guest.post(url + "/actividad", json=snapshot).status_code, 204)
        self.assertEqual(guest.post(url + "/actividad", json={**snapshot, "sequence": 2, "active": 2}).status_code, 204)
        expanded = {**snapshot, "sequence": 4, "kind": "copy_selection", "label": "Texto que no se debe registrar",
                    "client": {"platform": "Android", "model": "Pixel 9", "viewport": "393×852", "orientation": "Vertical"}}
        self.assertEqual(guest.post(url + "/actividad", json=expanded).status_code, 204)
        self.assertEqual(guest.post(url + "/actividad", json={**expanded, "sequence": 5, "kind": "print_open"}).status_code, 204)
        self.assertEqual(guest.post(url + "/actividad", json={**expanded, "sequence": 6, "kind": "download"}).status_code, 400)
        with app.app_context():
            self.assertEqual(Visit.query.one().summary["active"], 8)
            self.assertEqual(Visit.query.one().device, "Celular")
            self.assertEqual(Visit.query.one().summary["client"]["model"], "Pixel 9")
            self.assertEqual(Event.query.count(), 5)
            self.assertEqual(Event.query.filter_by(kind="copy_selection").one().label, "")
        export = admin.get("/admin/informes/prueba/lecturas.csv")
        self.assertIn(b"Acceso de prueba", export.data)
        self.assertIn(b"Cruces: 4", export.data)
        self.assertIn(b"Pixel 9", export.data)
        self.assertIn(b"Demora hasta primera apertura", export.data)
        self.assertIn(b"Bloques del informe", admin.get(f"{panel}/sesiones/{payload['visit']}").data)
        admin.post(panel, data={"_csrf_token": csrf(admin.get(panel)), "action": "pause", "invite": invite_id})
        self.assertEqual(guest.get(url).status_code, 410)
        self.assertEqual(guest.post(url + "/actividad", json=snapshot).status_code, 403)
        admin.post(panel, data={"_csrf_token": csrf(admin.get(panel)), "action": "resume", "invite": invite_id})
        self.assertNotIn(b"Contenido reservado", guest.get(url).data)
        with app.app_context():
            Invitation.query.one().expires_at = now() - timedelta(seconds=1)
            db.session.commit()
            self.assertEqual(Report.query.count(), 1)
        self.assertEqual(guest.get(url).status_code, 410)


if __name__ == "__main__":
    unittest.main()
