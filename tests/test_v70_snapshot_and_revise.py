"""apk-v70 tests: the last stale-offer gaps, plus live price/title.

A saved offer is a snapshot: eBay publishes what the offer was
created with, not the app's current data. Snapshot-discard rules
already covered shipping policy (v34), condition (v35), quantity
(v63), and category (v69). v70 adds the five remaining offer
fields: price, description, payment policy, return policy, and
Best Offer terms. Changing any of them after a failed publish
must discard the stale offer so the retry creates a fresh offer
carrying the new value; changing none of them must reuse the
saved offer with no spurious discard. Batch publish shares
_do_publish and must behave the same.

v70 also extends the one-button live update (photos + quantity)
to price and title: one preview, one confirm card naming every
change, partial failure reported per part, and single-part
endpoints as thin wrappers over the same apply helpers.

PRIVACY: the repo is PUBLIC. Every id here is obviously dummy.
eBay is always mocked; no test reaches the network.
"""

import copy
import hashlib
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

import app as m  # noqa: E402


def tearDownModule():
    sys.modules.pop("app", None)


FLAT = {"fulfillmentPolicyId": "111", "name": "Dummy Flat",
        "marketplaceId": "EBAY_US",
        "shippingOptions": [{"optionType": "DOMESTIC",
                             "costType": "FLAT_RATE",
                             "shippingServices": [
                                 {"shippingServiceCode": "USPSParcel"}]}]}

TERMS_ON = {"bestOfferEnabled": True,
            "autoDeclinePrice": {"currency": "USD", "value": "5.00"},
            "autoAcceptPrice": {"currency": "USD", "value": "8.00"}}


class _PublishBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = {}
        for attr, sub in (("DRAFTS_DIR", "drafts"),
                          ("PHOTOS_DIR", "photos")):
            self.orig[attr] = getattr(m, attr)
            path = os.path.join(self.tmp, sub)
            os.makedirs(path, exist_ok=True)
            setattr(m, attr, path)
        self.orig["PRESET_FILE"] = m.PRESET_FILE
        m.PRESET_FILE = os.path.join(self.tmp, "preset.json")
        with open(os.path.join(m.PHOTOS_DIR, "p.jpg"), "wb") as f:
            f.write(b"\xff\xd8fakejpgbytes")
        self.calls = []
        self.offer_payloads = []
        self.publish_failures = []
        self.create_error = None
        self.existing_offer = None
        self.offer_counter = 0
        self.client = m.app.test_client()

    def tearDown(self):
        for attr, val in self.orig.items():
            setattr(m, attr, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_call(self, method, path, token, payload=None):
        self.calls.append((method, path))
        if (method, path) == ("GET", "/sell/inventory/v1/location"):
            return {"locations": [{"merchantLocationKey": "LOC1"}]}
        if method == "GET" and path.startswith(
                "/sell/account/v1/fulfillment_policy/"):
            return FLAT
        if method == "PUT" and path.startswith(
                "/sell/inventory/v1/inventory_item/"):
            return {}
        if (method, path) == ("POST", "/sell/inventory/v1/offer"):
            if self.create_error is not None:
                raise self.create_error
            self.offer_counter += 1
            self.offer_payloads.append(copy.deepcopy(payload))
            return {"offerId": "OFFER-%d" % self.offer_counter}
        if method == "GET" and path.startswith(
                "/sell/inventory/v1/offer?sku="):
            return {"offers": [copy.deepcopy(self.existing_offer)]}
        if method == "POST" and path.startswith(
                "/sell/inventory/v1/offer/"):
            if self.publish_failures:
                raise self.publish_failures.pop(0)
            return {"listingId": "999"}
        if method == "DELETE" and path.startswith(
                "/sell/inventory/v1/offer/"):
            return {}
        if method == "GET" and path.startswith("/sell/listing/v1/item/"):
            return {}
        raise AssertionError("unexpected eBay call %s %s" % (method, path))

    def _fields(self, **over):
        fields = {"title": "Test item", "description": "A test item.",
                  "price_val": 10.0, "condition": "NEW",
                  "condition_details": "", "category_id": "123",
                  "fulfillment_id": "111", "payment_id": "222",
                  "return_id": "333", "attributes": {},
                  "best_offer_terms": None, "quantity": 1}
        fields.update(over)
        return fields

    def _run(self, draft, fields):
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_upload_picture",
                                  return_value="https://i.ebayimg.com/fake.jpg"), \
                mock.patch.object(m, "_category_aspects",
                                  return_value=(None, None)), \
                mock.patch.object(m, "_category_conditions",
                                  return_value=(["NEW"], True)), \
                mock.patch.object(m, "_category_is_leaf",
                                  return_value=True), \
                mock.patch.object(m, "_ebay_call",
                                  side_effect=self._fake_call), \
                mock.patch.object(m, "EBAY_MERCHANT_LOCATION_KEY", ""):
            return m._do_publish(draft, fields)

    def _first_failure(self, fields=None):
        """Publish once, fail after the offer is saved, return the
        saved draft exactly as the retry would load it."""
        self.publish_failures = [RuntimeError("eBay said (error 500): boom.")]
        draft = {"id": "d1", "photos": ["p.jpg"]}
        with self.assertRaises(RuntimeError):
            self._run(draft, fields or self._fields())
        saved = m._load_draft("d1")
        self.assertEqual(saved["ebay_offer_id"], "OFFER-1")
        self.calls = []
        return saved

    def _deletes(self):
        return [p for (method, p) in self.calls if method == "DELETE"]


class SnapshotDiscardTest(_PublishBase):
    def test_creation_records_all_five_fields(self):
        draft = {"id": "d1", "photos": ["p.jpg"]}
        self._run(draft, self._fields(best_offer_terms=TERMS_ON))
        saved = m._load_draft("d1")
        self.assertEqual(saved["ebay_offer_price"], "10.00")
        self.assertEqual(
            saved["ebay_offer_description_hash"],
            hashlib.sha256(b"A test item.").hexdigest())
        self.assertEqual(saved["ebay_offer_payment_id"], "222")
        self.assertEqual(saved["ebay_offer_return_id"], "333")
        self.assertEqual(saved["ebay_offer_best_offer_terms"], TERMS_ON)

    def test_creation_records_best_offer_off_as_present_none(self):
        draft = {"id": "d1", "photos": ["p.jpg"]}
        self._run(draft, self._fields())
        saved = m._load_draft("d1")
        self.assertIn("ebay_offer_best_offer_terms", saved)
        self.assertIsNone(saved["ebay_offer_best_offer_terms"])

    def test_price_change_after_failure_lists_at_new_price(self):
        saved = self._first_failure()
        listing_id, _url = self._run(saved, self._fields(price_val=12.5))
        self.assertEqual(listing_id, "999")
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertEqual(len(self.offer_payloads), 2)
        self.assertEqual(
            self.offer_payloads[1]["pricingSummary"]["price"]["value"],
            "12.50")
        self.assertEqual(m._load_draft("d1")["ebay_offer_price"], "12.50")

    def test_description_change_after_failure_discards(self):
        saved = self._first_failure()
        self._run(saved, self._fields(description="Edited description."))
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertEqual(self.offer_payloads[1]["listingDescription"],
                         "Edited description.")

    def test_condition_note_change_discards_via_description_hash(self):
        saved = self._first_failure()
        self._run(saved, self._fields(condition_details="Small chip."))
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertIn("Condition: Small chip.",
                      self.offer_payloads[1]["listingDescription"])

    def test_payment_policy_change_after_failure_discards(self):
        saved = self._first_failure()
        self._run(saved, self._fields(payment_id="999"))
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertEqual(
            self.offer_payloads[1]["listingPolicies"]["paymentPolicyId"],
            "999")

    def test_return_policy_change_after_failure_discards(self):
        saved = self._first_failure()
        self._run(saved, self._fields(return_id="888"))
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertEqual(
            self.offer_payloads[1]["listingPolicies"]["returnPolicyId"],
            "888")

    def test_best_offer_turned_on_after_failure_discards(self):
        saved = self._first_failure()
        self._run(saved, self._fields(best_offer_terms=TERMS_ON))
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertEqual(
            self.offer_payloads[1]["listingPolicies"]["bestOfferTerms"],
            TERMS_ON)

    def test_best_offer_turned_off_after_failure_discards(self):
        saved = self._first_failure(
            self._fields(best_offer_terms=TERMS_ON))
        self._run(saved, self._fields(best_offer_terms=None))
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertNotIn(
            "bestOfferTerms",
            self.offer_payloads[1]["listingPolicies"])

    def test_best_offer_auto_price_change_discards(self):
        saved = self._first_failure(
            self._fields(best_offer_terms=TERMS_ON))
        changed = copy.deepcopy(TERMS_ON)
        changed["autoAcceptPrice"]["value"] = "9.00"
        self._run(saved, self._fields(best_offer_terms=changed))
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-1"])
        self.assertEqual(
            self.offer_payloads[1]["listingPolicies"]["bestOfferTerms"]
            ["autoAcceptPrice"]["value"], "9.00")

    def test_no_change_reuses_saved_offer_for_every_field(self):
        cases = [
            ("price", self._fields()),
            ("description", self._fields()),
            ("payment", self._fields()),
            ("return", self._fields()),
            ("best offer off", self._fields()),
            ("best offer on", self._fields(best_offer_terms=TERMS_ON)),
        ]
        for name, fields in cases:
            with self.subTest(name=name):
                self.setUp()
                try:
                    saved = self._first_failure(fields)
                    self._run(saved, copy.deepcopy(fields))
                    self.assertEqual(self._deletes(), [])
                    self.assertEqual(len(self.offer_payloads), 1)
                    publish = [p for (method, p) in self.calls
                               if method == "POST" and "/publish" in p]
                    self.assertEqual(
                        publish,
                        ["/sell/inventory/v1/offer/OFFER-1/publish"])
                finally:
                    self.tearDown()

    def test_canonical_forms_do_not_discard(self):
        saved = self._first_failure(
            self._fields(best_offer_terms=TERMS_ON))
        saved["ebay_offer_price"] = "10.0"
        saved["ebay_offer_best_offer_terms"] = {
            "autoAcceptPrice": {"value": "8", "currency": "usd"},
            "bestOfferEnabled": True,
            "autoDeclinePrice": {"value": "5.0", "currency": "USD"},
        }
        self._run(saved, self._fields(best_offer_terms=TERMS_ON))
        self.assertEqual(self._deletes(), [])
        self.assertEqual(len(self.offer_payloads), 1)

    def test_old_draft_without_records_keeps_reuse(self):
        draft = {"id": "d1", "photos": ["p.jpg"],
                 "ebay_offer_id": "OLD-OFFER"}
        self._run(draft, self._fields(
            price_val=99.0, description="Changed.", payment_id="999",
            return_id="888", best_offer_terms=TERMS_ON))
        self.assertEqual(self._deletes(), [])
        self.assertEqual(self.offer_payloads, [])

    def test_discard_clears_every_recorded_key(self):
        draft = {"id": "d1", "photos": ["p.jpg"],
                 "ebay_offer_id": "OLD-OFFER",
                 "ebay_offer_price": "10.00",
                 "ebay_offer_description_hash": "abc",
                 "ebay_offer_payment_id": "222",
                 "ebay_offer_return_id": "333",
                 "ebay_offer_best_offer_terms": None}
        with mock.patch.object(m, "_ebay_call",
                               side_effect=self._fake_call):
            m._discard_offer(draft, "tok")
        for key in ("ebay_offer_id", "ebay_offer_price",
                    "ebay_offer_description_hash", "ebay_offer_payment_id",
                    "ebay_offer_return_id", "ebay_offer_best_offer_terms"):
            self.assertNotIn(key, draft)

    def test_25002_reuse_records_reported_fields(self):
        self.create_error = RuntimeError("eBay said (error 25002): exists.")
        self.existing_offer = {
            "offerId": "OFFER-OLD", "categoryId": "123",
            "availableQuantity": 1,
            "listingDescription": "Old words.",
            "listingPolicies": {
                "fulfillmentPolicyId": "111",
                "paymentPolicyId": "777",
                "returnPolicyId": "666",
                "bestOfferTerms": TERMS_ON,
            },
            "pricingSummary": {"price": {"currency": "USD",
                                         "value": "44.5"}},
        }
        draft = {"id": "d1", "photos": ["p.jpg"]}
        self._run(draft, self._fields())
        saved = m._load_draft("d1")
        self.assertEqual(saved["ebay_offer_id"], "OFFER-OLD")
        self.assertEqual(saved["ebay_offer_price"], "44.50")
        self.assertEqual(
            saved["ebay_offer_description_hash"],
            hashlib.sha256(b"Old words.").hexdigest())
        self.assertEqual(saved["ebay_offer_payment_id"], "777")
        self.assertEqual(saved["ebay_offer_return_id"], "666")
        self.assertEqual(saved["ebay_offer_best_offer_terms"], TERMS_ON)

    def test_25002_reuse_records_best_offer_off(self):
        self.create_error = RuntimeError("eBay said (error 25002): exists.")
        self.existing_offer = {
            "offerId": "OFFER-OLD", "categoryId": "123",
            "availableQuantity": 1,
            "listingPolicies": {"fulfillmentPolicyId": "111",
                                "paymentPolicyId": "222",
                                "returnPolicyId": "333"},
        }
        draft = {"id": "d1", "photos": ["p.jpg"]}
        self._run(draft, self._fields(best_offer_terms=TERMS_ON))
        saved = m._load_draft("d1")
        self.assertIn("ebay_offer_best_offer_terms", saved)
        self.assertIsNone(saved["ebay_offer_best_offer_terms"])

    def test_25002_absent_fields_leave_records_untouched(self):
        self.create_error = RuntimeError("eBay said (error 25002): exists.")
        self.existing_offer = {"offerId": "OFFER-OLD"}
        draft = {"id": "d1", "photos": ["p.jpg"],
                 "ebay_offer_price": "10.00",
                 "ebay_offer_description_hash":
                     hashlib.sha256(b"A test item.").hexdigest(),
                 "ebay_offer_payment_id": "222",
                 "ebay_offer_return_id": "333",
                 "ebay_offer_best_offer_terms": None}
        self._run(draft, self._fields())
        saved = m._load_draft("d1")
        self.assertEqual(saved["ebay_offer_price"], "10.00")
        self.assertEqual(saved["ebay_offer_payment_id"], "222")
        self.assertEqual(saved["ebay_offer_return_id"], "333")
        self.assertIn("ebay_offer_best_offer_terms", saved)
        self.assertIsNone(saved["ebay_offer_best_offer_terms"])

    def test_batch_publish_discards_on_price_change(self):
        with open(m.PRESET_FILE, "w", encoding="utf-8") as f:
            json.dump({"fulfillment_policy_id": "111",
                       "payment_policy_id": "222",
                       "return_policy_id": "333"}, f)
        m._save_draft({
            "id": "d1", "title": "Test item",
            "description": "A test item.", "price": "12.50",
            "condition": "NEW", "quantity": "1", "photos": ["p.jpg"],
            "ebay_offer_id": "OLD-OFFER",
            "ebay_offer_fulfillment_id": "111",
            "ebay_offer_condition": "NEW",
            "ebay_offer_quantity": 1,
            "ebay_offer_category": "123",
            "ebay_offer_price": "10.00",
            "ebay_offer_description_hash":
                hashlib.sha256(b"A test item.").hexdigest(),
            "ebay_offer_payment_id": "222",
            "ebay_offer_return_id": "333",
            "ebay_offer_best_offer_terms": None,
        })
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_upload_picture",
                                  return_value="https://i.ebayimg.com/fake.jpg"), \
                mock.patch.object(m, "_category_aspects",
                                  return_value=(None, None)), \
                mock.patch.object(m, "_category_conditions",
                                  return_value=(["NEW"], True)), \
                mock.patch.object(m, "_category_is_leaf",
                                  return_value=True), \
                mock.patch.object(m, "_ebay_call",
                                  side_effect=self._fake_call), \
                mock.patch.object(m, "EBAY_MERCHANT_LOCATION_KEY", ""):
            resp = self.client.post(
                "/api/ebay/batch-publish",
                json={"draft_ids": ["d1"], "category_id": "123"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["results"][0]["ok"])
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OLD-OFFER"])
        self.assertEqual(
            self.offer_payloads[0]["pricingSummary"]["price"]["value"],
            "12.50")


class _ReviseBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = {}
        for attr, sub in (("DRAFTS_DIR", "drafts"),
                          ("PHOTOS_DIR", "photos")):
            self.orig[attr] = getattr(m, attr)
            path = os.path.join(self.tmp, sub)
            os.makedirs(path, exist_ok=True)
            setattr(m, attr, path)
        self.client = m.app.test_client()
        self._photo_file("d1/1.jpg", b"one")
        self._photo_file("d1/2.jpg", b"two")
        self.urls = ["https://i.ebayimg.com/1.jpg",
                     "https://i.ebayimg.com/2.jpg"]
        m._save_draft({
            "id": "d1", "title": "Old title", "price": "10.00",
            "quantity": "1", "photos": ["d1/1.jpg", "d1/2.jpg"],
            "ebay_listing_id": "123", "ebay_offer_id": "off1",
            "ebay_listing_url": "https://www.ebay.com/itm/123",
            "ebay_sku": "lad1", "ebay_offer_quantity": 1,
            "ebay_offer_price": "10.00",
            "ebay_image_urls": list(self.urls),
            "ebay_photo_hashes": m._draft_photo_hashes(
                ["d1/1.jpg", "d1/2.jpg"]),
        })

    def tearDown(self):
        for attr, val in self.orig.items():
            setattr(m, attr, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _photo_file(self, rel, content):
        full = os.path.join(m.PHOTOS_DIR, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(content)

    def _fake_ebay(self, fail_price_put=False):
        state = {
            "item": {
                "product": {
                    "title": "Old title",
                    "description": "A thing.",
                    "imageUrls": list(self.urls),
                    "aspects": {"Brand": ["Dummy"]},
                },
                "condition": "USED_EXCELLENT",
                "conditionDescription": "Light wear.",
                "packageWeightAndSize": {
                    "weight": {"value": 2, "unit": "POUND"}},
                "availability": {"shipToLocationAvailability":
                                 {"quantity": 1}},
            },
            "offer": {
                "offerId": "off1", "sku": "lad1",
                "marketplaceId": "EBAY_US", "format": "FIXED_PRICE",
                "availableQuantity": 1, "categoryId": "123",
                "listingDescription": "A thing.",
                "listingPolicies": {"fulfillmentPolicyId": "111",
                                    "paymentPolicyId": "222",
                                    "returnPolicyId": "333"},
                "pricingSummary": {"price": {"currency": "USD",
                                             "value": "10.00"}},
                "listingDuration": "GTC", "merchantLocationKey": "home",
                "status": "PUBLISHED", "listingId": "123",
            },
        }
        calls = []
        puts = {"item": [], "offer": []}

        def fake(method, path, token, payload=None):
            calls.append((method, path))
            if method == "GET" and "/inventory_item/" in path:
                return copy.deepcopy(state["item"])
            if method == "GET" and path == "/sell/inventory/v1/offer/off1":
                return copy.deepcopy(state["offer"])
            if method == "GET" and path.startswith(
                    "/sell/inventory/v1/offer?sku="):
                return {"offers": [copy.deepcopy(state["offer"])]}
            if method == "PUT" and "/inventory_item/" in path:
                puts["item"].append(copy.deepcopy(payload))
                state["item"] = copy.deepcopy(payload)
                return {}
            if method == "PUT" and "/offer/" in path:
                puts["offer"].append(copy.deepcopy(payload))
                price = ((payload.get("pricingSummary") or {})
                         .get("price") or {}).get("value")
                if fail_price_put and price == "12.50":
                    raise m._EbayApiError(
                        "eBay said (error 21919302): cannot revise.",
                        status=400, error_id="21919302")
                merged = dict(state["offer"])
                merged.update(copy.deepcopy(payload))
                state["offer"] = merged
                return {}
            raise AssertionError("unexpected eBay call %s %s"
                                 % (method, path))

        return fake, calls, puts, state

    def _upload(self):
        def fake(full, token):
            return "https://i.ebayimg.com/new-" + os.path.basename(full)
        return fake

    def _preview(self, fake, quantity="1", price="10.00",
                 title="Old title"):
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_call", side_effect=fake):
            return self.client.get(
                "/api/drafts/d1/revise",
                query_string={"quantity": quantity, "price": price,
                              "title": title})

    def _execute(self, fake, quantity=1, price="10.00",
                 title="Old title", confirmed=True):
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_call", side_effect=fake), \
                mock.patch.object(m, "_ebay_upload_picture",
                                  side_effect=self._upload()):
            return self.client.post(
                "/api/drafts/d1/revise",
                json={"confirmed": confirmed, "quantity": quantity,
                      "price": price, "title": title})


class RevisePriceTitleTest(_ReviseBase):
    def test_preview_names_all_four_changes(self):
        self._photo_file("d1/2.jpg", b"two-edited")
        fake, _calls, _puts, _state = self._fake_ebay()
        resp = self._preview(fake, quantity="3", price="12.50",
                             title="New title")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertFalse(body["unchanged"])
        self.assertIn("Photo 2 was edited and will be uploaded.",
                      body["changes"])
        self.assertIn("Quantity changes from 1 to 3.", body["changes"])
        self.assertIn("Price changes from $10.00 to $12.50.",
                      body["changes"])
        self.assertIn('Title changes from "Old title" to "New title".',
                      body["changes"])
        self.assertEqual(body["price"]["live_price"], "10.00")
        self.assertEqual(body["title_part"]["live_title"], "Old title")

    def test_execute_updates_all_four_and_preserves_the_rest(self):
        self._photo_file("d1/2.jpg", b"two-edited")
        fake, _calls, puts, state = self._fake_ebay()
        resp = self._execute(fake, quantity=3, price="12.50",
                             title="New title")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        for part in ("photos", "quantity", "price", "title_part"):
            self.assertTrue(body[part]["ok"], part)
            self.assertFalse(body[part]["unchanged"], part)
        self.assertEqual(state["item"]["product"]["title"], "New title")
        self.assertEqual(state["item"]["product"]["imageUrls"],
                         ["https://i.ebayimg.com/1.jpg",
                          "https://i.ebayimg.com/new-2.jpg"])
        self.assertEqual(state["item"]["product"]["aspects"],
                         {"Brand": ["Dummy"]})
        self.assertEqual(state["item"]["product"]["description"],
                         "A thing.")
        self.assertEqual(state["item"]["condition"], "USED_EXCELLENT")
        self.assertEqual(state["item"]["conditionDescription"],
                         "Light wear.")
        self.assertIn("packageWeightAndSize", state["item"])
        self.assertEqual(state["offer"]["availableQuantity"], 3)
        self.assertEqual(
            state["offer"]["pricingSummary"]["price"]["value"], "12.50")
        self.assertEqual(state["offer"]["listingDescription"], "A thing.")
        self.assertEqual(state["offer"]["listingPolicies"]
                         ["paymentPolicyId"], "222")
        # The price PUT ran after the quantity PUT and carried the
        # new quantity, so it could not lose it.
        self.assertEqual(puts["offer"][-1]["availableQuantity"], 3)
        saved = m._load_draft("d1")
        self.assertEqual(saved["title"], "New title")
        self.assertEqual(saved["price"], "12.50")
        self.assertEqual(saved["ebay_offer_price"], "12.50")
        self.assertEqual(saved["quantity"], "3")

    def test_nothing_changed_sends_nothing(self):
        fake, _calls, puts, _state = self._fake_ebay()
        resp = self._preview(fake)
        body = resp.get_json()
        self.assertTrue(body["unchanged"])
        resp = self._execute(fake)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertIn("Nothing to change.", body["message"])
        self.assertEqual(puts["item"], [])
        self.assertEqual(puts["offer"], [])

    def test_partial_failure_names_each_part(self):
        self._photo_file("d1/2.jpg", b"two-edited")
        fake, _calls, _puts, state = self._fake_ebay(fail_price_put=True)
        resp = self._execute(fake, quantity=3, price="12.50",
                             title="New title")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["photos"]["ok"])
        self.assertTrue(body["quantity"]["ok"])
        self.assertTrue(body["title_part"]["ok"])
        self.assertFalse(body["price"]["ok"])
        self.assertIn("the price did not change", body["message"])
        self.assertEqual(
            state["offer"]["pricingSummary"]["price"]["value"], "10.00")
        self.assertEqual(state["item"]["product"]["title"], "New title")

    def test_price_only_endpoints(self):
        fake, _calls, puts, state = self._fake_ebay()
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_call", side_effect=fake):
            resp = self.client.get("/api/drafts/d1/revise-price",
                                   query_string={"price": "12.5"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["changes"],
                             ["Price changes from $10.00 to $12.50."])
            resp = self.client.post(
                "/api/drafts/d1/revise-price",
                json={"confirmed": True, "price": "12.5"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["live_price"], "12.50")
        self.assertEqual(
            state["offer"]["pricingSummary"]["price"]["value"], "12.50")
        # Only the price swapped: quantity, category, description,
        # and policies ride along from the live offer.
        put = puts["offer"][-1]
        self.assertEqual(put["availableQuantity"], 1)
        self.assertEqual(put["categoryId"], "123")
        self.assertEqual(put["listingDescription"], "A thing.")
        self.assertEqual(put["listingPolicies"]["returnPolicyId"], "333")
        self.assertNotIn("status", put)
        self.assertNotIn("listingId", put)

    def test_title_only_endpoints_preserve_item(self):
        fake, _calls, puts, state = self._fake_ebay()
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_call", side_effect=fake):
            resp = self.client.get(
                "/api/drafts/d1/revise-title",
                query_string={"title": "New title"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["live_title"], "Old title")
            resp = self.client.post(
                "/api/drafts/d1/revise-title",
                json={"confirmed": True, "title": "New title"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["live_title"], "New title")
        put = puts["item"][-1]
        self.assertEqual(put["product"]["title"], "New title")
        self.assertEqual(put["product"]["aspects"], {"Brand": ["Dummy"]})
        self.assertEqual(put["product"]["imageUrls"], self.urls)
        self.assertEqual(put["condition"], "USED_EXCELLENT")
        self.assertEqual(put["conditionDescription"], "Light wear.")
        self.assertIn("packageWeightAndSize", put)
        self.assertEqual(state["item"]["product"]["title"], "New title")

    def test_price_and_title_validation(self):
        fake, _calls, _puts, _state = self._fake_ebay()
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_call", side_effect=fake):
            resp = self.client.get("/api/drafts/d1/revise-price",
                                   query_string={"price": "0"})
            self.assertEqual(resp.status_code, 400)
            resp = self.client.get(
                "/api/drafts/d1/revise-title",
                query_string={"title": "x" * 81})
            self.assertEqual(resp.status_code, 400)
            self.assertIn("80 characters", resp.get_json()["error"])
            resp = self.client.post(
                "/api/drafts/d1/revise-price",
                json={"confirmed": False, "price": "12.50"})
            self.assertEqual(resp.status_code, 400)
            resp = self.client.post(
                "/api/drafts/d1/revise-title",
                json={"confirmed": False, "title": "New title"})
            self.assertEqual(resp.status_code, 400)

    def test_offer_put_body_price_only_preserves_quantity(self):
        offer = {"offerId": "off1", "sku": "lad1",
                 "marketplaceId": "EBAY_US", "format": "FIXED_PRICE",
                 "availableQuantity": 4, "categoryId": "123",
                 "listingDescription": "A thing.",
                 "listingPolicies": {"fulfillmentPolicyId": "111"},
                 "pricingSummary": {"price": {"currency": "USD",
                                              "value": "10.00"}},
                 "status": "PUBLISHED", "listingId": "123"}
        body = m._offer_put_body(offer, price="12.50")
        self.assertEqual(body["availableQuantity"], 4)
        self.assertEqual(body["pricingSummary"]["price"]["value"],
                         "12.50")
        self.assertNotIn("status", body)
        self.assertNotIn("listingId", body)


if __name__ == "__main__":
    unittest.main()
