import csv
from contextlib import redirect_stdout
from io import StringIO
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.api.v1.endpoints.study import access_digest
from app.core.config import settings
from app.core.database import get_db
from app.core.study_admin_auth import password_digest
from app.main import app
from app.models.lesson import Lesson
from app.models.lesson_item import LessonItem
from app.models.study import StudyParticipant, StudyRun
from app.models.version import Version
from app.study_admin import export, provision


class StudyFlowTest(TestCase):
    def test_fixed_adaptive_resume_and_duplicate_attempts(self):
        with TemporaryDirectory() as temporary:
            file = (Path(temporary) / "study.db").as_posix()
            sync_url = f"sqlite:///{file}"
            with patch.object(settings, "DATABASE_URL", sync_url):
                command.upgrade(Config("alembic.ini"), "head")
            sync_engine = create_engine(sync_url, poolclass=NullPool)
            code = "test-fixed-adaptive-code"
            other_code = "test-other-participant-code"
            with Session(sync_engine) as db:
                db.add_all([
                    Version(id=1, code="v1", name="Alphabet", order_index=1),
                    Version(id=2, code="v2", name="Words", order_index=2),
                ])
                db.add(Lesson(id=1, version_id=1, title="Letters", order_index=1))
                db.add_all([
                    LessonItem(id=index, lesson_id=1, sign_label=label,
                               item_type="static", reference_data={}, media={}, steps=[], order_index=index)
                    for index, label in [(1, "A"), (2, "B")]
                ])
                db.add_all([
                    StudyParticipant(code="P01", access_digest=access_digest(code)),
                    StudyParticipant(code="P02", access_digest=access_digest(other_code), questionnaire={"clarity": 2}),
                ])
                db.flush()
                db.add_all([
                    StudyRun(id=1, participant_code="P01", run_order=1, condition="fixed", sign_set="A", item_ids=[1]),
                    StudyRun(id=2, participant_code="P01", run_order=2, condition="adaptive", sign_set="B", item_ids=[2]),
                ])
                db.commit()
            sync_engine.dispose()
            engine = create_async_engine(f"sqlite+aiosqlite:///{file}")
            sessions = async_sessionmaker(engine, expire_on_commit=False)

            async def test_db():
                async with sessions() as db:
                    yield db

            app.dependency_overrides[get_db] = test_db
            try:
                with TestClient(app) as client:
                    self.exercise_study(client, code, other_code)
                    assert client.portal is not None
                    output = Path(temporary) / "results.csv"
                    with patch("app.study_admin.AsyncSessionLocal", sessions):
                        client.portal.call(export, Namespace(output=output))
                        args = Namespace(participant="p03", assignment=4, set_a=[1], set_b=[2])
                        issued = StringIO()
                        with redirect_stdout(issued):
                            client.portal.call(provision, args)
                        self.assertTrue(issued.getvalue().startswith("P03: "))
                        issued_code = issued.getvalue().split(": ", 1)[1].strip()
                        first = client.post("/api/v1/study/resume", json={"code": issued_code}).json()
                        self.assertEqual((first["condition"], first["item_id"]), ("adaptive", 2))
                        async def duplicate_code_message():
                            try:
                                await provision(args)
                            except SystemExit as error:
                                return str(error)
                            self.fail("Provisioning reused a participant code")

                        self.assertIn("mã người tham gia", client.portal.call(duplicate_code_message).lower())
                    with output.open(encoding="utf-8-sig", newline="") as stream:
                        rows = list(csv.DictReader(stream))
                    self.assertEqual(len(rows), 9)
                    self.assertEqual([row["sequence"] for row in rows if row["condition"] == "fixed"], ["1", "2", "3"])
                    self.exercise_coordinator(client)
                    self.assertEqual(rows[1]["status"], "ai_request_failed")
                    self.assertEqual(rows[1]["valid_number"], "")
                    self.assertEqual(rows[-1]["helpfulness"], "5")
                    client.portal.call(engine.dispose)
            finally:
                del app.dependency_overrides[get_db]

    def exercise_coordinator(self, client):
        prefix = "/api/v1/study-admin"
        headers = {"X-Study-Admin": "1"}
        password = "test-coordinator-password"
        salt = bytes(range(16))
        digest = f"{salt.hex()}:{password_digest(password, salt).hex()}"
        with patch.object(settings, "STUDY_ADMIN_ACCOUNTS", {"coordinator": digest}), \
             patch.object(settings, "STUDY_ADMIN_SECURE_COOKIE", False):
            for path in ("/overview", "/catalog", "/export/detail", "/export/summary"):
                self.assertEqual(client.get(prefix + path).status_code, 401)
            credentials = {"username": "coordinator", "password": password}
            self.assertEqual(client.post(prefix + "/login", json=credentials).status_code, 403)
            login = client.post(prefix + "/login", json=credentials, headers=headers)
            self.assertEqual(login.status_code, 200)
            self.assertIn("HttpOnly", login.headers["set-cookie"])
            overview = client.get(prefix + "/overview").json()
            self.assertGreaterEqual(overview["paired_count"], 1)
            self.assertEqual(len(client.get(prefix + "/catalog").json()), 2)
            issue = dict(participant="P04", assignment=1, set_a=[1], set_b=[2])
            self.assertEqual(client.post(prefix + "/participants", json=issue).status_code, 403)
            issued = client.post(prefix + "/participants", json=issue, headers=headers)
            self.assertEqual(issued.status_code, 200)
            old_code = issued.json()["access_code"]
            rotated = client.post(prefix + "/participants/P04/rotate", headers=headers)
            self.assertEqual(rotated.status_code, 200)
            self.assertEqual(client.post("/api/v1/study/resume", json={"code": old_code}).status_code, 404)
            self.assertEqual(client.post("/api/v1/study/resume", json={"code": rotated.json()["access_code"]}).status_code, 200)
            for kind in ("detail", "summary"):
                export_response = client.get(prefix + f"/export/{kind}")
                self.assertEqual(export_response.status_code, 200)
                self.assertIn("P04", export_response.text)
                self.assertNotIn(rotated.json()["access_code"], export_response.text)
            paired = client.get(prefix + "/export/paired")
            self.assertEqual(paired.status_code, 200)
            self.assertIn("P01", paired.text)
            self.assertNotIn("P04", paired.text)
            profile = next(p["profile"] for p in overview["participants"] if p["code"] == "P01")
            self.assertEqual(profile["experience"], "none")
            self.assertEqual(overview["questionnaire_stats"]["clarity"], {"count": 1, "mean": 2})
            modern = overview["questionnaire_by_version"]["2"]["items"]
            self.assertEqual(modern["clarity"]["mean"], 5)
            self.assertEqual(modern["appearance"]["distribution"], [0, 0, 1, 0, 0])
            self.assertEqual(modern["adaptive_detail"]["mean"], 4)
            self.assertEqual((modern["adaptive_timing"]["count"], modern["adaptive_timing"]["not_applicable"]), (0, 1))
            questionnaire = client.get(prefix + "/export/questionnaire")
            self.assertEqual(questionnaire.status_code, 200)
            answers = list(csv.DictReader(StringIO(questionnaire.text.lstrip("\ufeff"))))
            self.assertEqual(len(answers), 2)
            self.assertEqual((answers[0]["participant"], answers[0]["appearance"], answers[0]["adaptive_detail"]),
                             ("P01", "3", "4"))
            self.assertEqual(answers[0]["engagement"], "")
            self.assertEqual((answers[0]["survey_version"], answers[0]["adaptive_timing"]), ("2", "N/A"))
            self.assertEqual((answers[1]["survey_version"], answers[1]["clarity"]), ("1", "2"))
            outside_library = {"title": "Apple", "label": "APPLE", "item_type": "dynamic", "difficulty": 2}
            self.assertEqual(client.post(prefix + "/lessons", json=outside_library, headers=headers).status_code, 422)
            for label in ("J", "Z", "THANK YOU", "BYE"):
                payload = {"title": label, "label": label, "item_type": "dynamic", "difficulty": 2}
                self.assertEqual(client.post(prefix + "/lessons", json=payload, headers=headers).status_code, 201)
            catalog = client.get(prefix + "/catalog").json()
            ids = {item["label"]: item["id"] for item in catalog if item["item_type"] == "dynamic"}
            self.assertEqual(set(ids), {"J", "Z", "THANK YOU", "BYE"})
            mixed = dict(participant="P05", assignment=1, set_a=[1, ids["J"]], set_b=[2, ids["Z"]])
            self.assertEqual(client.post(prefix + "/participants", json={**mixed, "set_b": [ids["J"]]}, headers=headers).status_code, 422)
            issued_mixed = client.post(prefix + "/participants", json=mixed, headers=headers)
            self.assertEqual(issued_mixed.status_code, 200, issued_mixed.text)
            access = {"code": issued_mixed.json()["access_code"]}
            def study_post(route, payload):
                response = client.post("/api/v1/study/" + route, json={**access, **payload})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()
            block = study_post("enroll", {
                "name": "Mixed Test", "age": 23, "experience": "none", "camera_experience": "sometimes", "consent": True,
            })
            for expected in ([1, ids["J"]], [2, ids["Z"]]):
                run_id = block["run_id"]
                current = study_post("start", {"run_id": run_id})
                for expected_id in expected:
                    self.assertEqual(current["item_id"], expected_id)
                    study_post("attempt", {"run_id": run_id, "observation": {
                        "client_id": str(uuid4()), "revision": current["revision"], "item_id": expected_id,
                        "status": "recognized", "is_correct": True, "duration_ms": 1200,
                    }})
                    current = study_post("resume", {})
                block = study_post("survey", {"run_id": run_id, "helpfulness": 4})
            self.assertEqual(block["phase"], "done")
            dynamic = client.get(prefix + "/overview").json()["analysis_by_type"]["dynamic"]
            self.assertEqual(dynamic["paired_count"], 1)
            self.assertEqual(dynamic["analysis"]["adaptive"]["signs_correct"], 1)
            summary = client.get(prefix + "/export/summary").text
            self.assertIn(",dynamic,", summary)
            self.assertEqual(client.post(prefix + "/logout", headers=headers).status_code, 200)
            self.assertEqual(client.get(prefix + "/overview").status_code, 401)

    def exercise_study(self, client, code, other_code):
        def post(route, body, expected=200):
            response = client.post(f"/api/v1/study/{route}", json=body)
            self.assertEqual(response.status_code, expected, response.text)
            return response.json()

        auth = {"code": code}
        fixed = {**auth, "run_id": 1}
        adaptive = {**auth, "run_id": 2}

        def record(run, revision, item, **fields):
            return {
                **run,
                "observation": {"client_id": str(uuid4()), "revision": revision, "item_id": item, **fields},
            }

        self.assertEqual(post("resume", auth)["profile_complete"], False)
        profile = {**auth, "name": "Study Tester", "age": 21, "experience": "none",
                   "camera_experience": "sometimes", "consent": True}
        self.assertTrue(post("enroll", profile)["profile_complete"])
        post("questionnaire", {**auth, "answers": {"clarity": 5}}, 409)
        self.assertEqual(post("resume", auth)["phase"], "ready")
        post("start", adaptive, 409)
        post("start", {**fixed, "code": other_code}, 404)
        self.assertEqual(post("start", fixed)["condition"], "fixed")
        post("attempt", record(fixed, 0, 2, status="recognized", is_correct=False), 409)
        post("attempt", record(fixed, 0, 1, status="recognized", is_correct=False, feedback_level_shown=2), 422)

        wrong = record(fixed, 0, 1, status="recognized", is_correct=False, feedback_level_shown=1,
                       history={"H": {"level": 1, "attempts": 1, "recent": ["wrong"],
                                      "last_feedback_level": 1, "feedbacks_shown": 1}})
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(lambda _: post("attempt", wrong), range(2)))
        self.assertEqual(receipts, [{"attempt_no": 1, "revision": 1, "item_finished": False}] * 2)
        post("attempt", record(fixed, 0, 1, status="recognized", is_correct=True), 409)
        failure = post("attempt", record(fixed, 1, 1, status="ai_request_failed"))
        self.assertIsNone(failure["attempt_no"])
        self.assertEqual(post("resume", auth)["valid_count"], 1)
        correct = record(fixed, 2, 1, status="recognized", is_correct=True)
        self.assertEqual(post("attempt", correct)["attempt_no"], 2)
        self.assertEqual(post("attempt", correct)["attempt_no"], 2)
        self.assertEqual(post("resume", auth)["phase"], "survey")
        self.assertEqual(post("survey", {**fixed, "helpfulness": 4})["condition"], "adaptive")
        self.assertEqual(post("start", adaptive)["history"], {})
        for revision in range(6):
            observation = record(adaptive, revision, 2, status="recognized",
                                 is_correct=False, feedback_level_shown=min(revision + 1, 3))
            self.assertEqual(post("attempt", observation)["item_finished"], revision == 5)
        self.assertFalse(post("resume", auth).get("questionnaire_submitted", False))
        post("questionnaire", {**auth, "answers": {"adaptive_detail": 6}}, 422)
        post("questionnaire", {**auth, "version": 2, "answers": {
            "clarity": 5, "appearance": 3, "adaptive_detail": 4, "adaptive_timing": None,
        }})
        completed = post("survey", {**adaptive, "helpfulness": 5})
        self.assertEqual((completed["phase"], completed["adaptive_run_order"]), ("done", 2))
        self.assertEqual(post("resume", auth)["phase"], "done")
