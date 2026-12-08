"""apk-v68 tests: a brand the AI cannot tell is "Unbranded", not "Unknown".

He reported (Dec 7, v1.66) that a listing was blocked with "eBay
requires Brand for this category" — the AI had written Brand
"Unknown" (its instructed word for a brand it cannot tell), and the
app then dropped that value before publish and flagged Brand as
missing in the check. eBay's word for a brand-less item is
"Unbranded", so v68 maps Brand "Unknown" to "Unbranded" at every
point that matters: the AI prompt, the identify output, the draft
read and save, the required-aspects check, and the publish payload.

Only Brand maps. An empty Brand stays empty (unidentified is not
the same as brand-less), and "Unknown" is still dropped for every
other aspect, since there is no "Unbranded" for Model or Color.

PRIVACY: the repo is PUBLIC. No real policy ID, address, or secret
appears in code, fixtures, or test output.

eBay and Gemini are always mocked; no test here reaches the network.
Storage dirs are monkeypatched to a temp dir per test.
"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PY_DIR = os.path.join(REPO, "app", "src", "main", "python")
sys.path.insert(0, PY_DIR)

import app as m  # noqa: E402  (imports cleanly; __main__ guard prevents serving)


def tearDownModule():
    sys.modules.pop("app", None)


# Dummy policies only — never real policy IDs.
FLAT_POLICY = {"fulfillmentPolicyId": "111", "name": "Dummy Flat",
               "marketplaceId": "EBAY_US",
               "shippingOptions": [{"optionType": "DOMESTIC",
                                    "costType": "FLAT_RATE",
                                    "shippingServices": [{"shippingServiceCode": "USPSParcel"}]}]}


class CleanAspectsBrandTest(unittest.TestCase):
    def test_brand_unknown_maps_to_unbranded_all_cases(self):
        for raw in ("Unknown", "UNKNOWN", " unknown ", "uNkNoWn"):
            out = m._clean_aspects({"Brand": raw, "Type": "Figurine"})
            self.assertEqual(out, {"Brand": ["Unbranded"],
                                   "Type": ["Figurine"]}, raw)

    def test_lowercase_brand_key_maps_too(self):
        out = m._clean_aspects({"brand": "Unknown"})
        self.assertEqual(out, {"brand": ["Unbranded"]})

    def test_real_brand_untouched(self):
        out = m._clean_aspects({"Brand": "Royal Doulton",
                                "Color": "Multicolor"})
        self.assertEqual(out, {"Brand": ["Royal Doulton"],
                               "Color": ["Multicolor"]})

    def test_empty_brand_is_dropped_not_mapped(self):
        # An empty Brand means unidentified, not brand-less — claiming
        # "Unbranded" could misrepresent a branded item.
        out = m._clean_aspects({"Brand": "", "Type": "Figurine"})
        self.assertEqual(out, {"Type": ["Figurine"]})
        out = m._clean_aspects({"Brand": "   ", "Type": "Figurine"})
        self.assertEqual(out, {"Type": ["Figurine"]})

    def test_unknown_still_dropped_for_other_aspects(self):
        out = m._clean_aspects({"Brand": "Unbranded", "Model": "Unknown",
                                "Color": "UNKNOWN", "MPN": "unknown ",
                                "Type": "Figurine"})
        self.assertEqual(out, {"Brand": ["Unbranded"],
                               "Type": ["Figurine"]})


class MissingRequiredBrandTest(unittest.TestCase):
    def test_brand_unknown_counts_as_filled(self):
        req = [{"name": "Brand"}]
        for raw in ("Unknown", "UNKNOWN", " unknown "):
            self.assertEqual(
                m._missing_required_aspects({"Brand": raw}, req), [], raw)

    def test_brand_unbranded_counts_as_filled(self):
        req = [{"name": "Brand"}]
        self.assertEqual(
            m._missing_required_aspects({"Brand": "Unbranded"}, req), [])

    def test_brand_empty_or_absent_still_missing(self):
        req = [{"name": "Brand"}]
        self.assertEqual(
            m._missing_required_aspects({"Brand": ""}, req), ["Brand"])
        self.assertEqual(
            m._missing_required_aspects({}, req), ["Brand"])

    def test_other_aspect_unknown_still_missing(self):
        req = [{"name": "Brand"}, {"name": "Color"}, {"name": "MPN"}]
        attrs = {"Brand": "Unknown", "Color": "Unknown"}
        self.assertEqual(m._missing_required_aspects(attrs, req),
                         ["Color", "MPN"])


class NormalizeBrandTest(unittest.TestCase):
    def test_maps_only_brand(self):
        out = m._normalize_brand({"Brand": "Unknown", "Color": "Unknown",
                                  "Model": "Unknown"})
        self.assertEqual(out, {"Brand": "Unbranded", "Color": "Unknown",
                               "Model": "Unknown"})

    def test_empty_brand_stays_empty(self):
        self.assertEqual(m._normalize_brand({"Brand": ""}), {"Brand": ""})
        self.assertEqual(m._normalize_brand({"Brand": "  "}),
                         {"Brand": "  "})

    def test_none_and_empty_are_safe(self):
        self.assertEqual(m._normalize_brand(None), {})
        self.assertEqual(m._normalize_brand({}), {})

    def test_returns_a_new_dict(self):
        attrs = {"Brand": "Unknown"}
        out = m._normalize_brand(attrs)
        self.assertEqual(attrs, {"Brand": "Unknown"})
        self.assertEqual(out, {"Brand": "Unbranded"})


class IdentifyNormalizesBrandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = {}
        for attr, sub in (("DRAFTS_DIR", "drafts"), ("PHOTOS_DIR", "photos")):
            self.orig[attr] = getattr(m, attr)
            p = os.path.join(self.tmp, sub)
            os.makedirs(p, exist_ok=True)
            setattr(m, attr, p)
        self.photo = os.path.join(m.PHOTOS_DIR, "p.jpg")
        with open(self.photo, "wb") as f:
            f.write(b"\xff\xd8fakejpgbytes")

    def tearDown(self):
        for attr, val in self.orig.items():
            setattr(m, attr, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_gemini(self, attributes):
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {"candidates": [{"content": {"parts": [
            {"text": json.dumps({
                "title": "Test item", "description": "A test item.",
                "category": "Dolls", "attributes": attributes,
                "identification_notes": "Saw it."})}]}}]}
        return resp

    def test_identify_returns_unbranded_for_unknown_brand(self):
        # The v67 contract: a reanalyze after this fix must return
        # Brand "Unbranded" for a brand-less item, not "Unknown".
        with mock.patch.object(m, "GEMINI_KEY", "test-key"), \
                mock.patch.object(m.requests, "post",
                                  return_value=self._fake_gemini(
                                      {"Brand": "Unknown",
                                       "Color": "Unknown",
                                       "Era": "1980s"})):
            out = m._gemini_identify(["p.jpg"])
        self.assertEqual(out["attributes"],
                         {"Brand": "Unbranded", "Color": "Unknown",
                          "Era": "1980s"})

    def test_identify_keeps_a_real_brand(self):
        with mock.patch.object(m, "GEMINI_KEY", "test-key"), \
                mock.patch.object(m.requests, "post",
                                  return_value=self._fake_gemini(
                                      {"Brand": "Mattel"})):
            out = m._gemini_identify(["p.jpg"])
        self.assertEqual(out["attributes"], {"Brand": "Mattel"})


class DraftReadSaveBrandTest(unittest.TestCase):
    """A stored Brand of "Unknown" reads as "Unbranded" and saves that way."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = {}
        for attr, sub in (("DRAFTS_DIR", "drafts"), ("PHOTOS_DIR", "photos")):
            self.orig[attr] = getattr(m, attr)
            p = os.path.join(self.tmp, sub)
            os.makedirs(p, exist_ok=True)
            setattr(m, attr, p)
        self.client = m.app.test_client()
        self.draft = {"id": "d1", "title": "Test item", "photos": ["p.jpg"],
                      "attributes": {"Brand": "Unknown",
                                     "Color": "Unknown"}}
        with open(os.path.join(m.DRAFTS_DIR, "d1.json"), "w",
                  encoding="utf-8") as f:
            json.dump(self.draft, f)

    def tearDown(self):
        for attr, val in self.orig.items():
            setattr(m, attr, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_get_shows_unbranded(self):
        r = self.client.get("/api/drafts/d1")
        self.assertEqual(r.status_code, 200)
        attrs = r.get_json()["draft"]["attributes"]
        self.assertEqual(attrs["Brand"], "Unbranded")
        # Other aspects are untouched by the Brand mapping.
        self.assertEqual(attrs["Color"], "Unknown")

    def test_put_stores_unbranded(self):
        r = self.client.put("/api/drafts/d1", json={
            "attributes": {"Brand": "Unknown", "Color": "Red"}})
        self.assertEqual(r.status_code, 200)
        with open(os.path.join(m.DRAFTS_DIR, "d1.json"),
                  encoding="utf-8") as f:
            stored = json.load(f)
        self.assertEqual(stored["attributes"]["Brand"], "Unbranded")
        self.assertEqual(stored["attributes"]["Color"], "Red")


class ScreenshotCaseEndToEndTest(unittest.TestCase):
    """The screenshot case: a stored Brand of "Unknown" with Brand
    required for the category — the check must pass and the publish
    payload must carry Brand "Unbranded". eBay fully mocked."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = {}
        for attr, sub in (("DRAFTS_DIR", "drafts"), ("PHOTOS_DIR", "photos")):
            self.orig[attr] = getattr(m, attr)
            p = os.path.join(self.tmp, sub)
            os.makedirs(p, exist_ok=True)
            setattr(m, attr, p)
        self.photo = os.path.join(m.PHOTOS_DIR, "p.jpg")
        with open(self.photo, "wb") as f:
            f.write(b"\xff\xd8fakejpgbytes")
        self.draft = {"id": "d1", "photos": ["p.jpg"]}
        self.fields = {
            "title": "Test item",
            "description": "A test item.",
            "price_val": 10.0,
            "condition": "NEW",
            "condition_details": "",
            "category_id": "123",
            "fulfillment_id": "111",
            "payment_id": "222",
            "return_id": "333",
            "attributes": {"Brand": "Unknown"},
            "best_offer_terms": None,
        }
        self.inventory_payload = None
        self.offer_payload = None
        self.saved = []
        self.aspects = ([{"name": "Brand", "values": []}], [])
        self.conditions = (None, None)

    def tearDown(self):
        for attr, val in self.orig.items():
            setattr(m, attr, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_call(self, method, path, token, payload=None):
        if (method, path) == ("GET", "/sell/inventory/v1/location"):
            return {"locations": [{"merchantLocationKey": "LOC1"}]}
        if method == "GET" and path.startswith(
                "/sell/account/v1/fulfillment_policy"):
            if "?" in path:
                return {"fulfillmentPolicies": []}
            return FLAT_POLICY
        if method == "PUT" and path.startswith(
                "/sell/inventory/v1/inventory_item/"):
            self.inventory_payload = payload
            return {}
        if (method, path) == ("POST", "/sell/inventory/v1/offer"):
            self.offer_payload = payload
            return {"offerId": "OFFER1"}
        if method == "POST" and path.startswith("/sell/inventory/v1/offer/"):
            return {"listingId": "999"}
        if method == "GET" and path.startswith("/sell/inventory/v1/offer?sku="):
            return {"offers": []}
        if method == "GET" and path.startswith("/sell/listing/v1/item/"):
            return {}
        raise AssertionError(f"unexpected eBay call {method} {path}")

    def _run(self, fields=None):
        f = dict(self.fields)
        if fields:
            f.update(fields)
        d = dict(self.draft)
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_upload_picture",
                                  return_value="https://i.ebayimg.com/fake.jpg"), \
                mock.patch.object(m, "_category_aspects",
                                  return_value=self.aspects), \
                mock.patch.object(m, "_category_conditions",
                                  return_value=self.conditions), \
                mock.patch.object(m, "_ebay_call",
                                  side_effect=self._fake_call), \
                mock.patch.object(m, "_save_draft",
                                  side_effect=lambda d: self.saved.append(dict(d))), \
                mock.patch.object(m, "EBAY_MERCHANT_LOCATION_KEY", ""):
            return m._do_publish(d, f)

    def test_stored_unknown_brand_lists_as_unbranded(self):
        self._run()
        self.assertIsNotNone(self.inventory_payload)
        self.assertEqual(
            self.inventory_payload["product"]["aspects"],
            {"Brand": ["Unbranded"]})

    def test_other_unknown_aspect_still_blocks(self):
        # The Brand half passes, but an "Unknown" Color the category
        # also requires still blocks — the fix is Brand-only.
        self.aspects = ([{"name": "Brand", "values": []},
                         {"name": "Color", "values": []}], [])
        with self.assertRaises(m._PublishValidationError) as ctx:
            self._run(fields={"attributes": {"Brand": "Unknown",
                                             "Color": "Unknown"}})
        msg = str(ctx.exception)
        self.assertIn("Color", msg)
        self.assertNotIn("Brand", msg)


if __name__ == "__main__":
    unittest.main()
