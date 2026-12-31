import io
import os
import sys
import tempfile
import unittest

os.environ["SQLITE_PATH"] = os.path.join(tempfile.gettempdir(), "siteledger_unit_test.db")
os.environ["DEMO_MODE"] = "1"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import app as sl  # noqa: E402


class SiteLedgerTests(unittest.TestCase):
    def setUp(self):
        if os.path.exists(os.environ["SQLITE_PATH"]):
            os.remove(os.environ["SQLITE_PATH"])
        sl.RAZORPAY_KEY_ID = ""
        sl.RAZORPAY_KEY_SECRET = ""
        sl.init_db()
        self.c1 = sl.app.test_client()
        self.c2 = sl.app.test_client()

    def test_health_and_home(self):
        for route in ["/", "/estimator", "/scanner", "/tracker", "/pricing", "/dsr-guide", "/faq", "/about", "/contact", "/terms", "/privacy"]:
            self.assertEqual(self.c1.get(route).status_code, 200, f"Failed route: {route}")
        res = self.c1.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["status"], "ok")

    def test_guest_isolation_and_free_limit(self):
        r1 = self.c1.post("/api/projects", json={"name": "P1", "optimized_budget": 1000000})
        r2 = self.c1.post("/api/projects", json={"name": "P2", "optimized_budget": 2000000})
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r2.status_code, 201)
        # 3rd project blocked on Free plan
        r3 = self.c1.post("/api/projects", json={"name": "P3", "optimized_budget": 3000000})
        self.assertEqual(r3.status_code, 403)
        self.assertTrue(r3.get_json().get("upgrade_required"))
        # Another guest cannot see or delete c1's projects
        self.assertEqual(len(self.c2.get("/api/projects").get_json()), 0)
        pid = r1.get_json()["id"]
        self.assertEqual(self.c2.delete(f"/api/projects/{pid}").status_code, 403)

    def test_project_rename_expense_edit_and_exports(self):
        pid = self.c1.post("/api/projects", json={"name": "Villa", "company_name": "A & B Builders", "optimized_budget": 4000000}).get_json()["id"]
        self.assertEqual(self.c1.put(f"/api/projects/{pid}", json={"name": "Villa Updated", "company_name": "A & B Builders"}).status_code, 200)
        eid = self.c1.post(f"/api/projects/{pid}/expenses", json={"stage": "Foundation", "material": "Cement", "amount": 45000}).get_json()["id"]
        self.assertEqual(self.c1.put(f"/api/expenses/{eid}", json={"stage": "RCC Frame", "material": "TMT Steel", "quantity": "1t", "vendor": "Tata", "amount": 69000}).status_code, 200)
        exps = self.c1.get(f"/api/projects/{pid}/expenses").get_json()
        self.assertEqual(exps[0]["material"], "TMT Steel")
        pdf = self.c1.get(f"/api/projects/{pid}/export/pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.data[:4], b"%PDF")
        self.assertEqual(self.c1.get(f"/api/projects/{pid}/export/csv").status_code, 200)

    def test_dxf_upload_and_copilot(self):
        dxf = b"0\nSECTION\n2\nENTITIES\n0\nLWPOLYLINE\n0\nTEXT\n1\nBedroom 1800 sq.ft\n0\nENDSEC\n0\nEOF\n"
        res = self.c1.post("/api/upload-plan", data={"file": (io.BytesIO(dxf), "plan.dxf")}, content_type="multipart/form-data")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["detected_area"], 1800)
        self.assertIn("Bedroom", data["detected_rooms"])

    def test_auth_reset_and_razorpay_security(self):
        self.assertEqual(self.c1.post("/api/auth/register", json={"name": "Aadi", "email": "a@b.com", "password": "secret123"}).status_code, 201)
        fp = self.c1.post("/api/auth/forgot-password", json={"email": "a@b.com"}).get_json()
        self.assertEqual(self.c1.post("/api/auth/reset-password", json={"email": "a@b.com", "token": fp["demo_token"], "new_password": "newpass123"}).status_code, 200)
        # Razorpay live mode cannot be bypassed with demo payload
        sl.RAZORPAY_KEY_ID, sl.RAZORPAY_KEY_SECRET = "rzp_live_1", "sec_1"
        self.assertEqual(self.c1.post("/api/billing/verify", json={"mode": "demo"}).status_code, 400)

    def test_ml_price_trends_and_burn_forecast(self):
        tr = self.c1.get("/api/ml/price-trends?city=Kolkata&material=steel")
        self.assertEqual(tr.status_code, 200)
        self.assertEqual(len(tr.get_json()["labels"]), 12)
        pid = self.c1.post("/api/projects", json={"name": "ML Test", "optimized_budget": 1000000}).get_json()["id"]
        for amt in [20000, 22000, 21000, 250000]:
            self.c1.post(f"/api/projects/{pid}/expenses", json={"stage": "Foundation", "material": "Steel", "amount": amt})
        fc = self.c1.get(f"/api/projects/{pid}/ml-forecast").get_json()
        self.assertGreater(fc["eac"], 0)
        self.assertTrue(len(fc["anomalies"]) >= 1)



    def test_roadmap_routes(self):
        cat = self.c1.get("/api/dsr-catalog?soil=black_cotton&zone=IV")
        self.assertEqual(cat.status_code, 200)
        self.assertGreaterEqual(cat.get_json()["total_items"], 100)

        rates = self.c1.get("/api/live-rates")
        self.assertEqual(rates.status_code, 200)
        self.assertIn("cement_opc_50kg", rates.get_json()["rates"])

        wa = self.c1.post("/webhook/whatsapp", json={"Body": "Paid Rs. 12,500 for cement"})
        self.assertEqual(wa.status_code, 200)
        self.assertEqual(wa.get_json()["parsed_amount_inr"], 12500.0)

        seo = self.c1.get("/house-cost-kolkata")
        self.assertEqual(seo.status_code, 200)
        self.assertIn(b"Kolkata", seo.data)


    def test_p0_server_recalculates_manipulated_budgets(self):
        payload = {
            "name": "Tampered Budget Villa", "city": "Kolkata",
            "area_per_floor": 1500, "floors": 2,
            "standard_budget": 1, "optimized_budget": 1,
            "margin_pct": 10, "overhead_pct": 8, "gst_enabled": True,
            "masonry_spec": "AAC Blocks", "cement_spec": "PPC Grade",
            "steel_spec": "Fe550D", "plaster_spec": "12mm Optimized",
            "custom_rates": {"cement": 400, "steel": 69, "sand": 78, "agg": 85, "labour": 750},
        }
        response = self.c1.post("/api/projects", json=payload)
        self.assertEqual(response.status_code, 201)
        result = response.get_json()
        expected = sl.calculate_project_budgets(
            1500, 2, "Kolkata", 10, 8, True, "AAC Blocks", "PPC Grade",
            "Fe550D", "12mm Optimized", payload["custom_rates"],
        )
        self.assertEqual((result["standard_budget"], result["optimized_budget"]), expected)
        self.assertNotEqual(result["standard_budget"], 1)
        saved = self.c1.get("/api/projects").get_json()[0]
        self.assertEqual(saved["standard_budget"], expected[0])
        self.assertEqual(saved["optimized_budget"], expected[1])

    def test_p0_invalid_custom_rates_rejected(self):
        bad_rates = ["bad", {"cement": "abc"}, {"steel": -1}, {"sand": float("nan")},
                     {"agg": float("inf")}, {"labour": 100001}, {"cement": True}, {"unknown": 10}]
        for rates in bad_rates:
            response = self.c1.post("/api/projects", json={"name": "Bad rate", "custom_rates": rates})
            self.assertEqual(response.status_code, 400, repr(rates))

    def test_p0_invalid_percentages_rejected(self):
        for payload in ({"margin_pct": -1}, {"margin_pct": 101}, {"overhead_pct": -1},
                        {"overhead_pct": 101}, {"margin_pct": float("nan")},
                        {"overhead_pct": float("inf")}):
            response = self.c1.post("/api/projects", json={"name": "Bad percentage", **payload})
            self.assertEqual(response.status_code, 400, repr(payload))

    def test_p0_valid_project_and_labour_unit(self):
        response = self.c1.post("/api/projects", json={
            "name": "Valid Kolkata Home", "city": "Kolkata", "area_per_floor": 1200,
            "floors": 2, "margin_pct": 12, "overhead_pct": 6, "gst_enabled": False,
            "custom_rates": {"cement": 410, "steel": 70, "sand": 80, "agg": 88, "labour": 780},
        })
        self.assertEqual(response.status_code, 201)
        project = self.c1.get("/api/projects").get_json()[0]
        labour = [row for row in sl.compute_project_boq(project) if row[0] == "CPWD MEP / LAB-01"][0]
        self.assertIn("sq.ft", labour[2])


    def test_labour_tab_uses_daily_wages_not_area_allowance(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parents[1] / "templates" / "estimator.html").read_text(encoding="utf-8")
        self.assertIn("const skilledDailyRate = 750, unskilledDailyRate = 480", html)
        self.assertIn("const workforceCost = (sk * skilledDailyRate + usk * unskilledDailyRate) * cityMult", html)
        self.assertNotIn("(sk*rL+usk*480)*cityMult", html)

if __name__ == "__main__":
    unittest.main()
